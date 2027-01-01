# -*- mode: python ; coding: utf-8 -*-
"""Reproducible PyInstaller specification for zero-Python portable `agent-eda` builds.

Usage:
  pyinstaller --noconfirm packaging/pyinstaller_agent_eda.spec
  AEF_BUNDLE_MODE=onefile pyinstaller --noconfirm packaging/pyinstaller_agent_eda.spec
"""

from __future__ import annotations

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()  # noqa: F821
REPO_ROOT = SPEC_DIR.parent
SRC_DIR = REPO_ROOT / "src"
PKG_DIR = SRC_DIR / "agent_eda_flow"
ENTRY_SCRIPT = SPEC_DIR / "pyinstaller_entry.py"

BUNDLE_MODE = os.environ.get("AEF_BUNDLE_MODE", "onedir").strip().lower()

datas = [
    (str(PKG_DIR / "data"), "agent_eda_flow/data"),
    (str(REPO_ROOT / "pyproject.toml"), "."),
]
datas += collect_data_files("agent_eda_flow", includes=["data/**/*"])

hiddenimports = sorted(set(collect_submodules("agent_eda_flow")))

a = Analysis(  # noqa: F821
    [str(ENTRY_SCRIPT)],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "PIL.ImageTk"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)  # noqa: F821

if BUNDLE_MODE == "onefile":
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="agent-eda",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
    )
else:
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="agent-eda",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
    )
    coll = COLLECT(  # noqa: F821
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="agent-eda",
    )
