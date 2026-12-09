"""Cross-Agent MCP Auto-Installer (`agent-eda mcp-install` / MCP `eda_mcp_install`, `v1.2.0`).

Generates or safely merges the `agent-eda-flow` stdio MCP server entry into:
  - WorkBuddy (`~/.workbuddy/mcp.json`)
  - Cursor (`~/.cursor/mcp.json`)
  - Claude Code / Desktop (`~/.claude.json`)
  - Codex CLI (`~/.codex/config.toml`)
  - Antigravity (`~/.gemini/antigravity/mcp_config.json`)

Preserves all existing MCP servers in the target config file via atomic merge.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

SUPPORTED_MCP_CLIENTS = ("workbuddy", "cursor", "claude", "codex", "antigravity")


def resolve_repo_root() -> Path:
    """Locate the `agent-eda-flow` repository/package root dynamically (zero hardcoded paths)."""
    here = Path(__file__).resolve()
    candidate = here.parent.parent.parent
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return here.parent


def default_mcp_config_path(client: str, *, home_dir: Path | None = None) -> Path:
    home = (home_dir or Path.home()).resolve()
    c = client.strip().lower()
    if c == "workbuddy":
        return home / ".workbuddy" / "mcp.json"
    if c == "cursor":
        return home / ".cursor" / "mcp.json"
    if c == "claude":
        return home / ".claude.json"
    if c == "codex":
        return home / ".codex" / "config.toml"
    if c == "antigravity":
        return home / ".gemini" / "antigravity" / "mcp_config.json"
    raise ValueError(f"Unsupported MCP client '{client}'. Valid: {', '.join(SUPPORTED_MCP_CLIENTS)}")


def build_mcp_server_entry(
    *,
    repo_root: Path | None = None,
    prefer_uv: bool = True,
) -> dict[str, Any]:
    """Build a portable stdio MCP server entry (`command` + `args`)."""
    root = (repo_root or resolve_repo_root()).resolve()
    uv_bin = shutil.which("uv") if prefer_uv else None
    if uv_bin and (root / "pyproject.toml").is_file():
        return {
            "command": "uv",
            "args": ["--directory", str(root), "run", "agent-eda", "mcp"],
        }
    exe_bin = shutil.which("agent-eda")
    if exe_bin:
        return {
            "command": exe_bin,
            "args": ["mcp"],
        }
    return {
        "command": sys.executable,
        "args": ["-m", "agent_eda_flow.cli", "mcp"],
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _merge_toml_mcp_entry(existing: str, server_name: str, entry: dict[str, Any]) -> str:
    section_header = f"[mcp_servers.{server_name}]"
    args_literal = ", ".join(json.dumps(str(a)) for a in entry["args"])
    new_block = (
        f"{section_header}\n"
        f"command = {json.dumps(str(entry['command']))}\n"
        f"args = [{args_literal}]\n"
    )
    pattern = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(server_name)}\]\s*\n.*?(?=^\[|\Z)"
    )
    if pattern.search(existing):
        return pattern.sub(new_block + "\n", existing, count=1)
    sep = "\n\n" if existing.strip() else ""
    return existing.rstrip() + sep + new_block


def install_mcp_config(
    client: str,
    *,
    config_path: Path | None = None,
    server_name: str = "agent-eda-flow",
    repo_root: Path | None = None,
    dry_run: bool = False,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Install or update `agent-eda-flow` stdio MCP configuration for one client or `all`."""
    c_norm = client.strip().lower()
    if c_norm == "all":
        results = [
            install_mcp_config(
                cl,
                server_name=server_name,
                repo_root=repo_root,
                dry_run=dry_run,
                home_dir=home_dir,
            )
            for cl in SUPPORTED_MCP_CLIENTS
        ]
        return {
            "ok": all(r["ok"] for r in results),
            "client": "all",
            "dry_run": dry_run,
            "installed": results,
        }

    target = config_path.resolve() if config_path is not None else default_mcp_config_path(c_norm, home_dir=home_dir)
    entry = build_mcp_server_entry(repo_root=repo_root)
    existed_before = target.is_file()

    if target.suffix.lower() == ".toml" or c_norm == "codex":
        old_text = target.read_text(encoding="utf-8") if existed_before else ""
        new_text = _merge_toml_mcp_entry(old_text, server_name, entry)
        if not dry_run:
            _atomic_write_text(target, new_text)
        return {
            "ok": True,
            "client": c_norm,
            "config_path": str(target),
            "format": "toml",
            "server_name": server_name,
            "entry": entry,
            "existed_before": existed_before,
            "written": not dry_run,
            "dry_run": dry_run,
            "next_step": f"Restart {c_norm} to connect to all agent-eda-flow MCP tools.",
        }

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
    servers[server_name] = entry
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if not dry_run:
        _atomic_write_text(target, rendered)

    return {
        "ok": True,
        "client": c_norm,
        "config_path": str(target),
        "format": "json",
        "server_name": server_name,
        "entry": entry,
        "existed_before": existed_before,
        "preserved_servers": sorted(k for k in servers if k != server_name),
        "written": not dry_run,
        "dry_run": dry_run,
        "next_step": f"Restart {c_norm} to connect to all agent-eda-flow MCP tools.",
    }
