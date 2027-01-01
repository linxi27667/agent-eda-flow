"""agent-eda-flow: Zero-Black-Box Agent-Authored EasyEDA Pro (`.eprj3`/`.epro2`) Full-Stack Hardware Engineering & Verification MCP Platform (v4.0.0 · Wave 7.8): 47 MCP Tools, 19-Mode Deterministic PCB Rulers, Declarative Schematic Composition, RS-274X Copper LVS & Companion Extension v4.0.0."""

import tomllib
from importlib.metadata import version
from pathlib import Path

_project = Path(__file__).resolve().parents[2] / "pyproject.toml"
if _project.is_file() and Path(__file__).resolve().parent.parent.name == "src":
    __version__ = tomllib.loads(_project.read_text(encoding="utf-8"))["project"]["version"]
else:
    __version__ = version("agent-eda-flow")
