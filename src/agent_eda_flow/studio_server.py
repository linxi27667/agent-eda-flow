"""Zero-dependency local HTTP + SSE Studio server & EasyEDA Pro Companion v4.0 bridge.

Author: Jeason Liu · GitHub: @linxi27667
Repository: https://github.com/linxi27667/agent-eda-flow (MIT)

Security invariants:
  - Listens strictly on loopback (`127.0.0.1` by default).
  - Generates a 256-bit random session token (`X-AEF-Token`) injected into `index.html` over
    same-origin loopback with `Cache-Control: no-store`.
  - All write endpoints and plugin bridge endpoints enforce `X-AEF-Token`.
  - `/api/projects/<id>/artifacts/file` strictly enforces `Path.resolve().is_relative_to(...)`
    preventing path traversal outside `project_dir` and `run_dir`.
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent_runtime import (
    DEFECT_CATEGORIES,
    DEFECT_CATEGORY_LABELS,
    STAGE_LABELS,
    STAGES,
    StudioProjectSession,
)
from .eda_client_bridge import (
    export_project_to_epro2_bytes,
    open_project_in_client,
    set_live_jlc_bridge,
)
from .env_paths import detect_host_env, serialize_host_env
from .llm_gateway import DEFAULT_CONFIG_DIR, ProfileStore, TransportFn, probe_profile
from .mcp_server import TOOLS as MCP_TOOLS
from .notify_webhook import WebhookNotifier
from .part_facts import PartFactsStore
from .studio_meta import STUDIO_VERSION, get_studio_metadata

STUDIO_DIST_DIR = Path(__file__).resolve().parent / "data" / "studio_dist"
ALLOWED_PLUGIN_ACTIONS = frozenset(
    {
        "highlight_locate",
        "apply_rules",
        "fix_microvias",
        "add_stitch_vias",
        "add_keepout",
        "fix_silkscreen",
        "label_header_pins",
    }
)
ALLOWED_PLUGIN_RPC_METHODS = frozenset(
    {
        "jlc_search",
        "jlc_batch_resolve",
        "canvas_inspect_board",
        "canvas_query_signal",
        "canvas_highlight_nets",
        "canvas_capture_viewport",
        "canvas_apply_explicit_patch",
    }
)


def _map_plugin_action_to_rpc(action: str, params: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """Map legacy Studio quick actions onto unified reverse-RPC primitives where supported."""
    act = str(action or "").strip()
    p = params if isinstance(params, dict) else {}
    if act == "highlight_locate":
        rpc_params: dict[str, Any] = {}
        raw_refs = p.get("refs") or p.get("focus_refs")
        if isinstance(raw_refs, list):
            refs = [str(r).strip() for r in raw_refs if str(r or "").strip()]
            if refs:
                rpc_params["focus_refs"] = refs
        if isinstance(p.get("colors"), dict) and p["colors"]:
            rpc_params["colors"] = p["colors"]
        if isinstance(p.get("bbox_mil"), list) and len(p["bbox_mil"]) == 4:
            rpc_params["bbox_mil"] = p["bbox_mil"]
        if p.get("clear") is True:
            rpc_params["clear"] = True
        if rpc_params:
            return ("canvas_highlight_nets", rpc_params)
    return None
ARTIFACT_EXTS = frozenset({".png", ".svg", ".jpg", ".jpeg", ".json", ".md", ".html", ".cir", ".h", ".csv", ".txt"})
_PLUGIN_REF_RE = re.compile(r"\b(?:U|R|C|L|D|Q|J|CN|JP|TB|SW|LED|X|Y|F|FB|RLY|TVS|TP)\d+\b")
_PLUGIN_ACTION_KEYWORDS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("fix_microvias", "检查并修复收费微孔", ("收费孔", "微孔", "microvia", "<0.30", "12/20")),
    ("fix_silkscreen", "打开丝印医生一键修复", ("丝印", "倒置", "mirror", "silk")),
    ("add_stitch_vias", "打开缝合地孔生成器", ("缝合地孔", "地孔", "stitch")),
    ("add_keepout", "打开晶振/电感禁铺区", ("禁布区", "禁铺铜", "no-pour", "keepout")),
    ("label_header_pins", "排针语义丝印一键标脚", ("排针", "标脚", "语义丝印")),
    ("apply_rules", "一键灌入差分/等长规则", ("差分对", "等长", "阻抗规则")),
)


def _extract_plugin_suggestions(text: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Extract unique component designators and safe native EasyEDA actions from an AI reply."""
    raw_text = str(text or "")
    seen_refs: set[str] = set()
    refs: list[str] = []
    for match in _PLUGIN_REF_RE.findall(raw_text):
        if match not in seen_refs:
            seen_refs.add(match)
            refs.append(match)
            if len(refs) >= 16:
                break

    actions: list[dict[str, Any]] = []
    if refs:
        preview = ", ".join(refs[:5])
        actions.append(
            {
                "action": "highlight_locate",
                "label": f"画布标红定位 {preview}",
                "params": {"refs": refs[:12]},
            }
        )
    low = raw_text.lower()
    seen_actions: set[str] = set()
    for act_id, label, keywords in _PLUGIN_ACTION_KEYWORDS:
        if act_id in seen_actions:
            continue
        if any(kw.lower() in low for kw in keywords):
            seen_actions.add(act_id)
            actions.append({"action": act_id, "label": label, "params": {}})
    return refs, actions


def _safe_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _is_loopback_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urllib.parse.urlparse(origin)
    return parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class StudioBackend:
    """Thread-safe container holding Studio projects, stores, and plugin action queue."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        config_dir: Path | None = None,
        token: str | None = None,
        static_dir: Path | None = None,
        transport: TransportFn | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root or (Path.home() / "AgentEDA_Studio_Work")).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.config_dir = Path(config_dir or DEFAULT_CONFIG_DIR).resolve()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.static_dir = Path(static_dir or STUDIO_DIST_DIR).resolve()
        self.token = token or secrets.token_urlsafe(32)
        self.transport = transport

        self.profile_store = ProfileStore(self.config_dir)
        self.part_facts_store = PartFactsStore(self.config_dir / "part_facts")
        self.webhook_notifier = WebhookNotifier(self.config_dir)

        self._lock = threading.Lock()
        self.registry_path = self.config_dir / "studio_projects.json"
        self.sessions: dict[str, StudioProjectSession] = {}
        self.plugin_actions: list[dict[str, Any]] = []
        self.plugin_last_seen: str | None = None
        self.plugin_context: dict[str, Any] | None = None
        self._rpc_cond = threading.Condition()
        self._rpc_queue: list[dict[str, Any]] = []
        self._rpc_waiters: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._plugin_rpc_last_poll: float = 0.0
        self._rpc_shutdown = False
        set_live_jlc_bridge(self.call_plugin_rpc)
        self._load_registered_projects()

    def is_plugin_rpc_online(self, max_age_s: float = 25.0) -> bool:
        with self._rpc_cond:
            if self._plugin_rpc_last_poll <= 0.0:
                return False
            return (time.monotonic() - self._plugin_rpc_last_poll) <= max_age_s

    def shutdown_rpc(self) -> None:
        with self._rpc_cond:
            self._rpc_shutdown = True
            self._rpc_queue.clear()
            for ev, _box in list(self._rpc_waiters.values()):
                ev.set()
            self._rpc_cond.notify_all()

    def call_plugin_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any] | None:
        """Issue a reverse-RPC request to the live EasyEDA Pro plugin and wait for its reply."""
        if not self.is_plugin_rpc_online():
            return None
        rpc_id = f"rpc_{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        req_obj = {"rpc_id": rpc_id, "method": str(method), "params": params or {}, "created_at": time.monotonic()}
        with self._rpc_cond:
            self._rpc_waiters[rpc_id] = (ev, box)
            self._rpc_queue.append(req_obj)
            if len(self._rpc_queue) > 32:
                self._rpc_queue = self._rpc_queue[-32:]
            self._rpc_cond.notify_all()
        ev.wait(timeout=max(0.5, min(float(timeout_s), 60.0)))
        with self._rpc_cond:
            self._rpc_waiters.pop(rpc_id, None)
            self._rpc_queue = [q for q in self._rpc_queue if q["rpc_id"] != rpc_id]
        return box.get("result")

    def poll_plugin_rpc(self, *, wait_ms: int = 10000, limit: int = 5) -> list[dict[str, Any]]:
        """Long-poll queued reverse-RPC requests for the live companion plugin."""
        deadline = time.monotonic() + max(0.0, min(float(wait_ms), 15000.0)) / 1000.0
        with self._rpc_cond:
            self._plugin_rpc_last_poll = time.monotonic()
            while not self._rpc_queue and not self._rpc_shutdown:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                self._rpc_cond.wait(timeout=rem)
            self._plugin_rpc_last_poll = time.monotonic()
            picked = self._rpc_queue[: max(1, limit)]
            self._rpc_queue = self._rpc_queue[len(picked) :]
            return [{"rpc_id": q["rpc_id"], "method": q["method"], "params": q["params"]} for q in picked]

    def reply_plugin_rpc(self, rpc_id: str, result: dict[str, Any]) -> bool:
        with self._rpc_cond:
            self._plugin_rpc_last_poll = time.monotonic()
            waiter = self._rpc_waiters.get(str(rpc_id or ""))
            if waiter is None:
                return False
            ev, box = waiter
            box["result"] = result if isinstance(result, dict) else {"ok": False, "error": "INVALID_RPC_RESULT"}
            ev.set()
            return True

    def _load_registered_projects(self) -> None:
        if not self.registry_path.is_file():
            return
        try:
            items = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("project_id") or "")
            pdir = Path(str(item.get("project_dir") or ""))
            rdir = Path(str(item.get("run_dir") or ""))
            name = str(item.get("name") or pid)
            if pid and pdir and rdir:
                try:
                    self.sessions[pid] = StudioProjectSession(
                        project_id=pid,
                        name=name,
                        project_dir=pdir,
                        run_dir=rdir,
                        profile_store=self.profile_store,
                        part_facts_store=self.part_facts_store,
                        webhook_notifier=self.webhook_notifier,
                        transport=self.transport,
                    )
                except Exception:
                    continue

    def _persist_registry(self) -> None:
        rows = [
            {
                "project_id": s.project_id,
                "name": s.name,
                "project_dir": str(s.project_dir),
                "run_dir": str(s.run_dir),
            }
            for s in self.sessions.values()
        ]
        self.registry_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def create_or_open_project(
        self,
        *,
        name: str,
        project_dir: str | None = None,
    ) -> StudioProjectSession:
        with self._lock:
            resolved_dir = (
                Path(project_dir).resolve()
                if project_dir
                else (self.workspace_root / f"{_safe_slug(name)}_{uuid.uuid4().hex[:6]}").resolve()
            )
            for s in self.sessions.values():
                if s.project_dir == resolved_dir:
                    return s
            resolved_dir.mkdir(parents=True, exist_ok=True)
            pid = f"proj_{uuid.uuid4().hex[:10]}"
            # Out-of-tree run directory per R5 safety invariant
            run_dir = (self.workspace_root / "_runs" / pid).resolve()
            if _is_within(run_dir, resolved_dir):
                run_dir = (self.config_dir / "runs" / pid).resolve()
            sess = StudioProjectSession(
                project_id=pid,
                name=name.strip() or resolved_dir.name,
                project_dir=resolved_dir,
                run_dir=run_dir,
                profile_store=self.profile_store,
                part_facts_store=self.part_facts_store,
                webhook_notifier=self.webhook_notifier,
                transport=self.transport,
            )
            self.sessions[pid] = sess
            self._persist_registry()
            return sess

    def get_session(self, project_id: str) -> StudioProjectSession | None:
        with self._lock:
            return self.sessions.get(project_id)

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.snapshot() for s in self.sessions.values()]

    def list_artifacts(self, sess: StudioProjectSession) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        roots = [("run_dir", sess.run_dir), ("project_dir", sess.project_dir)]
        seen: set[str] = set()
        for label, root in roots:
            if not root.is_dir():
                continue
            for fp in sorted(root.rglob("*")):
                if not fp.is_file():
                    continue
                if fp.suffix.lower() not in ARTIFACT_EXTS:
                    continue
                if any(part in {"node_modules", ".git", "__pycache__"} for part in fp.parts):
                    continue
                rp = str(fp.resolve())
                if rp in seen:
                    continue
                seen.add(rp)
                rel = str(fp.relative_to(root)).replace("\\", "/")
                kind = _classify_artifact_kind(fp)
                found.append(
                    {
                        "root": label,
                        "rel_path": rel,
                        "path": rp,
                        "name": fp.name,
                        "ext": fp.suffix.lower(),
                        "kind": kind,
                        "size_bytes": fp.stat().st_size,
                    }
                )
                if len(found) >= 200:
                    return found
        return found

    def resolve_artifact_file(self, sess: StudioProjectSession, requested: str) -> Path | None:
        raw = Path(requested)
        candidates = [raw] if raw.is_absolute() else [sess.run_dir / raw, sess.project_dir / raw]
        for cand in candidates:
            try:
                resolved = cand.resolve(strict=True)
            except OSError:
                continue
            if not resolved.is_file():
                continue
            if _is_within(resolved, sess.run_dir) or _is_within(resolved, sess.project_dir):
                return resolved
        return None

    def queue_plugin_action(self, *, action: str, params: dict[str, Any] | None = None, project_id: str | None = None) -> dict[str, Any]:
        if action not in ALLOWED_PLUGIN_ACTIONS:
            raise ValueError(f"Unsupported plugin action: {action}")
        item = {
            "id": f"act_{uuid.uuid4().hex[:8]}",
            "action": action,
            "params": params or {},
            "project_id": project_id or "",
            "status": "pending",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with self._lock:
            self.plugin_actions.append(item)
            if len(self.plugin_actions) > 100:
                self.plugin_actions = self.plugin_actions[-100:]
        return item

    def poll_plugin_actions(self, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            self.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            picked: list[dict[str, Any]] = []
            for item in self.plugin_actions:
                if item["status"] == "pending":
                    item["status"] = "dispatched"
                    picked.append(dict(item))
                    if len(picked) >= limit:
                        break
            return picked

    def record_plugin_result(self, action_id: str, result: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            self.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            target = None
            for item in self.plugin_actions:
                if item["id"] == action_id:
                    item["status"] = "completed" if result.get("ok") else "failed"
                    item["result"] = result
                    target = dict(item)
                    break
        if target and target.get("project_id"):
            sess = self.get_session(str(target["project_id"]))
            if sess:
                sess.events.publish("plugin_action_result", target)
        return target


def _safe_slug(name: str) -> str:
    chars = [c if c.isalnum() or c in {"-", "_"} else "_" for c in (name or "board").strip()]
    return "".join(chars).strip("_")[:40] or "board"


def _classify_artifact_kind(fp: Path) -> str:
    low = str(fp).lower()
    if fp.suffix.lower() in {".png", ".svg", ".jpg", ".jpeg"}:
        if any(k in low for k in ("power_tree", "sch", "sheet", "page")):
            return "schematic"
        if any(k in low for k in ("pcb", "layer", "power", "timing", "aesthet", "lens", "xray", "congest", "diff", "eco")):
            return "pcb"
        return "image"
    if "bom" in low:
        return "bom"
    if any(k in low for k in ("signoff", "drc", "lvs", "audit")):
        return "signoff"
    if any(k in low for k in ("ledger", "selection", "compaction")):
        return "ledger"
    return "file"


def _make_handler(backend: StudioBackend) -> type[BaseHTTPRequestHandler]:
    class StudioHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any, *, cors_plugin: bool = False) -> None:
            raw = _safe_json_bytes(payload)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            if cors_plugin:
                self._write_plugin_cors()
            self.end_headers()
            self.wfile.write(raw)

        def _write_plugin_cors(self) -> None:
            origin = self.headers.get("Origin") or "*"
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-AEF-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _drain_unread_body(self, max_bytes: int = 65536) -> None:
            """Drain small unread request bodies before early 4xx replies so Windows TCP does not RST."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                return
            if 0 < length <= max_bytes:
                try:
                    self.rfile.read(length)
                except OSError:
                    pass

        def _check_auth(self, *, require_token: bool = True, is_plugin: bool = False) -> bool:
            if not is_plugin:
                origin = self.headers.get("Origin") or ""
                if origin and not _is_loopback_origin(origin):
                    self._drain_unread_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "ORIGIN_REJECTED"})
                    return False
            if require_token:
                supplied = self.headers.get("X-AEF-Token") or ""
                if not supplied or not secrets.compare_digest(supplied, backend.token):
                    self._drain_unread_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "INVALID_OR_MISSING_TOKEN"},
                        cors_plugin=is_plugin,
                    )
                    return False
            return True

        def _read_chunked_body(self, max_bytes: int = 24 * 1024 * 1024) -> bytes:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline(65536)
                if not size_line:
                    break
                size_tok = size_line.split(b";", 1)[0].strip()
                if not size_tok:
                    continue
                chunk_size = int(size_tok, 16)
                if chunk_size == 0:
                    # Drain optional trailer headers until blank CRLF so HTTP/1.1 keep-alive stays aligned
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in {b"\r\n", b"\n"}:
                            break
                    break
                total += chunk_size
                if total > max_bytes:
                    raise ValueError("Payload too large (>8 MiB)")
                data = self.rfile.read(chunk_size)
                chunks.append(data)
                crlf = self.rfile.readline(65536)
                if not crlf:
                    break
            return b"".join(chunks)

        def _read_json_body(self) -> dict[str, Any]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                raw = self._read_chunked_body()
            else:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                if length > 24 * 1024 * 1024:
                    raise ValueError("Payload too large (>24 MiB)")
                raw = self.rfile.read(length)
            if not raw.strip():
                return {}
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}

        def do_OPTIONS(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/api/plugin/") or parsed.path == "/api/meta":
                self.send_response(HTTPStatus.NO_CONTENT)
                self._write_plugin_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/meta":
                try:
                    easyeda_info = serialize_host_env(detect_host_env())
                except Exception:
                    easyeda_info = {"status": "UNMEASURED"}
                meta = get_studio_metadata(mcp_tools_count=len(MCP_TOOLS), easyeda_info=easyeda_info)
                meta["stages"] = [{"id": s, "label": STAGE_LABELS[s]} for s in STAGES]
                meta["defect_categories"] = [
                    {"id": c, "label": DEFECT_CATEGORY_LABELS[c]} for c in DEFECT_CATEGORIES
                ]
                meta["plugin_status"] = {
                    "last_seen": backend.plugin_last_seen,
                    "has_context": backend.plugin_context is not None,
                    "rpc_online": backend.is_plugin_rpc_online(),
                }
                self._send_json(HTTPStatus.OK, meta, cors_plugin=True)
                return

            if path == "/api/profiles":
                if not self._check_auth(require_token=True):
                    return
                self._send_json(HTTPStatus.OK, backend.profile_store.list_public_config())
                return

            if path == "/api/settings/webhook":
                if not self._check_auth(require_token=True):
                    return
                self._send_json(HTTPStatus.OK, backend.webhook_notifier.load_public_config())
                return

            if path == "/api/part-facts":
                if not self._check_auth(require_token=True):
                    return
                q = (qs.get("q") or [""])[0]
                facts = backend.part_facts_store.query_facts(q, limit=50)
                self._send_json(HTTPStatus.OK, {"ok": True, "facts": facts})
                return

            if path == "/api/projects":
                if not self._check_auth(require_token=True):
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "projects": backend.list_projects()})
                return

            if path == "/api/plugin/ping":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                with backend._lock:
                    backend.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    proj_rows = [
                        {
                            "project_id": s.project_id,
                            "name": s.name,
                            "stage": s.state.get("stage", "requirements"),
                            "copilot_mode": s.state.get("copilot_mode", "free"),
                            "active_board_path": s.state.get("active_board_path"),
                        }
                        for s in backend.sessions.values()
                    ]
                pub_cfg = backend.profile_store.list_public_config()
                profs = pub_cfg.get("profiles") or []
                arch_id = str(pub_cfg.get("architect_profile_id") or "")
                active_prof = next((p for p in profs if str(p.get("id") or "") == arch_id), None) or (profs[0] if profs else None)
                active_model = str((active_prof or {}).get("model") or "")
                meta = get_studio_metadata(mcp_tools_count=len(MCP_TOOLS))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "studio_version": STUDIO_VERSION,
                        "author": meta["author"],
                        "github_handle": meta["github_handle"],
                        "engine_ready": True,
                        "jlc_bridge_online": backend.is_plugin_rpc_online(),
                        "mcp_tools_count": len(MCP_TOOLS),
                        "active_profile_id": str((active_prof or {}).get("id") or ""),
                        "active_model": active_model,
                        "projects": proj_rows,
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/engine/projects":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                with backend._lock:
                    rows = []
                    for s in backend.sessions.values():
                        sn = s.snapshot()
                        rows.append(
                            {
                                "project_id": s.project_id,
                                "name": s.name,
                                "stage": sn.get("stage", "requirements"),
                                "stage_label": sn.get("stage_label", "需求"),
                                "busy": bool(sn.get("busy")),
                                "has_exportable_board": bool(sn.get("has_exportable_board")),
                                "active_board_path": sn.get("active_board_path"),
                                "project_dir": str(s.project_dir),
                            }
                        )
                self._send_json(HTTPStatus.OK, {"ok": True, "projects": rows}, cors_plugin=True)
                return

            if path == "/api/plugin/engine/poll":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                pid = (qs.get("project_id") or [""])[0].strip()
                after_raw = (qs.get("after_id") or ["0"])[0]
                try:
                    after_id = max(0, int(after_raw))
                except ValueError:
                    after_id = 0
                sess = backend.get_session(pid) if pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                events = sess.events.replay_since(after_id, limit=1000)
                last_id = max([after_id, *[int(e.get("id") or 0) for e in events]])
                refs: list[str] = []
                for ev in reversed(events):
                    if ev.get("type") == "assistant_message":
                        c_txt = str((ev.get("data") or {}).get("content") or "")
                        if c_txt:
                            refs, _ = _extract_plugin_suggestions(c_txt)
                            break
                snap = sess.snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "project_id": sess.project_id,
                        "project_name": sess.name,
                        "events": events,
                        "last_event_id": last_id,
                        "refs": refs,
                        "snapshot": {
                            "busy": bool(snap.get("busy")),
                            "status": snap.get("status"),
                            "stage": snap.get("stage"),
                            "stage_label": snap.get("stage_label"),
                            "copilot_mode": snap.get("copilot_mode"),
                            "pending_question": snap.get("pending_question"),
                            "plan_gate": snap.get("plan_gate"),
                            "brake_state": snap.get("brake_state"),
                            "usage": snap.get("usage"),
                            "active_board_path": snap.get("active_board_path"),
                            "has_exportable_board": bool(snap.get("has_exportable_board")),
                            "issues_summary": snap.get("issues_summary"),
                            "overall_verdict": snap.get("overall_verdict"),
                        },
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/projects":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                with backend._lock:
                    proj_rows = [
                        {
                            "project_id": s.project_id,
                            "name": s.name,
                            "stage": s.state.get("stage", "requirements"),
                            "copilot_mode": s.state.get("copilot_mode", "free"),
                        }
                        for s in backend.sessions.values()
                    ]
                self._send_json(HTTPStatus.OK, {"ok": True, "projects": proj_rows}, cors_plugin=True)
                return

            if path == "/api/plugin/profiles":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                pub = backend.profile_store.list_public_config()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "architect_profile_id": pub.get("architect_profile_id"),
                        "worker_profile_id": pub.get("worker_profile_id"),
                        "profiles": pub.get("profiles") or [],
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/rpc/poll":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                wait_raw = (qs.get("wait_ms") or ["10000"])[0]
                try:
                    wait_ms = max(0, min(15000, int(wait_raw)))
                except ValueError:
                    wait_ms = 10000
                reqs = backend.poll_plugin_rpc(wait_ms=wait_ms, limit=5)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "requests": reqs, "jlc_bridge_online": True},
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/actions/poll":
                if not self._check_auth(require_token=True, is_plugin=True):
                    return
                actions = backend.poll_plugin_actions(limit=10)
                self._send_json(HTTPStatus.OK, {"ok": True, "actions": actions}, cors_plugin=True)
                return

            if path == "/api/plugin/status":
                if not self._check_auth(require_token=True):
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "last_seen": backend.plugin_last_seen,
                        "context": backend.plugin_context,
                        "pairing_token": backend.token,
                        "rpc_online": backend.is_plugin_rpc_online(),
                        "allowed_rpc_methods": sorted(ALLOWED_PLUGIN_RPC_METHODS),
                        "pending_actions": len([a for a in backend.plugin_actions if a["status"] == "pending"]),
                    },
                )
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
                pid = parts[2]
                sess = backend.get_session(pid)
                if not sess:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "PROJECT_NOT_FOUND"})
                    return
                if len(parts) == 3:
                    if not self._check_auth(require_token=True):
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "project": sess.snapshot()})
                    return
                if len(parts) == 4 and parts[3] == "events":
                    token_qs = (qs.get("token") or [""])[0]
                    if token_qs and not self.headers.get("X-AEF-Token"):
                        if not secrets.compare_digest(token_qs, backend.token):
                            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "INVALID_OR_MISSING_TOKEN"})
                            return
                    elif not self._check_auth(require_token=True):
                        return
                    last_raw = self.headers.get("Last-Event-ID") or (qs.get("last_event_id") or ["0"])[0]
                    try:
                        last_id = max(0, int(last_raw))
                    except ValueError:
                        last_id = 0
                    once = (qs.get("once") or ["0"])[0] == "1"
                    self._handle_sse(sess, last_id=last_id, once=once)
                    return
                if len(parts) == 4 and parts[3] == "artifacts":
                    if not self._check_auth(require_token=True):
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "artifacts": backend.list_artifacts(sess)})
                    return
                if len(parts) == 5 and parts[3] == "artifacts" and parts[4] == "file":
                    token_qs = (qs.get("token") or [""])[0]
                    if token_qs and not self.headers.get("X-AEF-Token"):
                        if not secrets.compare_digest(token_qs, backend.token):
                            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "INVALID_OR_MISSING_TOKEN"})
                            return
                    elif not self._check_auth(require_token=True):
                        return
                    req_path = (qs.get("path") or [""])[0]
                    fp = backend.resolve_artifact_file(sess, req_path)
                    if not fp:
                        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "ARTIFACT_ACCESS_DENIED"})
                        return
                    data = fp.read_bytes()
                    ctype, _ = mimetypes.guess_type(str(fp))
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype or "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

            self._serve_static(path)

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_auth(require_token=True):
                return
            try:
                body = self._read_json_body()
                if path == "/api/profiles":
                    self._send_json(HTTPStatus.OK, backend.profile_store.save_config(body))
                    return
                if path == "/api/settings/webhook":
                    self._send_json(HTTPStatus.OK, backend.webhook_notifier.save_config(body))
                    return
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "NOT_FOUND"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            is_plugin = (
                path.startswith("/api/plugin/")
                and not path.endswith("/actions")
                and path != "/api/plugin/rpc/call"
            )
            if not self._check_auth(require_token=True, is_plugin=is_plugin):
                return
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}, cors_plugin=is_plugin)
                return

            if path == "/api/projects":
                sess = backend.create_or_open_project(
                    name=str(body.get("name") or "NewBoard"),
                    project_dir=body.get("project_dir") or None,
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "project": sess.snapshot()})
                return

            if path == "/api/part-facts":
                try:
                    saved = backend.part_facts_store.save_fact(body)
                    self._send_json(HTTPStatus.CREATED, saved)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            if path == "/api/plugin/rpc/call":
                method = str(body.get("method") or "").strip()
                if method not in ALLOWED_PLUGIN_RPC_METHODS:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "UNSUPPORTED_RPC_METHOD",
                            "method": method,
                            "allowed_methods": sorted(ALLOWED_PLUGIN_RPC_METHODS),
                        },
                    )
                    return
                raw_params = body.get("params")
                if raw_params is None:
                    params_obj: dict[str, Any] = {}
                elif isinstance(raw_params, dict):
                    params_obj = raw_params
                else:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_RPC_PARAMS"},
                    )
                    return
                raw_timeout = body.get("timeout_s", 15.0)
                try:
                    timeout_s = float(raw_timeout)
                    if not (timeout_s == timeout_s) or timeout_s <= 0:
                        raise ValueError("non-positive timeout")
                except (TypeError, ValueError):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_TIMEOUT"},
                    )
                    return
                timeout_s = max(0.5, min(timeout_s, 60.0))
                if not backend.is_plugin_rpc_online():
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {
                            "ok": False,
                            "error": "PLUGIN_RPC_OFFLINE",
                            "method": method,
                            "message": (
                                "EasyEDA Pro companion plugin reverse-RPC channel is offline. "
                                "Pair the plugin in EasyEDA Pro so it polls /api/plugin/rpc/poll."
                            ),
                        },
                    )
                    return
                rpc_res = backend.call_plugin_rpc(method, params_obj, timeout_s=timeout_s)
                if rpc_res is None:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {
                            "ok": False,
                            "error": "PLUGIN_RPC_TIMEOUT",
                            "method": method,
                            "timeout_s": timeout_s,
                            "message": f"Companion plugin did not reply to {method!r} within {timeout_s:.1f}s.",
                        },
                    )
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": bool(rpc_res.get("ok", True)),
                        "method": method,
                        "result": rpc_res,
                    },
                )
                return

            if path == "/api/plugin/rpc/reply":
                rpc_id = str(body.get("rpc_id") or "").strip()
                res_obj = body.get("result") if isinstance(body.get("result"), dict) else {}
                matched = backend.reply_plugin_rpc(rpc_id, res_obj)
                self._send_json(
                    HTTPStatus.OK if matched else HTTPStatus.NOT_FOUND,
                    {"ok": matched, "rpc_id": rpc_id},
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/epro2/upload":
                import base64 as _b64

                b64_raw = str(body.get("base64") or "").strip()
                if not b64_raw:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "MISSING_BASE64"},
                        cors_plugin=True,
                    )
                    return
                try:
                    raw_bytes = _b64.b64decode(b64_raw, validate=True)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_BASE64"},
                        cors_plugin=True,
                    )
                    return
                if not raw_bytes.startswith(b"PK\x03\x04"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_EPRO2_ZIP_MAGIC"},
                        cors_plugin=True,
                    )
                    return

                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                raw_name = str(body.get("name") or body.get("filename") or "EasyEDA_Board").strip()
                stem = _safe_slug(Path(raw_name).stem or raw_name)
                if sess is None:
                    sess = backend.create_or_open_project(name=Path(raw_name).stem or stem)
                target_file = (sess.project_dir / f"{stem}.epro2").resolve()
                if not _is_within(target_file, sess.project_dir):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "INVALID_TARGET_PATH"},
                        cors_plugin=True,
                    )
                    return
                target_file.write_bytes(raw_bytes)
                sess.set_active_board_path(target_file)
                backend.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                canvas_snapshot = body.get("canvas_snapshot") if isinstance(body.get("canvas_snapshot"), dict) else None
                if canvas_snapshot:
                    backend.plugin_context = canvas_snapshot
                    sess.state["plugin_context"] = canvas_snapshot
                    sess._save_state()
                    sess.events.publish("plugin_context", canvas_snapshot)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "project_id": sess.project_id,
                        "project_name": sess.name,
                        "board_path": str(target_file),
                        "size_bytes": len(raw_bytes),
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/engine/chat":
                message = str(body.get("message") or "").strip()
                if not message:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "EMPTY_MESSAGE"},
                        cors_plugin=True,
                    )
                    return
                new_project = bool(body.get("new_project", False))
                req_pid = str(body.get("project_id") or "").strip()
                proj_name = str(body.get("project_name") or "").strip()
                canvas_snapshot = body.get("canvas_snapshot") if isinstance(body.get("canvas_snapshot"), dict) else None
                cockpit_summary = body.get("cockpit_summary") if isinstance(body.get("cockpit_summary"), dict) else None
                sess = None if new_project else (backend.get_session(req_pid) if req_pid else None)
                if sess is None and not new_project:
                    with backend._lock:
                        if backend.sessions:
                            sess = list(backend.sessions.values())[-1]
                if sess is None:
                    doc_name = proj_name or str((canvas_snapshot or {}).get("doc") or "").strip() or "AgentEDA_Board"
                    sess = backend.create_or_open_project(name=doc_name)

                board_arg = str(body.get("board_path") or "").strip()
                if board_arg:
                    bp = Path(board_arg)
                    if bp.exists() and (_is_within(bp, sess.project_dir) or _is_within(bp, sess.run_dir)):
                        sess.set_active_board_path(bp)

                req_mode = str(body.get("mode") or "").strip()
                if req_mode in {"free", "strict"} and sess.state.get("copilot_mode") != req_mode:
                    sess.set_copilot_mode(req_mode)

                backend.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                if canvas_snapshot:
                    backend.plugin_context = canvas_snapshot
                    sess.state["plugin_context"] = canvas_snapshot
                    sess._save_state()
                    sess.events.publish("plugin_context", canvas_snapshot)

                ctx_lines: list[str] = [f"project_dir={sess.project_dir}"]
                if sess.state.get("active_board_path"):
                    ctx_lines.append(f"active_board_path={sess.state['active_board_path']}")
                if canvas_snapshot:
                    ctx_lines.append(f"canvas={json.dumps(canvas_snapshot, ensure_ascii=False)[:600]}")
                if cockpit_summary:
                    ctx_lines.append(f"cockpit={json.dumps(cockpit_summary, ensure_ascii=False)[:400]}")
                enriched_msg = f"[EasyEDA 引擎上下文] {' | '.join(ctx_lines)}\n\n{message}"

                last_ev_id = max(0, sess.events._next_id - 1)
                if body.get("sync") is True:
                    res = sess.run_turn(enriched_msg)
                    snap = sess.snapshot()
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": bool(res.get("ok")),
                            "project_id": sess.project_id,
                            "project_name": sess.name,
                            "stage": snap.get("stage"),
                            "copilot_mode": snap.get("copilot_mode"),
                            "active_board_path": snap.get("active_board_path"),
                            "last_event_id": last_ev_id,
                            "result": res,
                        },
                        cors_plugin=True,
                    )
                    return

                threading.Thread(
                    target=sess.run_turn,
                    args=(enriched_msg,),
                    daemon=True,
                ).start()
                self._send_json(
                    HTTPStatus.ACCEPTED,
                    {
                        "ok": True,
                        "project_id": sess.project_id,
                        "project_name": sess.name,
                        "stage": sess.state.get("stage", "requirements"),
                        "copilot_mode": sess.state.get("copilot_mode", "free"),
                        "active_board_path": sess.state.get("active_board_path"),
                        "last_event_id": last_ev_id,
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/engine/gate":
                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                action = str(body.get("action") or "").strip()
                try:
                    gate = sess.decide_plan_gate(
                        action,
                        plan_hash=body.get("plan_hash"),
                        note=str(body.get("note") or ""),
                    )
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": str(exc)},
                        cors_plugin=True,
                    )
                    return
                auto_continued = False
                if action.lower() == "approve" and bool(body.get("auto_continue", True)):
                    auto_continued = True
                    threading.Thread(
                        target=sess.run_turn,
                        args=("方案计划门已批准，请严格按已批准方案与 agent-eda-flow 6 阶段流程继续执行原理图编译、规则布局、规则布线、丝印对齐与原生 DRC 验证。",),
                        daemon=True,
                    ).start()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "plan_gate": gate, "auto_continued": auto_continued},
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/engine/cancel":
                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                sess.request_cancel()
                self._send_json(HTTPStatus.OK, {"ok": True}, cors_plugin=True)
                return

            if path == "/api/plugin/engine/mode":
                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                try:
                    mode = sess.set_copilot_mode(str(body.get("mode") or ""))
                except ValueError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": str(exc)},
                        cors_plugin=True,
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "copilot_mode": mode}, cors_plugin=True)
                return

            if path == "/api/plugin/engine/export_epro2":
                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                target: Path | None = None
                req_board = str(body.get("board_path") or "").strip()
                if req_board:
                    cand = Path(req_board).resolve()
                    if not (_is_within(cand, sess.project_dir) or _is_within(cand, sess.run_dir)):
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"ok": False, "error": "BOARD_PATH_OUT_OF_SCOPE"},
                            cors_plugin=True,
                        )
                        return
                    target = cand
                elif sess.state.get("active_board_path"):
                    cand = Path(str(sess.state["active_board_path"])).resolve()
                    if cand.exists():
                        target = cand
                if target is None:
                    eprj_hits = sorted(
                        sess.project_dir.rglob("*.eprj3"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    epro_hits = sorted(
                        sess.project_dir.rglob("*.epro2"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if eprj_hits:
                        target = eprj_hits[0].parent
                    elif epro_hits:
                        target = epro_hits[0]
                if target is None or not target.exists():
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": False, "error": "NO_EXPORTABLE_BOARD"},
                        cors_plugin=True,
                    )
                    return
                friendly = str(body.get("friendly_name") or sess.name).strip() or sess.name
                out_epro = sess.run_dir / "exports" / f"{_safe_slug(friendly)}.epro2"
                exp = export_project_to_epro2_bytes(
                    target,
                    friendly_name=friendly,
                    rebuild_pours=bool(body.get("rebuild_pours", True)),
                    out_epro2_path=out_epro,
                )
                if exp.get("ok"):
                    exp["project_name"] = sess.name
                self._send_json(HTTPStatus.OK, exp, cors_plugin=True)
                return

            if path == "/api/plugin/engine/run_pcb_pipeline":
                if body.get("allow_legacy_auto") is not True:
                    self._send_json(
                        HTTPStatus.GONE,
                        {
                            "ok": False,
                            "error": "LEGACY_AUTO_PIPELINE_FROZEN",
                            "charter": "docs/PLUGIN_AND_BASE_CHARTER.md",
                            "message": (
                                "POST /api/plugin/engine/run_pcb_pipeline 已按 docs/PLUGIN_AND_BASE_CHARTER.md 冻结："
                                "禁止默认触发一键自动布局/自动布线流水线，请改用 `signal` 查网 + `draw-pcb` 显式几何补丁落笔"
                                "（或通过 `POST /api/plugin/rpc/call` 调用统一反向 RPC）。"
                                "仅历史兼容测试可显式传入 \"allow_legacy_auto\": true。"
                            ),
                            "recommended_path": [
                                "signal",
                                "draw-pcb",
                                "POST /api/plugin/rpc/call",
                            ],
                        },
                        cors_plugin=True,
                    )
                    return
                from .mcp_server import dispatch_tool as _mcp_dispatch

                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                if sess.snapshot().get("busy"):
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"ok": False, "error": "PROJECT_BUSY"},
                        cors_plugin=True,
                    )
                    return
                req_board = str(body.get("board_path") or "").strip()
                target = Path(req_board).resolve() if req_board else (
                    Path(str(sess.state["active_board_path"])).resolve()
                    if sess.state.get("active_board_path")
                    else None
                )
                if target is None or not target.exists():
                    eprj_hits = sorted(
                        sess.project_dir.rglob("*.eprj3"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if eprj_hits:
                        target = eprj_hits[0].parent.resolve()
                if target is None or not target.exists():
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": False, "error": "NO_ACTIVE_BOARD"},
                        cors_plugin=True,
                    )
                    return
                if not (_is_within(target, sess.project_dir) or _is_within(target, sess.run_dir)):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "BOARD_PATH_OUT_OF_SCOPE"},
                        cors_plugin=True,
                    )
                    return

                layer_count = int(body.get("layer_count") or 4)
                stackup = str(body.get("stackup") or "JLC04161H-7628").strip()
                corner_radius_mil = float(body.get("corner_radius_mil") or 118.0)
                route_engine_req = str(body.get("route_engine") or "builtin").strip().lower()
                if route_engine_req in {"client", "freerouting", "hybrid"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "ok": False,
                            "error": "EXTERNAL_AUTOROUTER_FORBIDDEN",
                            "message": f"Routing engine {route_engine_req!r} is forbidden; only pure in-house 'builtin' is allowed.",
                        },
                        cors_plugin=True,
                    )
                    return
                start_last_id = int(sess.events.replay_since(0, limit=5000)[-1]["id"]) if sess.events.replay_since(0, limit=1) else 0
                sess.state["active_board_path"] = str(target)
                sess._save_state()

                def _run_det_pcb() -> None:
                    sess._busy = True
                    sess.state["status"] = "RUNNING"
                    sess._cancel_flag.clear()
                    plan_path = str(target / "board_plan.json")
                    resolved_engine = "builtin"
                    route_args: dict[str, Any] = {
                        "project_path": str(target),
                        "plan_path": plan_path,
                        "engine": resolved_engine,
                        "with_fanout_and_pour": True,
                    }
                    steps: list[tuple[str, str, dict[str, Any]]] = [
                        ("plan", "eda_plan_init", {"project_path": str(target), "out_path": plan_path, "layers": layer_count, "stackup": stackup}),
                        ("pcb_place", "eda_pcb_place", {"project_path": str(target), "plan_path": plan_path, "auto_plan": True, "auto_resize_board": True, "corner_radius_mil": corner_radius_mil}),
                        ("pcb_route", "eda_pcb_route", route_args),
                        ("pcb_route", "eda_ground_stitch", {"project_path": str(target)}),
                        ("pcb_route", "eda_pcb_silk_align", {"project_path": str(target)}),
                        ("verify", "eda_pcb_audit", {"project_path": str(target)}),
                    ]
                    results_map: dict[str, Any] = {}
                    lines: list[str] = ["### 确定性 4 层规则 PCB 流水线完成"]
                    failed_step: str | None = None
                    try:
                        for st_stage, tname, targs in steps:
                            if sess._cancel_flag.is_set():
                                failed_step = "CANCELLED"
                                break
                            sess.state["stage"] = st_stage
                            sess.events.publish("stage_changed", {"stage": st_stage, "label": STAGE_LABELS.get(st_stage, st_stage)})
                            cid = f"det_{uuid.uuid4().hex[:8]}"
                            sess.events.publish("tool_start", {"call_id": cid, "name": tname, "args": targs})
                            t0 = time.monotonic()
                            try:
                                raw_out = _mcp_dispatch(tname, targs)
                                dur = int((time.monotonic() - t0) * 1000)
                                out_d = raw_out if isinstance(raw_out, dict) else {"result": raw_out}
                                results_map[tname] = out_d
                                verdict = "PASS"
                                if out_d.get("ok") is False or out_d.get("error"):
                                    verdict = "FAIL"
                                elif tname == "eda_pcb_audit" and out_d.get("passed") is False:
                                    verdict = "WARN"
                                summ = ""
                                if tname == "eda_pcb_place":
                                    ls = out_d.get("layout_score")
                                    if isinstance(ls, dict):
                                        summ = f"评分 {ls.get('score', '-')} ({ls.get('grade', '-')}) · {ls.get('board_mm', '')}"
                                    else:
                                        summ = f"评分 {ls if ls is not None else '-'}"
                                elif tname == "eda_pcb_route":
                                    actual_eng = str(out_d.get("engine") or resolved_engine)
                                    pct = out_d.get("routing_completion_pct")
                                    unr = out_d.get("unrouted_net_count", out_d.get("remaining_ratlines", "-"))
                                    summ = f"{actual_eng} · 布通率 {pct if pct is not None else '-'}% / 未通网 {unr}"
                                elif tname == "eda_ground_stitch":
                                    st_stats = out_d.get("stats") if isinstance(out_d.get("stats"), dict) else {}
                                    v_add = (
                                        out_d.get("vias_added")
                                        or out_d.get("created_count")
                                        or st_stats.get("added_total")
                                        or st_stats.get("total_added")
                                        or "-"
                                    )
                                    summ = f"地孔 +{v_add}"
                                elif tname == "eda_pcb_silk_align":
                                    summ = f"丝印对齐 {out_d.get('aligned_designators', out_d.get('updated_count', out_d.get('aligned', '-')))}"
                                elif tname == "eda_pcb_audit":
                                    fnds = list(out_d.get("findings") or [])
                                    errs = len([f for f in fnds if str(f.get("severity", "")).lower() in {"error", "fail", "critical"}])
                                    summ = f"P1–P15 错误 {errs} / 总告警 {len(fnds)}"
                                else:
                                    summ = str(out_d.get("stackup") or "完成")[:48]
                                sess.events.publish("tool_end", {"call_id": cid, "name": tname, "verdict": verdict, "duration_ms": dur, "summary": summ})
                                if verdict == "FAIL" and tname == "eda_plan_init":
                                    failed_step = f"{tname}: {str(out_d.get('error') or summ)[:180]}"
                                    break
                            except Exception as exc:
                                dur = int((time.monotonic() - t0) * 1000)
                                sess.events.publish("tool_end", {"call_id": cid, "name": tname, "verdict": "FAIL", "duration_ms": dur, "summary": str(exc)[:140]})
                                if tname in {"eda_plan_init", "eda_pcb_place"}:
                                    failed_step = f"{tname}: {str(exc)[:180]}"
                                    break
                                results_map[tname] = {"ok": False, "error": str(exc)[:200]}

                        if failed_step == "CANCELLED":
                            sess.state["status"] = "IDLE"
                            sess.events.publish("assistant_message", {"content": "已按请求停止 PCB 规则流水线。"})
                        elif failed_step:
                            sess.state["status"] = "ERROR"
                            sess.events.publish("error", {"code": "PCB_PIPELINE_FAILED", "message": failed_step})
                        else:
                            pl = results_map.get("eda_pcb_place") or {}
                            pl_ls = pl.get("layout_score")
                            pl_txt = (
                                f"**{pl_ls.get('score', 'UNMEASURED')} / {pl_ls.get('grade', '-')}**"
                                + (f"（`{pl_ls.get('board_mm')}`，硬阻断={bool(pl_ls.get('hard_blocked'))}）" if pl_ls.get("board_mm") else "")
                                if isinstance(pl_ls, dict)
                                else f"**{pl_ls if pl_ls is not None else 'UNMEASURED'}**"
                            )
                            rt = results_map.get("eda_pcb_route") or {}
                            actual_eng = str(rt.get("engine") or resolved_engine)
                            gs = results_map.get("eda_ground_stitch") or {}
                            sk = results_map.get("eda_pcb_silk_align") or {}
                            pa = results_map.get("eda_pcb_audit") or {}
                            fnds = list(pa.get("findings") or [])
                            errs = len([f for f in fnds if str(f.get("severity", "")).lower() in {"error", "fail", "critical"}])
                            rt_unr = rt.get("unrouted_net_count", rt.get("remaining_ratlines", "UNMEASURED"))
                            gs_stats = gs.get("stats") if isinstance(gs.get("stats"), dict) else {}
                            gs_add = gs.get("vias_added", gs.get("created_count", gs_stats.get("added_total", gs_stats.get("total_added", "UNMEASURED"))))
                            sk_cnt = sk.get("aligned_designators", sk.get("updated_count", sk.get("aligned", "UNMEASURED")))
                            lines.extend([
                                f"- **层数 / 叠层**：`{layer_count}L / {stackup}`",
                                f"- **规则布局评分**：{pl_txt}",
                                f"- **布线引擎（{actual_eng}）**：布通率 **{rt.get('routing_completion_pct', 'UNMEASURED')}%**，未通网络 **{rt_unr}**",
                                f"- **缝合地孔**：新增 **{gs_add}** 个",
                                f"- **丝印对齐**：调整 **{sk_cnt}** 处",
                                f"- **P1–P15 工业审计**：{'PASS' if pa.get('passed') else 'WARN'}（错误 **{errs}**，总计 **{len(fnds)}** 条）",
                            ])
                            sess.state["active_board_path"] = str(target)
                            sess.state["status"] = "IDLE"
                            sess.events.publish("board_updated", {"board_path": str(target)})
                            sess.events.publish("assistant_message", {"content": "\n".join(lines)})
                    finally:
                        sess._busy = False
                        sess._save_state()

                threading.Thread(target=_run_det_pcb, daemon=True).start()
                self._send_json(
                    HTTPStatus.ACCEPTED,
                    {
                        "ok": True,
                        "project_id": sess.project_id,
                        "project_name": sess.name,
                        "board_path": str(target),
                        "route_engine_requested": route_engine_req,
                        "last_event_id": start_last_id,
                        "stage": sess.state.get("stage", "plan"),
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/engine/audit_board":
                from .eprj3_parser import (
                    extract_enet_from_project,
                    load_project_docs,
                    parse_pcb_from_docs,
                )
                from .mcu_pinmux_validator import validate_mcu_and_board_pinmux
                from .pcb_audit import audit_pcb_file
                from .power_graph import evaluate_device_power_rules, parts_and_pins_from_enet
                from .sch_engine import audit_schematic_canvas
                from .si_pi_engine import audit_pcb_power_integrity

                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if not sess:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROJECT_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                req_board = str(body.get("board_path") or "").strip()
                target = Path(req_board).resolve() if req_board else (
                    Path(str(sess.state["active_board_path"])).resolve()
                    if sess.state.get("active_board_path")
                    else None
                )
                if target is None or not target.exists():
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": False, "error": "NO_ACTIVE_BOARD"},
                        cors_plugin=True,
                    )
                    return
                if not (_is_within(target, sess.project_dir) or _is_within(target, sess.run_dir)):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "BOARD_PATH_OUT_OF_SCOPE"},
                        cors_plugin=True,
                    )
                    return

                pcb_audit_res: dict[str, Any] = {"verdict": "UNMEASURED"}
                pi_res: dict[str, Any] = {"verdict": "UNMEASURED"}
                sch_audit_res: dict[str, Any] = {"verdict": "UNMEASURED"}
                pg_res: dict[str, Any] = {"verdict": "UNMEASURED"}
                pinmux_res: dict[str, Any] = {"verdict": "UNMEASURED"}
                refs_found: list[str] = []

                try:
                    pa = audit_pcb_file(target)
                    raw_findings = list(pa.get("findings") or [])
                    pcb_audit_res = {
                        "verdict": "PASS" if pa.get("passed") else "FAIL",
                        "passed": bool(pa.get("passed")),
                        "error_count": len([f for f in raw_findings if str(f.get("severity", "")).lower() in {"error", "fail", "critical"}]),
                        "warning_count": len([f for f in raw_findings if str(f.get("severity", "")).lower() in {"warn", "warning"}]),
                        "findings": raw_findings[:40],
                    }
                    refs_found.extend(_extract_plugin_suggestions(json.dumps(raw_findings[:40], ensure_ascii=False))[0])
                except Exception as exc:
                    pcb_audit_res = {"verdict": "UNMEASURED", "note": str(exc)[:180]}

                try:
                    pcb_docs = load_project_docs(target)
                    pcb_obj = parse_pcb_from_docs(pcb_docs)
                    pi = audit_pcb_power_integrity(pcb_obj)
                    pi_rails = pi.get("rails") or pi.get("power_rails") or []
                    pi_warns = pi.get("warnings") or pi.get("issues") or []
                    pi_passed = bool(pi.get("passed", pi.get("ok", True)))
                    pi_res = {
                        "verdict": "PASS" if pi_passed else "FAIL",
                        "rails_count": len(pi_rails) if isinstance(pi_rails, list) else 0,
                        "warnings": list(pi_warns)[:15],
                        "summary": str(pi.get("summary") or f"核查 {len(pi_rails)} 条电源轨")[:240],
                    }
                except Exception as exc:
                    pi_res = {"verdict": "UNMEASURED", "note": str(exc)[:180]}

                try:
                    sa = audit_schematic_canvas(target, strict_opc=True, strict_visual=True)
                    sa_sum = sa.get("summary") or {}
                    sa_err = int(sa_sum.get("error_count", 0))
                    sch_passed = bool(sa.get("delivery_ready")) and sa_err == 0
                    sch_audit_res = {
                        "verdict": "PASS" if sch_passed else "FAIL",
                        "passed": sch_passed,
                        "delivery_ready": bool(sa.get("delivery_ready")),
                        "error_count": sa_err,
                        "summary": {
                            "total_text_collisions": int(sa_sum.get("total_text_collisions", 0)),
                            "total_flag_collisions": int(sa_sum.get("total_flag_collisions", 0)),
                            "total_pin_zone_wire_crossings": int(sa_sum.get("total_pin_zone_wire_crossings", 0)),
                            "total_wire_crossings": int(sa_sum.get("total_wire_crossings", 0)),
                            "error_count": sa_err,
                            "warning_count": int(sa_sum.get("warning_count", 0)),
                        },
                        "blockers": (sa.get("delivery_blockers") or [])[:20],
                    }
                except Exception as exc:
                    sch_audit_res = {"verdict": "UNMEASURED", "note": str(exc)[:180]}

                try:
                    enet = extract_enet_from_project(target)
                    parts_d, pins_d = parts_and_pins_from_enet(enet)
                    pg_findings, pg_rules = evaluate_device_power_rules(parts_d, pins_d)
                    pg_res = {
                        "verdict": "PASS" if not pg_findings else "FAIL",
                        "rules_evaluated": int(pg_rules),
                        "findings": list(pg_findings)[:20],
                    }
                    pm = validate_mcu_and_board_pinmux(enet)
                    pinmux_res = {
                        "verdict": "PASS" if pm.get("passed", True) else "FAIL",
                        "issues": (pm.get("issues") or pm.get("errors") or [])[:20],
                    }
                except Exception as exc:
                    pinmux_res = {"verdict": "UNMEASURED", "note": str(exc)[:180]}

                uniq_refs: list[str] = []
                seen_r: set[str] = set()
                for r in refs_found:
                    if r not in seen_r:
                        seen_r.add(r)
                        uniq_refs.append(r)
                        if len(uniq_refs) >= 16:
                            break

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "board_path": str(target),
                        "pcb_audit": pcb_audit_res,
                        "power_integrity": pi_res,
                        "schematic_audit": sch_audit_res,
                        "power_graph": pg_res,
                        "pinmux": pinmux_res,
                        "refs": uniq_refs,
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/profiles/select":
                req_pid = str(body.get("profile_id") or "").strip()
                req_role = str(body.get("role") or "both").strip().lower()
                if req_role not in {"both", "architect", "worker"}:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_ROLE"},
                        cors_plugin=True,
                    )
                    return
                raw_cfg = backend.profile_store.load_config()
                profs = raw_cfg.get("profiles") or []
                match_p = next((p for p in profs if str(p.get("id") or "") == req_pid), None)
                if match_p is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "PROFILE_NOT_FOUND"},
                        cors_plugin=True,
                    )
                    return
                if req_role in {"both", "architect"}:
                    raw_cfg["architect_profile_id"] = req_pid
                if req_role in {"both", "worker"}:
                    raw_cfg["worker_profile_id"] = req_pid
                saved_pub = backend.profile_store.save_config(raw_cfg)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "architect_profile_id": saved_pub.get("architect_profile_id"),
                        "worker_profile_id": saved_pub.get("worker_profile_id"),
                        "active_profile_id": req_pid,
                        "active_model": str(match_p.get("model") or ""),
                    },
                    cors_plugin=True,
                )
                return

            if path == "/api/plugin/context":
                backend.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                backend.plugin_context = body
                pid = str(body.get("project_id") or "")
                target = backend.get_session(pid) if pid else None
                if target is None and len(backend.sessions) == 1:
                    target = next(iter(backend.sessions.values()))
                if target:
                    target.state["plugin_context"] = body
                    target._save_state()
                    target.events.publish("plugin_context", body)
                self._send_json(HTTPStatus.OK, {"ok": True, "received": True}, cors_plugin=True)
                return

            if path == "/api/plugin/llm_proxy":
                import urllib.error as _urlerr
                import urllib.request as _urlreq

                messages = body.get("messages")
                if not isinstance(messages, list) or not messages:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_OR_EMPTY_MESSAGES"},
                        cors_plugin=True,
                    )
                    return

                use_studio_profile = body.get("use_studio_profile", True)
                explicit_base = str(body.get("base_url") or "").strip()
                explicit_key = str(body.get("api_key") or "").strip()
                explicit_model = str(body.get("model") or "").strip()

                base_url = ""
                api_key = ""
                model = ""

                if use_studio_profile or not explicit_base:
                    pub = backend.profile_store.list_public_config()
                    req_pid = str(body.get("profile_id") or "").strip()
                    target_pid = (
                        req_pid
                        or str(pub.get("architect_profile_id") or "")
                        or str(pub.get("worker_profile_id") or "")
                    )
                    prof_obj = None
                    if target_pid:
                        try:
                            prof_obj = backend.profile_store.get_profile(target_pid)
                        except KeyError:
                            prof_obj = None
                    if prof_obj is None:
                        all_profs = pub.get("profiles") or []
                        if all_profs:
                            try:
                                prof_obj = backend.profile_store.get_profile(str(all_profs[0].get("id") or ""))
                            except KeyError:
                                prof_obj = None
                    if prof_obj is not None:
                        base_url = str(prof_obj.get("base_url") or "").strip()
                        model = explicit_model or str(prof_obj.get("model") or "").strip()
                        api_key = str(backend.profile_store.resolve_api_key(prof_obj) or "").strip()
                    elif not explicit_base:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "NO_PROFILE_CONFIGURED"},
                            cors_plugin=True,
                        )
                        return

                if explicit_base:
                    base_url = explicit_base
                    if explicit_key:
                        api_key = explicit_key
                    if explicit_model:
                        model = explicit_model

                parsed_ep = urllib.parse.urlparse(base_url)
                if parsed_ep.scheme not in {"http", "https"} or not parsed_ep.netloc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "INVALID_BASE_URL"},
                        cors_plugin=True,
                    )
                    return

                clean_base = base_url.rstrip("/")
                endpoint_url = (
                    clean_base
                    if clean_base.endswith("/chat/completions")
                    else f"{clean_base}/chat/completions"
                )

                payload: dict[str, Any] = {
                    "model": model or "deepseek-chat",
                    "messages": messages,
                    "temperature": float(body.get("temperature", 0.2)),
                }
                if body.get("tools") is not None:
                    payload["tools"] = body["tools"]
                if body.get("tool_choice") is not None:
                    payload["tool_choice"] = body["tool_choice"]
                if body.get("max_tokens") is not None:
                    payload["max_tokens"] = int(body["max_tokens"])

                headers: dict[str, str] = {
                    "Content-Type": "application/json",
                    "User-Agent": "AgentEDA-Flow/4.0",
                }
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"

                try:
                    if backend.transport is not None:
                        raw_json = backend.transport(endpoint_url, headers, payload, 180.0)
                    else:
                        req_data = json.dumps(payload).encode("utf-8")
                        req = _urlreq.Request(endpoint_url, data=req_data, headers=headers, method="POST")
                        with _urlreq.urlopen(req, timeout=180.0) as resp:
                            raw_json = json.loads(resp.read().decode("utf-8", errors="replace"))
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "provider_url": endpoint_url,
                            "model": payload["model"],
                            "response": raw_json,
                        },
                        cors_plugin=True,
                    )
                except _urlerr.HTTPError as exc:
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")[:500]
                    except Exception:
                        pass
                    if api_key:
                        err_body = err_body.replace(api_key, "***")
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": False,
                            "status_code": int(exc.code),
                            "error": f"HTTP {exc.code}: {err_body or exc.reason}",
                        },
                        cors_plugin=True,
                    )
                except Exception as exc:
                    err_msg = str(exc)[:400]
                    if api_key:
                        err_msg = err_msg.replace(api_key, "***")
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": False,
                            "status_code": 0,
                            "error": err_msg,
                        },
                        cors_plugin=True,
                    )
                return

            if path == "/api/plugin/chat":
                message = str(body.get("message") or "").strip()
                if not message:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "EMPTY_MESSAGE"},
                        cors_plugin=True,
                    )
                    return
                canvas_snapshot = body.get("canvas_snapshot") if isinstance(body.get("canvas_snapshot"), dict) else None
                cockpit_summary = body.get("cockpit_summary") if isinstance(body.get("cockpit_summary"), dict) else None
                req_pid = str(body.get("project_id") or "").strip()
                sess = backend.get_session(req_pid) if req_pid else None
                if sess is None:
                    with backend._lock:
                        if backend.sessions:
                            sess = list(backend.sessions.values())[-1]
                if sess is None:
                    doc_name = str((canvas_snapshot or {}).get("doc") or "").strip()
                    sess = backend.create_or_open_project(name=doc_name or "EasyEDA_Copilot")

                backend.plugin_last_seen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                if canvas_snapshot:
                    backend.plugin_context = canvas_snapshot
                    sess.state["plugin_context"] = canvas_snapshot
                    sess._save_state()
                    sess.events.publish("plugin_context", canvas_snapshot)

                req_mode = str(body.get("mode") or "").strip()
                if req_mode in {"free", "strict"} and sess.state.get("copilot_mode") != req_mode:
                    sess.set_copilot_mode(req_mode)

                ctx_payload: dict[str, Any] = {}
                if canvas_snapshot:
                    ctx_payload["canvas"] = canvas_snapshot
                if cockpit_summary:
                    ctx_payload["cockpit"] = cockpit_summary
                if ctx_payload:
                    ctx_json = json.dumps(ctx_payload, ensure_ascii=False)[:2000]
                    enriched_msg = f"[EasyEDA Pro 实时画布与体检上下文]\n{ctx_json}\n\n[用户提问]\n{message}"
                else:
                    enriched_msg = message

                res = sess.run_turn(enriched_msg)
                if res.get("ok"):
                    reply_text = str(res.get("content") or "")
                    refs, suggested_actions = _extract_plugin_suggestions(reply_text)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "project_id": sess.project_id,
                            "project_name": sess.name,
                            "copilot_mode": sess.state.get("copilot_mode", "free"),
                            "status": res.get("status", "IDLE"),
                            "content": reply_text,
                            "refs": refs,
                            "suggested_actions": suggested_actions,
                            "usage": res.get("usage"),
                        },
                        cors_plugin=True,
                    )
                else:
                    brake = res.get("brake") if isinstance(res.get("brake"), dict) else {}
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": False,
                            "project_id": sess.project_id,
                            "code": res.get("code") or res.get("status") or "ERROR",
                            "message": res.get("message") or brake.get("reason") or "执行中断",
                        },
                        cors_plugin=True,
                    )
                return

            if path == "/api/plugin/actions":
                try:
                    act_name = str(body.get("action") or "")
                    act_params = body.get("params") if isinstance(body.get("params"), dict) else {}
                    act_pid = str(body.get("project_id") or "") or None
                    item = backend.queue_plugin_action(
                        action=act_name,
                        params=act_params,
                        project_id=act_pid,
                    )
                    mapped = _map_plugin_action_to_rpc(act_name, act_params)
                    rpc_online = backend.is_plugin_rpc_online()
                    if mapped is not None and rpc_online:
                        rpc_method, rpc_params = mapped
                        rpc_res = backend.call_plugin_rpc(rpc_method, rpc_params, timeout_s=10.0)
                        rec_payload = rpc_res if isinstance(rpc_res, dict) else {"ok": False, "error": "PLUGIN_RPC_TIMEOUT"}
                        updated = backend.record_plugin_result(item["id"], rec_payload) or item
                        self._send_json(
                            HTTPStatus.CREATED,
                            {
                                "ok": True,
                                "action": updated,
                                "routed_via_rpc": True,
                                "rpc_method": rpc_method,
                                "rpc_result": rec_payload,
                            },
                        )
                        return
                    self._send_json(
                        HTTPStatus.CREATED,
                        {
                            "ok": True,
                            "action": item,
                            "routed_via_rpc": False,
                            "rpc_mapping": {
                                "mapped_rpc_method": mapped[0] if mapped else None,
                                "rpc_online": rpc_online,
                                "preferred_endpoint": "/api/plugin/rpc/call",
                            },
                        },
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 5 and parts[:3] == ["api", "plugin", "actions"] and parts[4] == "result":
                rec = backend.record_plugin_result(parts[3], body)
                if not rec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "ACTION_NOT_FOUND"}, cors_plugin=True)
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "action": rec}, cors_plugin=True)
                return

            if len(parts) == 4 and parts[:2] == ["api", "profiles"] and parts[3] == "probe":
                try:
                    prof = backend.profile_store.get_profile(parts[2])
                    api_key = backend.profile_store.resolve_api_key(prof)
                    res = probe_profile(prof, api_key=api_key, transport=backend.transport)
                    self._send_json(HTTPStatus.OK, res)
                except KeyError:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "PROFILE_NOT_FOUND"})
                return

            if len(parts) >= 4 and parts[:2] == ["api", "projects"]:
                sess = backend.get_session(parts[2])
                if not sess:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "PROJECT_NOT_FOUND"})
                    return
                sub = parts[3]
                if sub == "chat" and len(parts) == 4:
                    msg = str(body.get("message") or "").strip()
                    if not msg:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "EMPTY_MESSAGE"})
                        return
                    turn_id = f"turn_{uuid.uuid4().hex[:8]}"
                    role_ov = body.get("role") if body.get("role") in {"architect", "worker"} else None
                    if body.get("sync") is True:
                        res = sess.run_turn(msg, role_override=role_ov)
                        self._send_json(HTTPStatus.OK, {"ok": res.get("ok", False), "turn_id": turn_id, "result": res})
                    else:
                        threading.Thread(
                            target=sess.run_turn,
                            args=(msg,),
                            kwargs={"role_override": role_ov},
                            daemon=True,
                        ).start()
                        self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "turn_id": turn_id})
                    return
                if sub == "cancel" and len(parts) == 4:
                    sess.request_cancel()
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if sub == "mode" and len(parts) == 4:
                    try:
                        mode = sess.set_copilot_mode(str(body.get("mode") or ""))
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": True, "copilot_mode": mode, "project": sess.snapshot()},
                        )
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                if sub == "compact" and len(parts) == 4:
                    info = sess.compact_context(use_llm=bool(body.get("use_llm", True)))
                    self._send_json(HTTPStatus.OK, {"ok": True, "compaction": info})
                    return
                if sub == "gate" and len(parts) == 5:
                    try:
                        gate = sess.decide_plan_gate(
                            parts[4],
                            plan_hash=body.get("plan_hash"),
                            note=str(body.get("note") or ""),
                        )
                        self._send_json(HTTPStatus.OK, {"ok": True, "plan_gate": gate})
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                if sub == "signal" and len(parts) == 4:
                    from .signal_trace import trace_signal

                    req_board = str(body.get("board_path") or "").strip()
                    target: Path | None = None
                    if req_board:
                        cand = Path(req_board).resolve()
                        if not (_is_within(cand, sess.project_dir) or _is_within(cand, sess.run_dir)):
                            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "BOARD_PATH_OUT_OF_SCOPE"})
                            return
                        target = cand
                    elif sess.state.get("active_board_path"):
                        cand = Path(str(sess.state["active_board_path"])).resolve()
                        if cand.exists():
                            target = cand
                    if target is None:
                        eprj_hits = sorted(
                            sess.project_dir.rglob("*.eprj3"),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        topo_hits = sorted(
                            sess.project_dir.rglob("electrical_topology.json"),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if eprj_hits:
                            target = eprj_hits[0].parent
                        elif topo_hits:
                            target = topo_hits[0]
                    if target is None or not target.exists():
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": False, "error": "NO_ACTIVE_BOARD", "message": "当前工程暂无可追查的 .eprj3 或拓扑文件"},
                        )
                        return
                    net_arg = str(body.get("net") or "").strip() or None
                    pin_arg = str(body.get("pin") or "").strip() or None
                    try:
                        hops_arg = int(body.get("hops", 3))
                        limit_arg = int(body.get("limit", 32))
                        tr = trace_signal(target, net=net_arg, pin=pin_arg, hops=hops_arg, limit=limit_arg)
                    except Exception as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "board_path": str(target), "signal": tr})
                    return
                if sub == "open-in-easyeda" and len(parts) == 4:
                    try:
                        res = open_project_in_client(sess.project_dir)
                        self._send_json(HTTPStatus.OK, {"ok": bool(res.get("ok")), "result": res})
                    except Exception as exc:
                        self._send_json(
                            HTTPStatus.OK,
                            {"ok": False, "verdict": "UNMEASURED", "error": str(exc)[:300]},
                        )
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "NOT_FOUND"})

        def _handle_sse(self, sess: StudioProjectSession, *, last_id: int, once: bool) -> None:
            sub_q = sess.events.subscribe()
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close" if once else "keep-alive")
                self.end_headers()
                if once:
                    self.close_connection = True

                sent_max = last_id
                for ev in sess.events.replay_since(last_id):
                    chunk = f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
                    self.wfile.write(chunk)
                    sent_max = max(sent_max, int(ev["id"]))
                self.wfile.flush()
                if once:
                    return

                while True:
                    try:
                        ev = sub_q.get(timeout=15.0)
                        if int(ev["id"]) <= sent_max:
                            continue
                        sent_max = int(ev["id"])
                        chunk = f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                sess.events.unsubscribe(sub_q)

        def _serve_static(self, req_path: str) -> None:
            dist = backend.static_dir
            if not dist.is_dir():
                fallback = (
                    f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
                    f"<title>AgentEDA-Flow Studio v{STUDIO_VERSION}</title>"
                    f"<meta name='aef-token' content='{backend.token}'>"
                    f"<body style='font-family:sans-serif;padding:32px;'>"
                    f"<h1>AgentEDA-Flow Studio v{STUDIO_VERSION}</h1>"
                    f"<p>作者：Jeason Liu · GitHub @linxi27667</p>"
                    f"<p>未找到预构建前端目录 <code>{dist}</code>，请先执行 <code>npm --prefix studio/web run build</code>。</p>"
                    f"</body></html>"
                ).encode()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(fallback)))
                self.end_headers()
                self.wfile.write(fallback)
                return

            clean_rel = req_path.lstrip("/") or "index.html"
            candidate = (dist / clean_rel).resolve()
            if not _is_within(candidate, dist) or not candidate.is_file():
                candidate = dist / "index.html"
            raw = candidate.read_bytes()
            if candidate.name == "index.html":
                html = raw.decode("utf-8", errors="replace")
                meta_tag = f'<meta name="aef-token" content="{backend.token}" />'
                if "</head>" in html:
                    html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
                else:
                    html = meta_tag + html
                raw = html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
                cc = "no-store"
            else:
                ctype, _ = mimetypes.guess_type(str(candidate))
                ctype = ctype or "application/octet-stream"
                cc = "public, max-age=300"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", cc)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return StudioHandler


def create_studio_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    backend: StudioBackend | None = None,
) -> tuple[ThreadingHTTPServer, StudioBackend]:
    bk = backend or StudioBackend()
    server = ThreadingHTTPServer((host, port), _make_handler(bk))
    server.daemon_threads = True
    return server, bk


def _launch_app_window(url: str) -> bool:
    for exe in (
        "msedge",
        "chrome",
        "chromium",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ):
        found = exe if os.path.isabs(exe) and os.path.isfile(exe) else shutil.which(exe)
        if found:
            try:
                subprocess.Popen([found, f"--app={url}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
    return False


def run_studio_cli(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    project_dir: str | None = None,
    workspace_root: str | None = None,
    app_mode: bool = False,
    no_browser: bool = False,
) -> int:
    bk = StudioBackend(workspace_root=Path(workspace_root) if workspace_root else None)
    if project_dir:
        p = Path(project_dir).resolve()
        bk.create_or_open_project(name=p.name, project_dir=str(p))
    server, bk = create_studio_server(host=host, port=port, backend=bk)
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/"
    print(f"AgentEDA-Flow Studio v{STUDIO_VERSION} (by Jeason Liu · GitHub @linxi27667)")
    print(f"  URL:           {url}")
    print(f"  Pairing Token: {bk.token}")
    print("  Mode:          Local-First, Zero Python Runtime Deps, MIT License")
    sys_flush = getattr(os.sys, "stdout", None)
    if sys_flush:
        sys_flush.flush()
    if not no_browser:
        if app_mode and _launch_app_window(url):
            pass
        else:
            try:
                webbrowser.open(url)
            except Exception:
                pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAgentEDA-Flow Studio stopped.")
    finally:
        bk.shutdown_rpc()
        server.server_close()
    return 0
