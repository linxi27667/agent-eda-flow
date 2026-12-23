"""Async-friendly webhook notifier (Feishu / WeCom / Generic JSON) with cooldown coalescing.

Author: Jeason Liu · GitHub: @linxi27667
Zero external dependencies (Python stdlib `urllib.request`).
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .llm_gateway import DEFAULT_CONFIG_DIR
from .studio_meta import AUTHOR_GITHUB, STUDIO_VERSION

WEBHOOK_EVENTS = (
    "waiting_confirmation",
    "critical_conflict",
    "phase_completed",
    "brake_triggered",
)
EVENT_LABELS: dict[str, str] = {
    "waiting_confirmation": "等待人工拍板",
    "critical_conflict": "严重电气/针序冲突",
    "phase_completed": "阶段完成",
    "brake_triggered": "自动刹车暂停",
}
_SECRET_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,})\b")

WebhookSender = Callable[[str, dict[str, Any], float], dict[str, Any]]


def _redact_text(text: str) -> str:
    return _SECRET_RE.sub("[REDACTED_SECRET]", str(text or ""))


def _default_sender(url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return {"ok": 200 <= resp.status < 300, "status_code": resp.status}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status_code": exc.code, "error": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)[:200]}


def format_webhook_payload(
    channel: str,
    *,
    event_type: str,
    project_name: str,
    summary: str,
    stage: str = "",
) -> dict[str, Any]:
    label = EVENT_LABELS.get(event_type, event_type)
    clean_summary = _redact_text(summary)[:600]
    text = (
        f"[AgentEDA-Flow v{STUDIO_VERSION}] {label}\n"
        f"工程：{project_name}"
        + (f"（阶段：{stage}）" if stage else "")
        + f"\n详情：{clean_summary}\n"
        f"GitHub: @{AUTHOR_GITHUB}"
    )
    ch = (channel or "generic").strip().lower()
    if ch == "feishu":
        return {"msg_type": "text", "content": {"text": text}}
    if ch == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    return {
        "source": "agent-eda-flow",
        "version": STUDIO_VERSION,
        "event_type": event_type,
        "event_label": label,
        "project": project_name,
        "stage": stage,
        "summary": clean_summary,
        "author_github": f"@{AUTHOR_GITHUB}",
    }


class WebhookNotifier:
    """Stores webhook settings locally (URL kept in secrets file) and enforces cooldown coalescing."""

    def __init__(self, config_dir: Path | None = None, *, cooldown_s: float = 60.0) -> None:
        self.config_dir = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
        self.meta_path = self.config_dir / "webhook.json"
        self.secrets_path = self.config_dir / "secrets.json"
        self.cooldown_s = float(cooldown_s)
        self._last_sent: dict[tuple[str, str], float] = {}

    def _load_secrets(self) -> dict[str, str]:
        if not self.secrets_path.is_file():
            return {}
        try:
            raw = json.loads(self.secrets_path.read_text(encoding="utf-8"))
            return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}
        except Exception:
            return {}

    def _save_secrets(self, data: dict[str, str]) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.secrets_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.secrets_path)

    def load_public_config(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "enabled": False,
            "channel": "feishu",
            "events": list(WEBHOOK_EVENTS),
            "cooldown_s": self.cooldown_s,
        }
        if self.meta_path.is_file():
            try:
                loaded = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta.update(loaded)
            except Exception:
                pass
        url = self._load_secrets().get("webhook_url", "")
        meta["has_url"] = bool(url)
        meta["url_masked"] = (url[:24] + "****" + url[-6:]) if len(url) > 34 else ("****" if url else "")
        return meta

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        channel = str(payload.get("channel") or "feishu").strip().lower()
        if channel not in {"feishu", "wecom", "generic"}:
            raise ValueError(f"Unsupported webhook channel: {channel}")
        events = [str(e) for e in (payload.get("events") or WEBHOOK_EVENTS) if str(e) in WEBHOOK_EVENTS]
        cooldown = max(0.0, float(payload.get("cooldown_s", self.cooldown_s)))
        meta = {
            "enabled": bool(payload.get("enabled", False)),
            "channel": channel,
            "events": events or list(WEBHOOK_EVENTS),
            "cooldown_s": cooldown,
        }
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.cooldown_s = cooldown

        secrets_map = self._load_secrets()
        new_url = payload.get("url")
        if isinstance(new_url, str) and new_url.strip() and "****" not in new_url:
            if not new_url.strip().startswith(("https://", "http://")):
                raise ValueError("Webhook URL must start with https:// or http://")
            secrets_map["webhook_url"] = new_url.strip()
            self._save_secrets(secrets_map)
        elif payload.get("clear_url") is True:
            secrets_map.pop("webhook_url", None)
            self._save_secrets(secrets_map)
        return self.load_public_config()

    def notify(
        self,
        *,
        project_id: str,
        project_name: str,
        event_type: str,
        summary: str,
        stage: str = "",
        force: bool = False,
        now: float | None = None,
        sender: WebhookSender | None = None,
    ) -> dict[str, Any]:
        cfg = self.load_public_config()
        if not force and not cfg["enabled"]:
            return {"ok": True, "skipped": True, "reason": "DISABLED"}
        if not force and event_type not in (cfg.get("events") or []):
            return {"ok": True, "skipped": True, "reason": "EVENT_FILTERED"}
        url = self._load_secrets().get("webhook_url", "")
        if not url:
            return {"ok": False, "skipped": True, "reason": "NO_WEBHOOK_URL"}

        ts = time.monotonic() if now is None else now
        key = (project_id, event_type)
        last = self._last_sent.get(key)
        cd = float(cfg.get("cooldown_s", self.cooldown_s))
        if not force and last is not None and (ts - last) < cd:
            return {"ok": True, "skipped": True, "reason": "COOLDOWN_ACTIVE"}

        payload = format_webhook_payload(
            str(cfg.get("channel") or "generic"),
            event_type=event_type,
            project_name=project_name,
            summary=summary,
            stage=stage,
        )
        res = (sender or _default_sender)(url, payload, 10.0)
        if res.get("ok"):
            self._last_sent[key] = ts
        return {"skipped": False, **res}
