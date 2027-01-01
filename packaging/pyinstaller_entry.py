"""Standalone entry point for PyInstaller frozen builds of `agent-eda`."""

from __future__ import annotations

import sys

from agent_eda_flow.cli import main

if __name__ == "__main__":
    sys.exit(main())
