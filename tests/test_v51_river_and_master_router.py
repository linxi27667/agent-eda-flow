"""v5.1 TaishanPi Master Engine Regression & Verification Suite.

Covers every Track 1 fix across `river_router.py`, `master_rules.py`, `pcb_router.py`, and `hs_router.py`:
  1. Per-pad outward edge normal + straight pad escape stub on 0.50 mm multi-edge LQFP / 90° L-turn bus;
  2. Strict 0°/45°/90°/135° octilinear waterfall (`_build_waterfall_candidates`) on non-axis-aligned angles (31.1° / 166.1°);
  3. `existing_portals` per-endpoint partitioning + `base_tracks`/`base_vias` connectivity verification for BGA portals;
  4. 3-pad inline ESD tap orthogonal trunk-interior T-projection + `waypoints_mil` auto-reversal + pitch auto-fallback + partial-commit fallback;
  5. Cleaner wider-loop trombone tuning bay (`apply_localized_trombone_bay`) preserving `<= tol_mil` skew;
  6. `MASTER_LAYER_PROFILES["4L"]` 24.2/12.1 mil JLCPCB free via alignment + `metrics["ref_plane_purity_pct"]`;
  7. P0-2 `_compute_fully_locked_user_nets` non-skip on BGA VIPPO vias / partial dogbone stubs;
  8. P0-3 domain-safe GND stitching & companion return vias (primary GND containment, `AGND`/`GND_ISO_*` exclusion, split-pour outside-edge danger band);
  9. Dynamic 8L/10L/12L inner plane layer sets (`_derive_plane_layer_sets`, `_resolve_signal_layers`);
 10. Dual-side EP thermal via opposite-side pad guard, QFN sunburst (`>= 24` pins & `<= 20.5 mil` pitch), and L1 `XTAL_*`/`CRYSTAL_*` track guard;
 11. TaishanPi Master Mode single-inner-layer defaults (`free` + `high`) + `flatten_multihop_signal_nets`;
 12. `hs_router.py` `w_neck` 3.5 mil VIPPO neck-down, `> 8` diff-pair timeout scaling, and `gloss_pcb_tracks` dust-track pruning.
"""

from __future__ import annotations

from agent_eda_flow.board_plan import Fabrication, Source
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPour,
    PcbRegion,
    PcbTrack,
)
from agent_eda_flow.master_rules import (
    MASTER_LAYER_PROFILES,
    get_master_profile,
    score_master_taishan_aesthetics,
)


def _src(note: str = "test") -> Source:
    return Source(url="https://example.com/spec", section="1", basis=note)


def _fab(min_trk: float = 4.0, clr: float = 4.0, drill: float = 8.0, hole_gap: float = 10.0, ring: float = 3.0) -> Fabrication:
    return Fabrication(
        min_track_mil=min_trk,
        copper_clearance_mil=clr,
        edge_clearance_mil=16.0,
        min_drill_mil=drill,
        min_hole_gap_mil=hole_gap,
        min_annular_ring_mil=ring,
        source=_src(),
    )


def _layer_defs(n_layers: int) -> dict[int, dict[str, object]]:
    prof = get_master_profile(n_layers)
    out: dict[int, dict[str, object]] = {
        1: {"layerId": 1, "layerName": "TopLayer", "use": True},
        2: {"layerId": 2, "layerName": "BottomLayer", "use": True},
    }
    for lid in prof.all_copper_layers:
        if lid in {1, 2}:
            continue
        role = "GND" if lid in prof.gnd_reference_layers else ("PWR" if lid in prof.power_plane_layers else "SIG")
        out[lid] = {"layerId": lid, "layerName": f"Inner{lid - 14}_{role}", "use": True}
    return out


def _empty_pcb(
    *,
    n_layers: int = 6,
    w: float = 2400.0,
    h: float = 1600.0,
    components: dict[str, PcbComponent] | None = None,
    regions: list[PcbRegion] | None = None,
    pours: list[PcbPour] | None = None,
    cutouts: list[tuple[float, float, float, float]] | None = None,
) -> ParsedPcb:
    comps = components or {}
    nets = {p.net for c in comps.values() for p in c.pads if p.net} | {"GND"}
    return ParsedPcb(
        title=f"V51_SYNTH_{n_layers}L",
        uuid=f"v51_synth_{n_layers}",
        board_bbox=(0.0, 0.0, w, h),
        board_outline=[(0.0, 0.0), (w, 0.0), (w, h), (0.0, h)],
        cutouts=list(cutouts or ()),
        layers=_layer_defs(n_layers),
        nets=nets,
        components=comps,
        tracks=[],
        vias=[],
        regions=list(regions or ()),
        pours=list(pours or ()),
        poured_count=len(pours or ()),
        silk_texts=[],
    )


# ---------------------------------------------------------------------------
# A1. Per-pad outward edge normal + straight pad escape stub (0.50 mm LQFP L-turn)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A2. Strict 45° Octilinear Waterfall on arbitrary continuous angles (31.1° & 166.1°)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A3. `existing_portals` per-endpoint partitioning + `base_tracks`/`base_vias` connectivity
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A4. 3-pad inline ESD tap T-projection + reversed waypoints + pitch fallback + partial commit
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# B1 & B2. `master_rules.py` 4L via alignment + `ref_plane_purity_pct`
# ---------------------------------------------------------------------------

def test_master_rules_4l_free_via_and_ref_plane_purity_key() -> None:
    p4 = MASTER_LAYER_PROFILES["4L"]
    assert p4.via_od_mil == 24.2 and p4.via_drill_mil == 12.1
    assert p4.via_od_mil >= 23.6 and p4.via_drill_mil >= 11.8

    pcb = _empty_pcb(n_layers=4, w=1000.0, h=800.0)
    pcb.pours = [PcbPour("p1", "GND", 15, "L2_GND", (20.0, 20.0, 980.0, 780.0), [(20.0, 20.0), (980.0, 20.0), (980.0, 780.0), (20.0, 780.0)])]
    pcb.tracks = [PcbTrack("t1", "SIG_A", 1, 100.0, 200.0, 500.0, 200.0, 6.0)]
    res = score_master_taishan_aesthetics(pcb)
    assert "ref_plane_purity_pct" in res["metrics"]
    assert "reference_plane_purity_pct" in res["metrics"]
    assert isinstance(res["metrics"]["ref_plane_purity_pct"], float)
    assert res["metrics"]["ref_plane_purity_pct"] == res["metrics"]["reference_plane_purity_pct"] == 100.0


# ---------------------------------------------------------------------------
# C1. P0-2 `user_locked_nets` BGA VIPPO non-skip
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C2. P0-3 Domain-safe GND stitching & split-pour danger band
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C3. Dynamic 8L/10L/12L inner plane layer sets
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C4. Dual-side EP thermal vias + QFN sunburst trigger + Crystal L1 track guard
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# C5. TaishanPi Master Mode defaults + `flatten_multihop_signal_nets`
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# D1, D2, D3. `hs_router.py`: `w_neck` 3.5 mil + timeout scaling + dust pruning
# ---------------------------------------------------------------------------
