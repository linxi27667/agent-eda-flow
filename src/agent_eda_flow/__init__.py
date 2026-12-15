"""agent-eda-flow: Agent-native EasyEDA Pro (`.eprj3`/`.epro2`) Full-Stack Hardware Engineering & Verification MCP Platform (v2.0.0): Datasheet-Grade Multi-Unit & Orthogonal-Wired Schematics, 5-Island 4-Edge Modular PCB Engine, 112/112 Live SYS_LIB Verified Catalog & Zero-Fake-Green Full-Stack Sign-Off."""

import tomllib
from importlib.metadata import version
from pathlib import Path

_project = Path(__file__).resolve().parents[2] / "pyproject.toml"
if _project.is_file() and Path(__file__).resolve().parent.parent.name == "src":
    __version__ = tomllib.loads(_project.read_text(encoding="utf-8"))["project"]["version"]
else:
    __version__ = version("agent-eda-flow")
