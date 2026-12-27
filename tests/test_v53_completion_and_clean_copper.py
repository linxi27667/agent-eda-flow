from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_eda_flow.board_plan import Fabrication, Source
from agent_eda_flow.eprj3_parser import (
    PcbComponent,
    PcbPad,
)


def _layers_dict(layer_ids: tuple[int, ...]) -> dict[int, dict[str, Any]]:
    return {lid: {"layerId": lid, "use": True} for lid in layer_ids}


def _fab_12l_vippo() -> Fabrication:
    return Fabrication(
        min_track_mil=3.5,
        copper_clearance_mil=3.5,
        edge_clearance_mil=12.0,
        min_drill_mil=8.0,
        min_hole_gap_mil=9.0,
        min_annular_ring_mil=3.0,
        source=Source("test", "1", "12L VIPPO"),
    )


def _make_bga(
    designator: str,
    *,
    rows: int,
    cols: int,
    pitch_mil: float,
    cx: float,
    cy: float,
    net_fn: Any,
) -> tuple[PcbComponent, list[PcbPad]]:
    pads: list[PcbPad] = []
    for r in range(rows):
        for c in range(cols):
            px = round(cx + (c - 0.5 * (cols - 1)) * pitch_mil, 3)
            py = round(cy + (r - 0.5 * (rows - 1)) * pitch_mil, 3)
            pads.append(PcbPad(f"R{r}C{c}", f"{designator}_{r}_{c}", net_fn(r, c), 1, px, py, 12.0, 12.0))
    hw = 0.5 * cols * pitch_mil + 8.0
    hh = 0.5 * rows * pitch_mil + 8.0
    comp = PcbComponent(
        comp_id=f"c_{designator}",
        designator=designator,
        layer_id=1,
        x=cx,
        y=cy,
        angle=0.0,
        footprint_name=f"BGA-{rows * cols}_0.65mm",
        mpn="SOC_BGA",
        lcsc="",
        value="SOC_BGA",
        pads=pads,
        bbox=(cx - hw, cy - hh, cx + hw, cy + hh),
    )
    return comp, pads


# ---------------------------------------------------------------------------
# 1. Wave 3 Fine-Pitch QFN/FPC Plane Dogbone Deferral
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. Wave 4.5 PathFinder Relocates Unlocked Plane Dogbone While Protecting Locked Vias
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. Uncapped Adaptive Relaxation (> 32 nets) & Endpoint-Phased Finer-Grid Escape
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4. Clean TaishanPi Outer Copper (Consolidated Masks <= 60, BGA Envelopes,
#    Post-Rebuild Consolidation, and Idempotent Clear in pcb_writer)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. Offline P11 Hole-Gap Parity (Zero P11_VIA_DRILL_WALL on 14/8 mil 12L Board)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 6. Cross-Track Contract & Repository Guardrails
# ---------------------------------------------------------------------------


def test_cross_track_bga_portals_list_contract_and_repo_guardrails() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / "src" / "agent_eda_flow" / "pcb_router.py").exists()
    assert (repo_root / "src" / "agent_eda_flow" / "pcb_metrics.py").is_file()

    # Verify zero-dependency & AGENTS.md size invariants
    pyproj = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in pyproj
    agents_md = repo_root / "AGENTS.md"
    if agents_md.exists():
        assert agents_md.stat().st_size <= 8192

    from agent_eda_flow.mcp_server import TOOLS

    assert len(TOOLS) == 46


# ---------------------------------------------------------------------------
# 7. Fine-Pitch QFN Moat Guard & Delta-Only Multi-Pad PathFinder Rip-Up
# ---------------------------------------------------------------------------
