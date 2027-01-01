"""30-Second Zero-Friction MCP Quickstart Configurator & Environment Doctor (`Wave 7.9`).

CLI entry: `agent-eda init-mcp --client claude|cursor|codex|antigravity|windsurf|all [--apply] [--json]`

Features:
  1. Environment Doctor: detects Python, repository `.venv`, `uv`, `node`, EasyEDA Pro desktop
     client (`lceda-pro` / `easyeda-pro`), and live local EasyEDA / Companion Bridge loopback ports.
  2. Copy-Paste Ready Config Generator: supports all 5 major MCP clients (`claude`, `cursor`,
     `codex`, `antigravity`, `windsurf`) plus `all`, defaulting to `--dry-run` (zero disk writes)
     and printing copy-pasteable JSON/TOML snippets.
  3. Safe `--apply` Writer: atomically merges the `agent-eda-flow` MCP entry while preserving
     all pre-existing servers and creating an automatic `.bak` backup before overwriting any
     existing config file.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__ as PKG_VERSION
from .env_paths import detect_easyeda_desktop_client
from .mcp_installer import _atomic_write_text, _merge_toml_mcp_entry, resolve_repo_root

QUICKSTART_CLIENTS: tuple[str, ...] = ("claude", "cursor", "codex", "antigravity", "windsurf")
ALL_ACCEPTED_CLIENTS: tuple[str, ...] = (*QUICKSTART_CLIENTS, "workbuddy")

DEFAULT_PROBE_PORTS: tuple[tuple[int, str], ...] = (
    (60832, "EasyEDA Pro API / Bridge (primary)"),
    (60833, "EasyEDA Pro API / Bridge (fallback)"),
    (9234, "EasyEDA Pro Web/CDP Debug Port"),
)


def _run_version_cmd(cmd: list[str], timeout_s: float = 2.0) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return out.splitlines()[0].strip() if out else None
    except Exception:
        return None


def _probe_tcp_port(port: int, *, host: str = "127.0.0.1", timeout_s: float = 0.15) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout_s):
            return True
    except OSError:
        return False


def _detect_repo_venv_python(repo_root: Path) -> Path | None:
    candidates = [
        repo_root / ".venv" / "Scripts" / "python.exe",
        repo_root / ".venv" / "bin" / "python",
        repo_root / ".venv" / "bin" / "python3",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def inspect_mcp_environment(
    *,
    repo_root: Path | None = None,
    executable_override: str | None = None,
    probe_ports: bool = True,
) -> dict[str, Any]:
    """Run non-destructive environment diagnostics for Python, `.venv`, `uv`, `node`, EasyEDA & ports."""
    root = (repo_root or resolve_repo_root()).resolve()
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    is_frozen = bool(getattr(sys, "frozen", False))
    venv_py = _detect_repo_venv_python(root)
    in_venv = bool(sys.prefix != getattr(sys, "base_prefix", sys.prefix))

    uv_path = shutil.which("uv")
    uv_ver = _run_version_cmd([uv_path, "--version"]) if uv_path else None
    node_path = shutil.which("node")
    node_ver = _run_version_cmd([node_path, "-v"]) if node_path else None
    cli_bin = shutil.which("agent-eda")

    dc = detect_easyeda_desktop_client()
    ports_status: list[dict[str, Any]] = []
    if probe_ports:
        for port, label in DEFAULT_PROBE_PORTS:
            ports_status.append(
                {
                    "port": port,
                    "label": label,
                    "open": _probe_tcp_port(port),
                }
            )

    # Choose best zero-friction MCP launch command
    if executable_override:
        recommended = {"command": str(executable_override), "args": ["mcp"], "strategy": "explicit_executable"}
    elif is_frozen:
        recommended = {"command": str(Path(sys.executable).resolve()), "args": ["mcp"], "strategy": "portable_binary"}
    elif uv_path and (root / "pyproject.toml").is_file():
        recommended = {
            "command": "uv",
            "args": ["--directory", str(root), "run", "agent-eda", "mcp"],
            "strategy": "uv_project",
        }
    elif venv_py is not None:
        recommended = {
            "command": str(venv_py),
            "args": ["-m", "agent_eda_flow.cli", "mcp"],
            "strategy": "repo_venv_python",
        }
    elif cli_bin:
        recommended = {"command": str(cli_bin), "args": ["mcp"], "strategy": "path_cli"}
    else:
        recommended = {
            "command": str(Path(sys.executable).resolve()),
            "args": ["-m", "agent_eda_flow.cli", "mcp"],
            "strategy": "current_python",
        }

    warnings: list[str] = []
    if not py_ok:
        warnings.append(f"Python {py_ver} < 3.11; upgrade to Python 3.11+ or use `uv`.")
    if not uv_path and venv_py is None and not is_frozen:
        warnings.append("Neither `uv` nor repository `.venv` detected; ensure `agent-eda-flow` is installed in the target Python.")
    if not node_path:
        warnings.append("`node` not found in PATH (optional; required for offline `easyeda-eprj3` ERC/DRC gates).")
    if not dc.found:
        warnings.append("EasyEDA Pro desktop client (`lceda-pro` / `easyeda-pro`) not found (optional for offline CLI/MCP; needed for live client verification).")

    return {
        "engine_version": str(PKG_VERSION),
        "repo_root": str(root),
        "ready": bool(py_ok or is_frozen or uv_path),
        "python": {
            "executable": str(Path(sys.executable).resolve()),
            "version": py_ver,
            "meets_311": py_ok,
            "in_venv": in_venv,
            "frozen_bundle": is_frozen,
        },
        "venv": {
            "found": venv_py is not None,
            "python": str(venv_py) if venv_py else None,
        },
        "uv": {
            "found": bool(uv_path),
            "path": uv_path,
            "version": uv_ver,
        },
        "node": {
            "found": bool(node_path),
            "path": node_path,
            "version": node_ver,
        },
        "easyeda_pro": {
            "found": dc.found,
            "edition": dc.edition,
            "executable": str(dc.executable) if dc.executable else None,
            "version": dc.version,
            "supports_headless_eprj3": dc.supports_headless_eprj3,
        },
        "ports": ports_status,
        "recommended_entry": {
            "command": recommended["command"],
            "args": recommended["args"],
        },
        "launch_strategy": recommended["strategy"],
        "warnings": warnings,
    }


def resolve_client_config_path(client: str, *, home_dir: Path | None = None) -> Path:
    """Resolve the canonical MCP config file path for a supported AI client."""
    home = (home_dir or Path.home()).resolve()
    c = client.strip().lower()
    if c == "claude":
        return home / ".claude.json"
    if c == "cursor":
        return home / ".cursor" / "mcp.json"
    if c == "codex":
        return home / ".codex" / "config.toml"
    if c == "antigravity":
        return home / ".gemini" / "antigravity" / "mcp_config.json"
    if c == "windsurf":
        return home / ".codeium" / "windsurf" / "mcp_config.json"
    if c == "workbuddy":
        return home / ".workbuddy" / "mcp.json"
    raise ValueError(
        f"Unsupported client '{client}'. Choose from: {', '.join(QUICKSTART_CLIENTS)}, workbuddy, all"
    )


def _client_config_format(client: str, target_path: Path) -> str:
    if client.strip().lower() == "codex" or target_path.suffix.lower() == ".toml":
        return "toml"
    return "json"


def _render_paste_snippet(fmt: str, server_name: str, entry: dict[str, Any]) -> str:
    if fmt == "toml":
        args_literal = ", ".join(json.dumps(str(a)) for a in entry["args"])
        return (
            f"[mcp_servers.{server_name}]\n"
            f"command = {json.dumps(str(entry['command']))}\n"
            f"args = [{args_literal}]\n"
        )
    return json.dumps({"mcpServers": {server_name: entry}}, ensure_ascii=False, indent=2) + "\n"


def _backup_existing_config(target: Path) -> Path:
    """Write a deterministic `.bak` backup alongside `target` before mutating it."""
    bak_path = target.with_name(target.name + ".bak")
    shutil.copy2(target, bak_path)
    return bak_path


def _configure_single_client(
    client: str,
    *,
    entry: dict[str, Any],
    server_name: str,
    apply: bool,
    config_path: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    c_norm = client.strip().lower()
    target = config_path.resolve() if config_path is not None else resolve_client_config_path(c_norm, home_dir=home_dir)
    fmt = _client_config_format(c_norm, target)
    existed_before = target.is_file()
    snippet = _render_paste_snippet(fmt, server_name, entry)
    backup_path: Path | None = None
    preserved_servers: list[str] = []

    if fmt == "toml":
        old_text = target.read_text(encoding="utf-8") if existed_before else ""
        rendered = _merge_toml_mcp_entry(old_text, server_name, entry)
        if apply:
            if existed_before:
                backup_path = _backup_existing_config(target)
            _atomic_write_text(target, rendered)
    else:
        data: dict[str, Any] = {}
        if existed_before:
            raw_txt = target.read_text(encoding="utf-8").strip()
            if raw_txt:
                parsed = json.loads(raw_txt)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Existing MCP config '{target}' is not a JSON object.")
                data = parsed
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            data["mcpServers"] = servers
        preserved_servers = sorted(k for k in servers if k != server_name)
        servers[server_name] = dict(entry)
        rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        if apply:
            if existed_before:
                backup_path = _backup_existing_config(target)
            _atomic_write_text(target, rendered)

    secondary_hint: str | None = None
    if c_norm == "claude":
        if os.name == "nt":
            secondary_hint = "%APPDATA%\\Claude\\claude_desktop_config.json (Claude Desktop)"
        else:
            secondary_hint = "~/Library/Application Support/Claude/claude_desktop_config.json (Claude Desktop macOS)"

    return {
        "ok": True,
        "client": c_norm,
        "format": fmt,
        "config_path": str(target),
        "secondary_path_hint": secondary_hint,
        "server_name": server_name,
        "entry": dict(entry),
        "existed_before": existed_before,
        "preserved_servers": preserved_servers,
        "dry_run": not apply,
        "applied": bool(apply),
        "written": bool(apply),
        "backup_path": str(backup_path) if backup_path else None,
        "snippet": snippet,
        "rendered_config": rendered,
        "next_step": (
            f"Restart {c_norm} to load all 47 agent-eda-flow MCP tools."
            if apply
            else f"Paste snippet into {target}, or re-run with `--apply` to merge with automatic `.bak` backup."
        ),
    }


def init_mcp_quickstart(
    client: str = "all",
    *,
    apply: bool = False,
    server_name: str = "agent-eda-flow",
    config_path: Path | None = None,
    repo_root: Path | None = None,
    home_dir: Path | None = None,
    executable_override: str | None = None,
    probe_ports: bool = True,
) -> dict[str, Any]:
    """Run environment check + generate (default dry-run) or apply MCP client configs with `.bak` backup."""
    c_norm = client.strip().lower()
    if c_norm != "all" and c_norm not in ALL_ACCEPTED_CLIENTS:
        raise ValueError(
            f"Unsupported client '{client}'. Valid: {', '.join(QUICKSTART_CLIENTS)}, workbuddy, all"
        )
    if c_norm == "all" and config_path is not None:
        raise ValueError("--config-path cannot be combined with --client all")

    doctor = inspect_mcp_environment(
        repo_root=repo_root,
        executable_override=executable_override,
        probe_ports=probe_ports,
    )
    entry = dict(doctor["recommended_entry"])
    target_clients = list(QUICKSTART_CLIENTS) if c_norm == "all" else [c_norm]
    configs = [
        _configure_single_client(
            cl,
            entry=entry,
            server_name=server_name,
            apply=apply,
            config_path=config_path if len(target_clients) == 1 else None,
            home_dir=home_dir,
        )
        for cl in target_clients
    ]

    return {
        "schema": "agent-eda-flow/mcp-quickstart/v1",
        "ok": all(c["ok"] for c in configs),
        "client": c_norm,
        "dry_run": not apply,
        "applied": bool(apply),
        "doctor": doctor,
        "clients": configs,
    }


def format_mcp_quickstart_text(result: dict[str, Any]) -> str:
    """Format human-friendly 30-second doctor report + copy-pasteable JSON/TOML snippets."""
    doc = result["doctor"]
    mode_tag = "APPLIED (written with .bak backup)" if result["applied"] else "DRY-RUN (preview only; pass --apply to write)"
    lines = [
        f"=== AgentEDA-Flow MCP Quickstart ({mode_tag}) ===",
        f"Python      : {doc['python']['version']} ({doc['python']['executable']})",
        f".venv       : {'FOUND ' + str(doc['venv']['python']) if doc['venv']['found'] else 'not found'}",
        f"uv          : {doc['uv']['version'] if doc['uv']['found'] else 'not found'}",
        f"node        : {doc['node']['version'] if doc['node']['found'] else 'not found'}",
        f"EasyEDA Pro : {doc['easyeda_pro']['edition']} {doc['easyeda_pro']['version'] or ''}".strip()
        if doc["easyeda_pro"]["found"]
        else "EasyEDA Pro : not detected (offline CLI/MCP still works)",
        f"MCP Launch  : {doc['recommended_entry']['command']} {' '.join(doc['recommended_entry']['args'])}",
    ]
    if doc["ports"]:
        port_parts = [f"{p['port']}={'OPEN' if p['open'] else 'closed'}" for p in doc["ports"]]
        lines.append(f"Local Ports : {', '.join(port_parts)}")
    if doc["warnings"]:
        lines.append("Warnings    :")
        for w in doc["warnings"]:
            lines.append(f"  - {w}")

    for cfg in result["clients"]:
        lines.append("")
        status = f"WRITTEN -> {cfg['config_path']}" if cfg["written"] else f"TARGET  -> {cfg['config_path']}"
        if cfg.get("backup_path"):
            status += f" (backup: {cfg['backup_path']})"
        lines.append(f"--- [{cfg['client']}] ({cfg['format'].upper()}) {status} ---")
        lines.append(cfg["snippet"].rstrip())
        lines.append(f"Next: {cfg['next_step']}")
    return "\n".join(lines)
