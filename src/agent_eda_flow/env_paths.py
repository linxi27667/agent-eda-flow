"""Cross-platform EasyEDA Pro CLI, Official Desktop Client (`lceda-pro` / `easyeda-pro`),
Freerouting / Fastroute, and Vault-Isolated Workspace Detector (`v0.4.0`).

Incorporates cross-platform detection patterns from official `easyeda/easyeda-cli-skill` (2026-12):
  - Detects both Mainland (`lceda-pro`) and International (`easyeda-pro`) desktop clients across
    Windows, macOS, and Linux, parsing `version` metadata (`>=4.1.70` CLI, `>=4.1.94` headless eprj3,
    `>=4.1.118` canvas-consistency wait);
  - Detects local Java + `freerouting*.jar` or Rust `fastroute` binary for Specctra `.dsn/.ses` autorouting;
  - Enforces Obsidian vault isolation (`assert_not_inside_obsidian_vault`).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SYS_LIB_UUID = "0819f05c4eef4c71ace90d822a990e87"


@dataclass(frozen=True)
class DesktopClientInfo:
    found: bool
    edition: str | None  # "lceda-pro" | "easyeda-pro" | None
    executable: Path | None
    install_dir: Path | None
    version: str | None
    supports_cli: bool
    supports_headless_eprj3: bool
    supports_canvas_wait: bool


@dataclass(frozen=True)
class AutorouterInfo:
    java_bin: Path | None
    freerouting_jar: Path | None
    fastroute_bin: Path | None


@dataclass(frozen=True)
class HostEnv:
    hostname: str
    username: str
    easyeda_bin: Path
    abb_cli: Path | None
    work_root: Path
    desktop_client: DesktopClientInfo | None = None
    autorouter: AutorouterInfo | None = None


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


def _parse_semver_tuple(ver_str: str | None) -> tuple[int, int, int]:
    if not ver_str:
        return (0, 0, 0)
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", ver_str)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _read_client_version(install_dir: Path) -> str | None:
    for rel in ("version", "resources/app/package.json", "package.json"):
        f = install_dir / rel
        if f.is_file():
            try:
                txt = f.read_text(encoding="utf-8", errors="ignore").strip()
                m = re.search(r"(\d+\.\d+\.\d+(?:\.\d+)?)", txt)
                if m:
                    return m.group(1)
            except OSError:
                continue
    return None


def detect_easyeda_desktop_client() -> DesktopClientInfo:
    """Read-only cross-platform detector for `lceda-pro` / `easyeda-pro` desktop client."""
    home = Path.home()
    candidates: list[tuple[str, Path]] = []

    for env_key, ed in (("LCEDA_PRO_CLI", "lceda-pro"), ("EASYEDA_PRO_CLI", "easyeda-pro")):
        ev = os.environ.get(env_key)
        if ev:
            candidates.append((ed, Path(ev)))

    for cmd_name in ("lceda-pro", "easyeda-pro"):
        w = shutil.which(cmd_name)
        if w:
            candidates.append((cmd_name, Path(w)))

    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        prog = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        prog86 = Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        win_roots = [local_app, prog, prog86, Path("D:/Program Files")]
        custom_tools = os.environ.get("EDA_TOOLS_ROOT")
        if custom_tools:
            win_roots.append(Path(custom_tools))
        for root in win_roots:
            candidates.extend(
                [
                    ("lceda-pro", root / "lceda-pro" / "lceda-pro.exe"),
                    ("lceda-pro", root / "JLCEDA Pro" / "lceda-pro.exe"),
                    ("easyeda-pro", root / "easyeda-pro" / "easyeda-pro.exe"),
                    ("easyeda-pro", root / "EasyEDA Pro" / "easyeda-pro.exe"),
                ]
            )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                ("lceda-pro", Path("/Applications/LCEDA-Pro.app/Contents/MacOS/lceda-pro")),
                ("easyeda-pro", Path("/Applications/EasyEDA-Pro.app/Contents/MacOS/easyeda-pro")),
            ]
        )
    else:
        candidates.extend(
            [
                ("lceda-pro", Path("/opt/lceda-pro/lceda-pro")),
                ("easyeda-pro", Path("/opt/easyeda-pro/easyeda-pro")),
                ("lceda-pro", home / ".local" / "bin" / "lceda-pro"),
                ("easyeda-pro", home / ".local" / "bin" / "easyeda-pro"),
            ]
        )

    for edition, exe in candidates:
        if exe.is_file():
            inst_dir = exe.parent
            ver = _read_client_version(inst_dir)
            vt = _parse_semver_tuple(ver)
            return DesktopClientInfo(
                found=True,
                edition=edition,
                executable=exe,
                install_dir=inst_dir,
                version=ver,
                supports_cli=(vt >= (4, 1, 70)) or ver is None,
                supports_headless_eprj3=(vt >= (4, 1, 94)),
                supports_canvas_wait=(vt >= (4, 1, 118)),
            )

    return DesktopClientInfo(
        found=False,
        edition=None,
        executable=None,
        install_dir=None,
        version=None,
        supports_cli=False,
        supports_headless_eprj3=False,
        supports_canvas_wait=False,
    )


def detect_external_autorouters() -> AutorouterInfo:
    """Detect local Java runtime, `freerouting*.jar`, or Rust `fastroute` binary."""
    home = Path.home()
    java_env = os.environ.get("JAVA_BIN")
    java_which = shutil.which("java")
    java_candidates: list[Path] = []
    if java_env:
        java_candidates.append(Path(java_env))
    if java_which:
        java_candidates.append(Path(java_which))

    # Also check bundled portable JREs in common external tool folders
    extra_roots = [Path(os.environ["EDA_TOOLS_ROOT"])] if os.environ.get("EDA_TOOLS_ROOT") else []
    for search_dir in (
        home / "Desktop" / "Easyeda_Agent",
        home / "Tools",
        *extra_roots,
    ):
        if search_dir.is_dir():
            for jexe in sorted(
                search_dir.glob("**/bin/java.exe" if sys.platform == "win32" else "**/bin/java"),
                reverse=True,
            ):
                java_candidates.append(jexe)
                break

    fr_candidates: list[Path] = []
    fr_env = os.environ.get("FREEROUTING_JAR")
    if fr_env:
        fr_candidates.append(Path(fr_env))
    for search_dir in (
        home / "Downloads",
        home / "Desktop" / "Easyeda_Agent",
        home / ".local" / "share" / "freerouting",
        home / "Tools",
        *extra_roots,
    ):
        if search_dir.is_dir():
            for jar in sorted(search_dir.glob("**/freerouting*.jar"), reverse=True):
                fr_candidates.append(jar)
                break

    fastroute_which = shutil.which("fastroute")
    return AutorouterInfo(
        java_bin=_first_existing(java_candidates),
        freerouting_jar=_first_existing(fr_candidates),
        fastroute_bin=Path(fastroute_which) if fastroute_which else None,
    )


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
            home / ".local" / "bin" / "easyeda",
        ]
        if os.environ.get("EDA_TOOLS_ROOT"):
            candidates_bin.append(
                Path(os.environ["EDA_TOOLS_ROOT"]) / "easyeda-agent" / "bin" / "easyeda.exe"
            )
        if which_bin:
            candidates_bin.insert(0, Path(which_bin))
        easyeda_bin = _first_existing(candidates_bin) or candidates_bin[0]

    env_abb = os.environ.get("ABB_CLI")
    if env_abb:
        abb_cli: Path | None = Path(env_abb)
    else:
        abb_candidates = [
            home / "Desktop" / "agent-browser-bridge" / "cli" / "abb.cjs",
            home / "agent-browser-bridge" / "cli" / "abb.cjs",
        ]
        abb_cli = _first_existing(abb_candidates)

    env_work = os.environ.get("EASYEDA_WORK_ROOT")
    work_root = Path(env_work) if env_work else (home / "Easyeda_Work")

    return HostEnv(
        hostname=hostname,
        username=username,
        easyeda_bin=easyeda_bin,
        abb_cli=abb_cli,
        work_root=work_root,
        desktop_client=detect_easyeda_desktop_client(),
        autorouter=detect_external_autorouters(),
    )


def serialize_host_env(env: HostEnv, vendor_eprj3: Path, vendor_fmt: Path) -> dict[str, Any]:
    dc = env.desktop_client
    ar = env.autorouter
    return {
        "hostname": env.hostname,
        "easyeda_bin": str(env.easyeda_bin),
        "easyeda_exists": env.easyeda_bin.exists(),
        "desktop_client": {
            "found": dc.found if dc else False,
            "edition": dc.edition if dc else None,
            "executable": str(dc.executable) if (dc and dc.executable) else None,
            "version": dc.version if dc else None,
            "supports_cli": dc.supports_cli if dc else False,
            "supports_headless_eprj3": dc.supports_headless_eprj3 if dc else False,
            "supports_canvas_wait": dc.supports_canvas_wait if dc else False,
        },
        "autorouters": {
            "builtin_45deg_astar": True,
            "java_bin": str(ar.java_bin) if (ar and ar.java_bin) else None,
            "freerouting_jar": str(ar.freerouting_jar) if (ar and ar.freerouting_jar) else None,
            "fastroute_bin": str(ar.fastroute_bin) if (ar and ar.fastroute_bin) else None,
        },
        "abb_cli": str(env.abb_cli) if env.abb_cli else None,
        "vendor_eprj3_root": str(vendor_eprj3),
        "vendor_format_root": str(vendor_fmt),
        "work_root": str(env.work_root),
    }
