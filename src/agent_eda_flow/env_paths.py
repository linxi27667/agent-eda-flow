"""Cross-machine path resolver & vault isolation guard for EasyEDA Pro automation."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

SYS_LIB_UUID = "0819f05c4eef4c71ace90d822a990e87"


@dataclass(frozen=True)
class HostEnv:
    hostname: str
    username: str
    easyeda_bin: Path
    abb_cli: Path | None
    work_root: Path


def is_inside_obsidian_vault(target_dir: Path) -> bool:
    cur = target_dir.resolve()
    return any((candidate / ".obsidian").is_dir() for candidate in (cur, *cur.parents))


def assert_not_inside_obsidian_vault(work_dir: Path) -> Path:
    resolved = work_dir.resolve()
    if is_inside_obsidian_vault(resolved):
        raise ValueError(
            f"Vault isolation violation: '{resolved}' is inside an Obsidian vault (.obsidian detected). "
            "Run EasyEDA workspaces in an external directory."
        )
    return resolved


def _first_existing(candidates: list[Path]) -> Path | None:
    for p in candidates:
        if p.exists():
            return p
    return None


def detect_host_env() -> HostEnv:
    hostname = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "UNKNOWN"
    username = os.environ.get("USERNAME") or os.environ.get("USER") or "unknown"
    home = Path.home()

    env_bin = os.environ.get("EASYEDA_BIN")
    if env_bin:
        easyeda_bin = Path(env_bin)
    else:
        which_bin = shutil.which("easyeda")
        candidates_bin = [
            home / "AppData" / "Local" / "easyeda-agent" / "bin" / "easyeda.exe",
            Path(r"C:\JensonLiu\Sotfware\easyeda-agent\bin\easyeda.exe"),
            home / ".local" / "bin" / "easyeda",
        ]
        if which_bin:
            candidates_bin.insert(0, Path(which_bin))
        easyeda_bin = _first_existing(candidates_bin) or candidates_bin[0]

    env_abb = os.environ.get("ABB_CLI")
    if env_abb:
        abb_cli: Path | None = Path(env_abb)
    else:
        abb_candidates = [
            home / "Desktop" / "AgentBrowserBridge-CrossBrowser" / "cli" / "abb.cjs",
            Path(r"C:\JensonLiu\Project\Gitproject\Linxi\agent-browser-bridge\cli" / Path("abb.cjs")),
            home / "agent-browser-bridge" / "cli" / "abb.cjs",
        ]
        abb_cli = _first_existing(abb_candidates)

    env_work = os.environ.get("EASYEDA_WORK_ROOT")
    if env_work:
        work_root = Path(env_work)
    elif Path(r"C:\JensonLiu").is_dir():
        work_root = Path(r"C:\JensonLiu\Download\Easyeda_Work")
    else:
        work_root = home / "Easyeda_Work"

    return HostEnv(
        hostname=hostname,
        username=username,
        easyeda_bin=easyeda_bin,
        abb_cli=abb_cli,
        work_root=work_root,
    )
