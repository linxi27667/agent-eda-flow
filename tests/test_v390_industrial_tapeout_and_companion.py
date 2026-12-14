"""Regression suite for `v3.9` industrial tapeout upgrades (Python core + EasyEDA Pro Companion v3.9.0).

Covers real-world findings validated on a 445-part 4-layer industrial PLC board:
  1. CPWG pour-gap impedance sweep (`6/8/10/12/15 mil`) & 4-tier impedance/Kelvin classifier;
  2. Via drill-wall clearance (`< 10 mil` fab error) & merged inner-plane anti-pad 'Swiss-cheese' slot audit
     (comparing linear dense rows vs 2-row staggered fanout);
  3. Zero-jitter orthogonal (`ortho`) GND stitching matrix & inner power-plane narrow-neck protection;
  4. EasyEDA Pro V4 silkscreen anchor compensation (`180° -> 0°` without shifting designators onto pads),
     Bottom Layer 4 `mirror=true` detection, and dual-side terminal silkscreen enlarger & pin-center aligner.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbPour, PcbVia
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.si_pi_engine import build_stackup_design_profile, classify_impedance_tiers
from agent_eda_flow.signoff_engine import (
    audit_via_wall_antipad_slots,
    plan_ground_stitch_vias,
    run_production_signoff,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_CORE_JS = REPO_ROOT / "extension" / "iframe" / "app_core.js"


def _run_core_js(expr: str) -> dict:
    script = f"""
const Core = require({json.dumps(str(APP_CORE_JS))});
const result = (() => {{
{expr}
}})();
console.log(JSON.stringify(result));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def test_v390_cpwg_gap_sweep_and_four_tier_impedance_classifier() -> None:
    """CPWG sweep shows tighter L1 pour gaps lowering Z0 monotonically, and 4-tier classifier separates RF/RMII/CAN/Kelvin."""
    prof = build_stackup_design_profile("JLC04161H-7628")
    sweep = prof["rf_50ohm_cpwg_gap_sweep"]
    assert len(sweep) == 5
    z_by_gap = {row["pour_gap_mil"]: row["computed_ohm"] for row in sweep}
    # Tighter coplanar ground gap increases lateral capacitance -> strictly lower impedance
    assert z_by_gap[6.0] < z_by_gap[8.0] < z_by_gap[10.0] < z_by_gap[12.0] < z_by_gap[15.0]
    assert abs(z_by_gap[10.0] - 50.0) <= 1.5

    tiers = classify_impedance_tiers(
        [
            "ANT_MAIN",
            "ANT_GNSS",
            "4G_DP",
            "4G_DN",
            "ETH_TXP",
            "ETH_TXN",
            "MCU_ETH_REF_CLK",
            "MCU_ETH_TXD0",
            "QSPI_CLK",
            "RS485_A",
            "RS485_B",
            "CANH",
            "CANL",
            "VCC5V",
            "VDD3V3",
            "BUCK5V_FB",
            "GND",
            "$5N3251",
        ],
        stackup_code="JLC04161H-7628",
        rf_pour_gap_mil=10.0,
    )
    assert set(tiers["tier1_controlled"]["rf_50ohm"]) == {"ANT_MAIN", "ANT_GNSS"}
    assert len(tiers["tier1_controlled"]["usb_90ohm_pairs"]) == 1
    assert len(tiers["tier1_controlled"]["diff_100ohm_pairs"]) == 1
    assert "MCU_ETH_REF_CLK" in tiers["tier2_ref_continuity"]
    assert "QSPI_CLK" in tiers["tier2_ref_continuity"]
    assert len(tiers["tier3_short_diff"]) == 2
    assert all(p["fab_coupon_needed"] is False for p in tiers["tier3_short_diff"])
    assert "BUCK5V_FB" in tiers["tier4_power_kelvin"]["kelvin_feedback"]
    assert "BUCK5V_FB" not in tiers["tier4_power_kelvin"]["power_rails"]


def _make_pcb(
    *,
    uuid: str,
    title: str,
    width: float = 3000.0,
    height: float = 2000.0,
    vias: list[PcbVia] | None = None,
    pours: list[PcbPour] | None = None,
    components: dict[str, PcbComponent] | None = None,
) -> ParsedPcb:
    v_list = vias or []
    p_list = pours or []
    c_map = components or {}
    pad_nets = [pad.net for c in c_map.values() for pad in c.pads if pad.net]
    nets = sorted({*(v.net for v in v_list if v.net), *(p.net for p in p_list if p.net), *pad_nets})
    return ParsedPcb(
        uuid=uuid,
        title=title,
        board_bbox=(0.0, 0.0, width, height),
        board_outline=[(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)],
        cutouts=[],
        layers={1: "TopLayer", 2: "BottomLayer", 15: "Inner1", 16: "Inner2"},
        nets=nets,
        components=c_map,
        tracks=[],
        vias=v_list,
        regions=[],
        pours=p_list,
        poured_count=len(p_list),
        silk_texts=[],
    )


def test_v390_via_wall_antipad_slot_audit_linear_vs_staggered() -> None:
    """Dense linear signal via wall flags Swiss-cheese slot & tight drill wall; 2-row staggered fanout passes cleanly."""
    # Case 1: Tight linear row (5 HS vias at 30 mil pitch -> 162 mil slot) + 1 ultra-tight 20 mil pair (8 mil drill wall)
    dense_vias = [
        PcbVia(via_id=f"v_hs_{i}", x=1000 + i * 30.0, y=1000.0, via_d=24.0, hole_d=12.0, net=f"MCU_SPI3_D{i}")
        for i in range(5)
    ] + [
        PcbVia(via_id="v_ta", x=2000.0, y=1000.0, via_d=24.0, hole_d=12.0, net="NET_A"),
        PcbVia(via_id="v_tb", x=2020.0, y=1000.0, via_d=24.0, hole_d=12.0, net="NET_B"),
    ]
    pcb_dense = _make_pcb(uuid="pcb_dense", title="DenseWall", vias=dense_vias)
    rep = audit_via_wall_antipad_slots(pcb_dense)
    assert len(rep["drill_wall_errors"]) == 1
    assert rep["drill_wall_errors"][0]["wall_mil"] == 8.0
    assert len(rep["antipad_slot_warnings"]) == 1
    assert rep["antipad_slot_warnings"][0]["via_count"] == 5
    assert rep["antipad_slot_warnings"][0]["has_high_speed"] is True

    # Ensure both signoff_engine and pcb_audit surface the finding
    signoff = run_production_signoff(pcb_dense)
    assert signoff["summary"]["via_drill_wall_errors"] == 1
    assert signoff["summary"]["via_wall_slot_warnings"] == 1
    assert any(f["gate"] == "S4_VIA_DRILL_WALL_TOO_TIGHT" for f in signoff["findings"])
    assert any(f["gate"] == "S6_VIA_WALL_ANTIPAD_SLOT" for f in signoff["findings"])

    audit = audit_pcb_geometry(pcb_dense)
    assert any(f["gate"] == "P11_VIA_DRILL_WALL" for f in audit["findings"])
    assert any(f["gate"] == "P11_VIA_WALL_ANTIPAD_SLOT" for f in audit["findings"])

    # Case 2: Staggered 2-row fanout (c-c >= 47.4 mil > 42 mil anti-pad merge threshold) -> 0 errors, 0 slots!
    staggered_vias = [
        PcbVia(
            via_id=f"v_st_{i}",
            x=1000 + i * 30.0,
            y=1000.0 + (45.0 if i % 2 else 0.0),
            via_d=24.0,
            hole_d=12.0,
            net=f"MCU_SPI3_D{i}",
        )
        for i in range(5)
    ]
    pcb_ok = _make_pcb(uuid="pcb_ok", title="StaggeredOK", vias=staggered_vias)
    rep_ok = audit_via_wall_antipad_slots(pcb_ok)
    assert rep_ok["drill_wall_errors"] == []
    assert rep_ok["antipad_slot_warnings"] == []


def test_v390_ortho_gnd_stitch_and_inner_power_neck_protection() -> None:
    """Ortho stitch produces exact ruler-straight columns/rows and skips vias that would sever a narrow L16 power strip."""
    narrow_eth_pour = PcbPour(
        pour_id="pr_eth_1",
        name="POUR_L3_ETH",
        net="VDD3V3_ETH",
        layer_id=16,
        bbox=(900.0, 600.0, 970.0, 1400.0),  # 70 mil wide narrow power neck (< 85 mil)
    )
    pcb = _make_pcb(uuid="pcb_ortho", title="OrthoStitch", width=2000.0, height=1600.0, pours=[narrow_eth_pour])
    plan = plan_ground_stitch_vias(
        pcb,
        perimeter_pitch_mil=200.0,
        interior_pitch_mil=200.0,
        interior_grid_style="ortho",
        edge_inset_mil=60.0,
    )
    assert plan["interior_grid_style"] == "ortho"
    assert plan["stats"]["interior_grid_vias"] > 10
    assert plan["stats"]["skipped_inner_power_neck"] >= 1
    # Verify NO planned stitching via enters the narrow 70-mil VDD3V3_ETH strip!
    for v in plan["vias"]:
        in_strip = (880.0 <= v.x <= 990.0) and (580.0 <= v.y <= 1420.0)
        assert not in_strip, f"Stitch via ({v.x}, {v.y}) pinched narrow L16 power neck!"


def test_v390_rotated_small_smd_via_in_pad_and_thermal_epad_exemption() -> None:
    """Gate P4 catches rotated small-SMD drill/ring overlaps on IC/SW pins while exempting clean pads and >=75 mil EPADs."""
    comps = {
        "U2": PcbComponent(
            comp_id="c_u2",
            designator="U2",
            layer_id=1,
            x=1845.0,
            y=3445.0,
            angle=180.0,
            pads=[
                # World-rotated horizontal SOT-223 pin 1 (86.6 x 43.3 mil)
                PcbPad(num="1", elem_id="p_u2_1", net="GND", layer_id=1, x=1723.0, y=3535.6, width=86.6, height=43.3),
            ],
        ),
        "SW2": PcbComponent(
            comp_id="c_sw2",
            designator="SW2",
            layer_id=1,
            x=3470.0,
            y=3175.0,
            angle=0.0,
            pads=[
                # World-rotated horizontal tactile switch pad (51.2 x 27.6 mil)
                PcbPad(num="2", elem_id="p_sw2_2", net="GND", layer_id=1, x=3558.6, y=3217.3, width=51.2, height=27.6),
            ],
        ),
        "U20": PcbComponent(
            comp_id="c_u20",
            designator="U20",
            layer_id=1,
            x=1055.0,
            y=2590.0,
            angle=90.0,
            pads=[
                # Clean SOIC-8 pad (70.9 x 23.1 mil) with positive +3.95 mil ring dam
                PcbPad(num="5", elem_id="p_u20_5", net="GND", layer_id=1, x=952.6, y=2665.0, width=70.9, height=23.1),
            ],
        ),
        "U1": PcbComponent(
            comp_id="c_u1",
            designator="U1",
            layer_id=1,
            x=2000.0,
            y=1000.0,
            angle=0.0,
            pads=[
                # Large QFN thermal EPAD (100 x 100 mil >= 75 mil) -> thermal via MUST be exempted
                PcbPad(num="EP", elem_id="p_u1_ep", net="GND", layer_id=1, x=2000.0, y=1000.0, width=100.0, height=100.0),
            ],
        ),
    }
    vias = [
        # Drill center literally 3.3 mil inside U2.1 copper pad (dx=-40 vs hw=43.3)
        PcbVia(via_id="v_u2", net="GND", x=1683.0, y=3535.6, via_d=24.0, hole_d=12.0),
        # Annular ring overlaps SW2.2 right edge by 6.6 mil (dx=+31 vs hw=25.6)
        PcbVia(via_id="v_sw2", net="GND", x=3589.6, y=3217.3, via_d=24.0, hole_d=12.0),
        # Clean outside U20.5 (dy=+27.5 vs hh=11.55 -> dam=+3.95 mil)
        PcbVia(via_id="v_u20", net="GND", x=952.6, y=2692.5, via_d=24.0, hole_d=12.0),
        # Intentional thermal via inside U1 large EPAD
        PcbVia(via_id="v_u1", net="GND", x=2000.0, y=1000.0, via_d=24.0, hole_d=12.0),
    ]
    pcb = _make_pcb(uuid="pcb_vip", title="SmallSmdVip", width=4200.0, height=4000.0, vias=vias, components=comps)
    audit = audit_pcb_geometry(pcb)
    vip = [f for f in audit["findings"] if f["gate"] == "P4_SMALL_SMD_VIA_IN_PAD"]
    targets = {f["item"] for f in vip}
    assert targets == {"U2.1", "SW2.2"}
    u2_f = next(f for f in vip if f["item"] == "U2.1")
    assert "drill inside pad" in u2_f["msg"]


def test_v390_hv_edge_flush_multi_island_clustering() -> None:
    """Edge-adjacent 220VAC islands flush to board edges without merging distant HV corners across the LV middle."""
    comps = {
        "RLY4": PcbComponent(
            comp_id="c_rly4",
            designator="RLY4",
            layer_id=1,
            x=2750.0,
            y=320.0,
            angle=0.0,
            pads=[
                PcbPad(num="3", elem_id="p_rly_3", net="AC_L_220V", layer_id=12, x=2680.0, y=320.0, width=70.0, height=70.0, hole_d=40.0),
                PcbPad(num="4", elem_id="p_rly_4", net="AC_NO_220V", layer_id=12, x=2820.0, y=320.0, width=70.0, height=70.0, hole_d=40.0),
            ],
        ),
        "CN_AC": PcbComponent(
            comp_id="c_cnac",
            designator="CN_AC",
            layer_id=1,
            x=250.0,
            y=1750.0,
            angle=0.0,
            pads=[
                PcbPad(num="1", elem_id="p_ac_1", net="AC_N_220V", layer_id=12, x=250.0, y=1750.0, width=80.0, height=80.0, hole_d=45.0),
            ],
        ),
    }
    pcb = _make_pcb(uuid="pcb_hv_edge", title="HvEdgeFlush", width=3000.0, height=2000.0, components=comps)
    plan = plan_ground_stitch_vias(
        pcb,
        perimeter_pitch_mil=180.0,
        interior_pitch_mil=220.0,
        interior_grid_style="ortho",
        edge_inset_mil=60.0,
        hv_clearance_mil=160.0,
    )
    # ZERO GND stitching vias may sneak into the bottom-right strip behind RLY4 or top-left strip behind CN_AC!
    for v in plan["vias"]:
        assert not (v.x >= 2500.0 and v.y <= 500.0), f"GND stitch via ({v.x}, {v.y}) snuck behind RLY4 220VAC edge!"
        assert not (v.x <= 430.0 and v.y >= 1560.0), f"GND stitch via ({v.x}, {v.y}) snuck behind CN_AC 220VAC edge!"
    # Middle low-voltage area MUST still receive normal GND stitching vias (proves multi-island clustering!)
    lv_mid = [v for v in plan["vias"] if 800.0 <= v.x <= 2200.0 and 500.0 <= v.y <= 1500.0]
    assert len(lv_mid) >= 10


def test_v390_extension_core_via_wall_ortho_stitch_silk_anchor_and_terminal_align() -> None:
    """Companion `app_core.js` v3.9.0 passes JS tests for via-wall, ortho stitch, silk anchor compensation & terminal alignment."""
    res = _run_core_js(
        """
        // 1. Ortho stitch with real large terminal pad (120x120 mil) + narrow inner power neck
        const bbox = { minX: 0, minY: 0, maxX: 2000, maxY: 1600, widthMil: 2000, heightMil: 1600, widthMm: 50.8, heightMm: 40.64 };
        const st = Core.planGndStitchVias(bbox, {
            pads: [{ x: 400, y: 400, hw: 60, hh: 60 }],
            vias: [],
            lines: [],
            keepouts: [{ minX: 1200, minY: 200, maxX: 1600, maxY: 800 }],
            innerPowerZones: [{ minX: 860, minY: 500, maxX: 930, maxY: 1300, net: "VDD3V3_ETH" }]
        }, { pitchMil: 180, edgeInsetMil: 60, includeInterior: true, interiorPitchMil: 200, gridStyle: "ortho" });
        const hitLargePad = st.vias.some(v => v.x > 315 && v.x < 485 && v.y > 315 && v.y < 485);
        const hitKeepout = st.vias.some(v => v.x > 1180 && v.x < 1620 && v.y > 180 && v.y < 820);
        const hitPowerNeck = st.vias.some(v => v.x > 840 && v.x < 950 && v.y > 480 && v.y < 1320);

        // 2. Via-wall audit
        const vw = Core.auditViaWallAndAntiPadSlots([
            { pid: "v1", x: 100, y: 100, diameter: 24, holeDiameter: 12, net: "MCU_SPI1_SCK" },
            { pid: "v2", x: 130, y: 100, diameter: 24, holeDiameter: 12, net: "MCU_SPI1_MISO" },
            { pid: "v3", x: 160, y: 100, diameter: 24, holeDiameter: 12, net: "MCU_SPI1_MOSI" },
            { pid: "v4", x: 190, y: 100, diameter: 24, holeDiameter: 12, net: "MCU_SPI1_CS" },
            { pid: "v5", x: 220, y: 100, diameter: 24, holeDiameter: 12, net: "MCU_SPI1_IO2" },
            { pid: "v6", x: 500, y: 100, diameter: 24, holeDiameter: 12, net: "SIG_A" },
            { pid: "v7", x: 520, y: 100, diameter: 24, holeDiameter: 12, net: "SIG_B" }
        ]);

        // 3. Silkscreen anchor compensation (attr 180->0 shifts y -= fontSize) & L4 mirror=true audit
        const silkIssues = Core.auditSilkscreenItems([
            { pid: "d44", source: "attr", layer: 3, text: "D44", x: 1601.8, y: 560.2, rotation: 180, fontSize: 26, lineWidth: 4.5, mirror: false },
            { pid: "l4bad", source: "string", layer: 4, text: "X0", x: 1680, y: 398, rotation: 0, fontSize: 50, lineWidth: 8, mirror: true }
        ], { minFontMil: 22, minStrokeMil: 3.8 });

        // 4. Dual-side terminal silkscreen enlarger & pin-center aligner (reproducing CN17 -95mil drift!)
        const termPlan = Core.planTerminalSilkAlignment([
            {
                designator: "CN17",
                bbox: { minX: 1547, minY: 8, maxX: 2511, maxY: 321 },
                pins: [
                    { number: "1", x: 1655, y: 190 },
                    { number: "2", x: 1805, y: 190 },
                    { number: "3", x: 1955, y: 190 }
                ]
            }
        ], [
            { pid: "t1", layer: 3, text: "X0", x: 1720, y: 380, cx: 1745, cy: 363, fontSize: 34, mirror: false },
            { pid: "t2", layer: 3, text: "X1", x: 1870, y: 380, cx: 1895, cy: 363, fontSize: 34, mirror: false },
            { pid: "b1", layer: 4, text: "X0", x: 1720, y: 380, cx: 1745, cy: 363, fontSize: 34, mirror: true }
        ], { targetFontMil: 50, targetStrokeMil: 8.0, courtyardMarginMil: 18 });

        // 5. Rotated small-SMD via-in-pad audit (raw unrotated getState_Pad vs pre-rotated alreadyRotated + EPAD exemption)
        const vipHits = Core.auditSmallSmdViaInPad([
            { ref: "U2.1", x: 1723.0, y: 3535.6, w: 43.3, h: 86.6, rotation: -90, net: "GND" },
            { ref: "U20.5", x: 952.6, y: 2665.0, w: 70.9, h: 23.1, rotation: 90, alreadyRotated: true, net: "GND" },
            { ref: "U1.EP", x: 2000.0, y: 1000.0, w: 100.0, h: 100.0, rotation: 0, net: "GND" }
        ], [
            { pid: "v_u2", x: 1683.0, y: 3535.6, diameter: 24, holeDiameter: 12, net: "GND" },
            { pid: "v_u20", x: 952.6, y: 2692.5, diameter: 24, holeDiameter: 12, net: "GND" },
            { pid: "v_u1", x: 2000.0, y: 1000.0, diameter: 24, holeDiameter: 12, net: "GND" }
        ]);

        // 6. Multi-island 220VAC HV edge-flush stitch guard (two opposite corners without swallowing middle)
        const hvSt = Core.planGndStitchVias(
            { minX: 0, minY: 0, maxX: 3000, maxY: 2000, widthMil: 3000, heightMil: 2000, widthMm: 76.2, heightMm: 50.8 },
            {
                pads: [], vias: [], lines: [], keepouts: [], innerPowerZones: [],
                hvPads: [
                    { x: 2750, y: 320, hw: 40, hh: 40 },
                    { x: 250, y: 1750, hw: 40, hh: 40 }
                ]
            },
            { pitchMil: 180, edgeInsetMil: 60, includeInterior: true, interiorPitchMil: 220, gridStyle: "ortho", hvClearanceMil: 160 }
        );
        const hvSneakBR = hvSt.vias.some(v => v.x >= 2560 && v.y <= 500);
        const hvSneakTL = hvSt.vias.some(v => v.x <= 430 && v.y >= 1560);
        const hvMidCount = hvSt.vias.filter(v => v.x >= 800 && v.x <= 2200 && v.y >= 500 && v.y <= 1500).length;

        return {
            st: { gridStyle: st.gridStyle, perim: st.perimeterCount, intr: st.interiorCount, skipNeck: st.skippedInnerPowerNeck, hitLargePad, hitKeepout, hitPowerNeck },
            vw: { drillErr: vw.drillWallErrors.length, slotWarn: vw.slotWarnings.length, spanMil: vw.slotWarnings[0] && vw.slotWarnings[0].spanMil },
            silkIssues,
            termPlan,
            vipHits,
            hvGuard: { hvSneakBR, hvSneakTL, hvMidCount }
        };
        """
    )
    assert res["st"]["gridStyle"] == "ortho"
    assert res["st"]["hitLargePad"] is False
    assert res["st"]["hitKeepout"] is False
    assert res["st"]["hitPowerNeck"] is False
    assert res["st"]["skipNeck"] >= 1

    assert res["vw"]["drillErr"] == 1
    assert res["vw"]["slotWarn"] == 1
    assert res["vw"]["spanMil"] >= 160.0

    d44_issue = next(i for i in res["silkIssues"] if i["pid"] == "d44" and i["kind"] == "UPSIDE_DOWN")
    assert d44_issue["fixPatch"]["rotation"] == 0
    # 560.2 - 26.0 = 534.2 -> compensated downward off D44.1 pad!
    assert abs(d44_issue["fixPatch"]["y"] - 534.2) < 0.05

    l4_issue = next(i for i in res["silkIssues"] if i["pid"] == "l4bad" and i["kind"] == "BOT_WRONG_MIRROR")
    assert l4_issue["fixPatch"]["mirror"] is False

    assert res["termPlan"]["totalMatched"] == 3
    t1 = next(u for u in res["termPlan"]["updates"] if u["pid"] == "t1")
    b1 = next(u for u in res["termPlan"]["updates"] if u["pid"] == "b1")
    assert t1["driftMil"] >= 85.0
    assert t1["newFont"] == 50
    assert t1["patch"]["mirror"] is False
    # L3 X = cx - W/2 < pin.x; L4 (mirror=false) X = cx + W/2 > pin.x!
    assert t1["patch"]["x"] < 1655.0
    assert b1["patch"]["x"] > 1655.0
    assert b1["patch"]["mirror"] is False

    # Rotated small-SMD via-in-pad audit: catches U2.1 drill inside pad, ignores clean pre-rotated U20.5 & thermal EPAD
    assert len(res["vipHits"]) == 1
    assert res["vipHits"][0]["padRef"] == "U2.1"
    assert res["vipHits"][0]["drillInsidePad"] is True
    assert res["vipHits"][0]["ringGapMil"] <= -11.5

    # Multi-island 220VAC edge-flush guard: zero vias sneak behind either corner while LV middle remains stitched
    assert res["hvGuard"]["hvSneakBR"] is False
    assert res["hvGuard"]["hvSneakTL"] is False
    assert res["hvGuard"]["hvMidCount"] >= 10
