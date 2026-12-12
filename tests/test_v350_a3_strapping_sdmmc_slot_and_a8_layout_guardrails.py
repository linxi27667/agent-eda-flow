"""v3.5 Clean-room tests for A3 (SDMMC Slot 0 fixed pinmap, dual-SD resource contention,
P4/C6 boot strapping determinism, C6 XTAL_P series component), A5-03/A5-04 (slotted-hole
& eccentric annular ring geometry), A6 (series-aware crystal discovery + local Buck CIN/REXT/Flash),
and A8 (anti-gaming hard layout scorecard blocking CARBON on remote X2, CIN, REXT, or missing keepouts).
"""

from __future__ import annotations

import copy
from pathlib import Path

from agent_eda_flow.board_plan import BoardPlan, Fabrication, Source, verify_board_plan
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbRegion, points_bbox
from agent_eda_flow.pcb_macros import (
    discover_pcb_architecture,
    score_pcb_layout,
    solve_carbon_hierarchical_layout,
)
from agent_eda_flow.pcb_placer import discover_crystal_clusters, synthesize_emc_keepouts_and_slots
from agent_eda_flow.power_graph import evaluate_device_power_rules


def _valid_full_p4_c6_a3_circuit() -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
    """Positive control: ESP32-P4 v1.3 + ESP32-C6 QFN-32 satisfying all A2 AND A3 constraints."""
    parts = {
        "J1": {"id": "J1", "mpn": "TYPE-C-16P", "value": "TYPE-C-16P", "dnp": False},
        "U5": {"id": "U5", "mpn": "SY8089AAAC", "value": "SY8089AAAC", "dnp": False},
        "L1": {"id": "L1", "mpn": "SWPA4020S2R2NT", "value": "2.2uH", "dnp": False},
        "R4": {"id": "R4", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "R5": {"id": "R5", "mpn": "0603WAF2202T5E", "value": "22kΩ", "dnp": False},
        "U6": {"id": "U6", "mpn": "TLV62569DBVR", "value": "TLV62569DBVR", "dnp": False},
        "L2": {"id": "L2", "mpn": "SWPA4020S1R0NT", "value": "1.0uH", "dnp": False},
        "R6": {"id": "R6", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "R7": {"id": "R7", "mpn": "0603WAF1003T5E", "value": "100kΩ", "dnp": False},
        "U7": {"id": "U7", "mpn": "TLV74325PDBVR", "value": "TLV74325PDBVR", "dnp": False},
        "R_P4_G36": {"id": "R_P4_G36", "mpn": "0603WAF1002T5E", "value": "10kΩ", "dnp": False},
        "R_C6_G8": {"id": "R_C6_G8", "mpn": "0603WAF1002T5E", "value": "10kΩ", "dnp": False},
        "L_C6_XTAL": {"id": "L_C6_XTAL", "mpn": "LQG15HN24NJ02D", "value": "24nH", "dnp": False},
        "X2": {"id": "X2", "mpn": "X322540MOB4SI", "value": "40MHz", "dnp": False},
        "CN3": {"id": "CN3", "mpn": "TF-01A", "value": "TF-01A", "dnp": False},
        "R_SDCLK": {"id": "R_SDCLK", "mpn": "0603WAF220JT5E", "value": "22Ω", "dnp": False},
        "U1": {"id": "U1", "mpn": "ESP32-P4NRW32", "value": "ESP32-P4NRW32", "dnp": False},
        "U2": {"id": "U2", "mpn": "ESP32-C6FH4", "value": "ESP32-C6FH4", "dnp": False},
    }
    pins = {
        "J1": {"A4B9": "VBUS_5V", "A1B12": "GND"},
        "U5": {"1": "VBUS_5V", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"},
        "L1": {"1": "SW_3V3", "2": "VDD_3V3"},
        "R4": {"1": "VDD_3V3", "2": "FB_3V3"},
        "R5": {"1": "FB_3V3", "2": "GND"},
        "U6": {"1": "EN_DCDC", "2": "GND", "3": "SW_HP", "4": "VDD_3V3", "5": "FB_HP"},
        "L2": {"1": "SW_HP", "2": "VDD_HP"},
        "R6": {"1": "VDD_HP", "2": "FB_HP"},
        "R7": {"1": "FB_HP", "2": "GND"},
        "U7": {"1": "VDD_3V3", "2": "GND", "3": "VDD_3V3", "4": "NC", "5": "VDD_2V5_MIPI"},
        "R_P4_G36": {"1": "VDD_3V3", "2": "P4_STRAP_G36"},
        "R_C6_G8": {"1": "VDD_3V3", "2": "C6_STRAP_G8"},
        "L_C6_XTAL": {"1": "C6_XTAL_P_IC", "2": "C6_XTAL_P_X"},
        "X2": {"1": "C6_XTAL_P_X", "2": "GND", "3": "C6_XTAL_N", "4": "GND"},
        "CN3": {"1": "TF_D2", "2": "TF_D3", "3": "TF_CMD", "4": "VDD_3V3", "5": "TF_CLK", "6": "GND", "7": "TF_D0", "8": "TF_D1"},
        "R_SDCLK": {"1": "SDIO_CLK_SRC", "2": "SDIO_CLK"},
        "U1": {
            "9": "VDD_3V3", "21": "VDD_3V3", "26": "VDD_HP",
            "41": "VDD_2V5_MIPI", "42": "CSI_D0N", "43": "CSI_D0P",
            "49": "USB_DM", "50": "USB_DP",
            "59": "VO2_PSRAM", "67": "VO2_PSRAM", "72": "VO2_PSRAM",
            "66": "P4_BOOT", "68": "P4_STRAP_G36",
            "76": "VDD_HP", "78": "FB_HP", "79": "EN_DCDC", "91": "VDD_HP",
            # Fixed SDMMC Slot 0 exact order: 80=D0, 81=D1, 82=D2, 83=D3, 84=CLK, 86=CMD
            "80": "SDIO_D0", "81": "SDIO_D1", "82": "SDIO_D2", "83": "SDIO_D3", "84": "SDIO_CLK_SRC", "86": "SDIO_CMD",
            # Routable SDMMC Slot 1 -> MicroSD TF slot
            "10": "TF_D0", "11": "TF_D1", "12": "TF_D2", "13": "TF_D3", "14": "TF_CLK", "15": "TF_CMD",
            "101": "VDD_3V3", "102": "VDD_3V3",
        },
        "U2": {
            "2": "VDD_3V3", "3": "VDD_3V3", "4": "C6_EN", "5": "VDD_3V3",
            "14": "C6_STRAP_G8", "15": "C6_BOOT", "20": "VDD_3V3",
            "23": "SDIO_CMD", "24": "SDIO_CLK", "25": "SDIO_D0", "26": "SDIO_D1", "27": "SDIO_D2", "28": "SDIO_D3",
            "29": "VDD_3V3", "30": "C6_XTAL_N", "31": "C6_XTAL_P_IC", "32": "VDD_3V3",
        },
    }
    return parts, pins


def test_v350_a3_positive_and_negative_mutations() -> None:
    """A3-01..A3-05: valid dual-SD + strapping + XTAL_P series passes cleanly; each single mutation triggers exact code."""
    parts, pins = _valid_full_p4_c6_a3_circuit()
    findings, rules = evaluate_device_power_rules(parts, pins)
    assert rules >= 8
    assert findings == [], findings

    # A3-02: Swap CMD and D0 on fixed SDMMC Slot 0 (even if nets are renamed!) -> SDMMC_PINMAP
    p_swap, n_swap = copy.deepcopy((parts, pins))
    n_swap["U1"]["80"], n_swap["U1"]["86"] = n_swap["U1"]["86"], n_swap["U1"]["80"]
    f_swap, _ = evaluate_device_power_rules(p_swap, n_swap)
    codes_swap = {(f["ref"], f["code"]) for f in f_swap}
    assert ("U1.80", "SDMMC_PINMAP") in codes_swap
    assert ("U1.86", "SDMMC_PINMAP") in codes_swap

    # A3-01: Move C6 SDIO off fixed Slot 0 onto generic GPIOs while TF also uses generic GPIOs -> SDMMC_RESOURCE
    p_res, n_res = copy.deepcopy((parts, pins))
    for old_p, new_p in (("80", "16"), ("81", "17"), ("82", "18"), ("83", "19"), ("84", "20"), ("86", "22")):
        n_res["U1"][new_p] = n_res["U1"].pop(old_p)
    f_res, _ = evaluate_device_power_rules(p_res, n_res)
    assert any(f["code"] == "SDMMC_RESOURCE" and f["ref"] == "U1" for f in f_res)

    # A3-03: Pull ESP32-P4 GPIO36 (Pin 68) LOW -> STRAP_INVALID; remove pull-up -> STRAP_UNPROVEN
    p_s1, n_s1 = copy.deepcopy((parts, pins))
    n_s1["R_P4_G36"]["1"] = "GND"
    f_s1, _ = evaluate_device_power_rules(p_s1, n_s1)
    assert any(f["code"] == "STRAP_INVALID" and f["ref"] == "U1.68" for f in f_s1)

    p_s2, n_s2 = copy.deepcopy((parts, pins))
    p_s2["R_P4_G36"]["dnp"] = True
    f_s2, _ = evaluate_device_power_rules(p_s2, n_s2)
    assert any(f["code"] == "STRAP_UNPROVEN" and f["ref"] == "U1.68" for f in f_s2)

    # A3-04: Leave ESP32-C6 GPIO8 (Pin 14) floating (no pull-up) -> STRAP_UNPROVEN
    p_c8, n_c8 = copy.deepcopy((parts, pins))
    p_c8["R_C6_G8"]["dnp"] = True
    f_c8, _ = evaluate_device_power_rules(p_c8, n_c8)
    assert any(f["code"] == "STRAP_UNPROVEN" and f["ref"] == "U2.14" for f in f_c8)

    # A3-05: Bypass C6 XTAL_P series component (direct pin 31 -> crystal) -> CLOCK_SERIES
    p_xt, n_xt = copy.deepcopy((parts, pins))
    p_xt["L_C6_XTAL"]["dnp"] = True
    n_xt["U2"]["31"] = n_xt["X2"]["1"]
    f_xt, _ = evaluate_device_power_rules(p_xt, n_xt)
    assert any(f["code"] == "CLOCK_SERIES" and f["ref"] == "U2.31" for f in f_xt)


def test_v350_a5_slotted_hole_and_eccentric_annular_ring_geometry() -> None:
    """A5-03/A5-04: valid rotated Type-C shield slot passes; misoriented slot or eccentric drill fails annular_ring."""
    src = Source("https://jlcpcb.com/capabilities/pcb-capabilities", "4L 1oz", "test")
    fab = Fabrication(6.0, 6.0, 15.0, 12.0, 12.0, 5.0, src)
    plan = BoardPlan("JLC04161H-7628", fab, (), (), (), ())

    def _pcb_with_pad(pad: PcbPad) -> ParsedPcb:
        comp = PcbComponent("c1", "CN1", 1, 500.0, 500.0, 270.0, "USB-C", "TYPE-C-16P", "", "", True, [pad], (450, 450, 550, 550))
        return ParsedPcb("PCB1", "u1", (0, 0, 2000, 2000), [(0, 0), (2000, 0), (2000, 2000), (0, 2000)], [], {1: {}, 2: {}, 15: {}, 16: {}}, {"GND"}, {"CN1": comp}, [], [], [], [], 0, [])

    # Valid Type-C shield slot: 47.244 x 78.74 oval pad, 59.055 x 31.496 slot rotated 90 deg -> 7.87 mil ring -> PASS
    good_slot = PcbPad(
        "1", "e1", "GND", 12, 500.0, 500.0, 78.74, 47.244,
        hole_d=31.496, hole_w=59.055, hole_h=31.496, hole_type="SLOT",
        hole_rel_angle=90.0, pad_offset_x=-0.006, pad_offset_y=-0.003,
        plated=True, pad_local_w=47.244, pad_local_h=78.74,
    )
    rep_good = verify_board_plan(_pcb_with_pad(good_slot), plan)
    assert rep_good["passed"] is True, rep_good["checks"]

    # Broken slot orientation (relativeAngle=0 -> 59.055 slot cuts across 47.244 pad!) -> FAIL annular_ring
    bad_rot = copy.deepcopy(good_slot)
    bad_rot.hole_rel_angle = 0.0
    rep_bad_rot = verify_board_plan(_pcb_with_pad(bad_rot), plan)
    assert rep_bad_rot["passed"] is False
    assert any(ch["rule"] == "annular_ring" and not ch["passed"] for ch in rep_bad_rot["checks"])

    # True eccentric ring breakout on round pad -> FAIL annular_ring
    bad_ecc = PcbPad(
        "1", "e2", "GND", 12, 500.0, 500.0, 50.0, 50.0,
        hole_d=30.0, hole_w=30.0, hole_h=30.0, hole_type="ROUND",
        hole_rel_angle=0.0, pad_offset_x=7.0, pad_offset_y=0.0,
        plated=True, pad_local_w=50.0, pad_local_h=50.0,
    )
    rep_ecc = verify_board_plan(_pcb_with_pad(bad_ecc), plan)
    assert rep_ecc["passed"] is False
    assert any(ch["rule"] == "annular_ring" and not ch["passed"] for ch in rep_ecc["checks"])


def test_v350_a6_series_crystal_discovery_and_a8_anti_gaming_scorecard() -> None:
    """Series XTAL_P inductor keeps parent_ic intact; A8 hard-blocks CARBON on remote X2, Buck CIN, REXT, or missing keepouts."""
    def _mk_comp(des: str, mpn: str, x: float, y: float, pads_spec: list[tuple[str, float, float, str]]) -> PcbComponent:
        pads = [PcbPad(pn, f"{des}_{pn}", net, 1, x + dx, y + dy, 20.0, 20.0) for pn, dx, dy, net in pads_spec]
        xs = [p.x - 15.0 for p in pads] + [p.x + 15.0 for p in pads]
        ys = [p.y - 15.0 for p in pads] + [p.y + 15.0 for p in pads]
        return PcbComponent(des, des, 1, x, y, 0.0, mpn, mpn, "", mpn, True, pads, (min(xs), min(ys), max(xs), max(ys)))

    comps = {
        "U1": _mk_comp("U1", "ESP32-P4NRW32", 1800, 1400, [
            ("9", -180, 0, "VDD_3V3"), ("48", 0, -180, "CSI_REXT"), ("99", 180, 30, "P4_XTAL_N"), ("100", 180, -30, "P4_XTAL_P"), ("105", 0, 0, "GND"),
        ]),
        "R14": _mk_comp("R14", "4.02kΩ", 1800, 1100, [("1", -25, 0, "CSI_REXT"), ("2", 25, 0, "GND")]),
        "X1": _mk_comp("X1", "40MHz", 2100, 1400, [("1", -40, -30, "P4_XTAL_P"), ("2", 40, -30, "GND"), ("3", 40, 30, "P4_XTAL_N"), ("4", -40, 30, "GND")]),
        "C15": _mk_comp("C15", "18pF", 2200, 1340, [("1", -25, 0, "P4_XTAL_P"), ("2", 25, 0, "GND")]),
        "C16": _mk_comp("C16", "18pF", 2200, 1460, [("1", -25, 0, "P4_XTAL_N"), ("2", 25, 0, "GND")]),
        "U2": _mk_comp("U2", "ESP32-C6FH4", 3000, 2100, [
            ("1", 0, 90, "RF_ANT"), ("2", -90, 0, "VDD_3V3"), ("30", 90, 20, "C6_XTAL_N"), ("31", 90, -20, "C6_XTAL_P_IC"), ("33", 0, 0, "GND"),
        ]),
        "L_XTAL": _mk_comp("L_XTAL", "24nH", 3150, 2080, [("1", -25, 0, "C6_XTAL_P_IC"), ("2", 25, 0, "C6_XTAL_P_X")]),
        "X2": _mk_comp("X2", "40MHz", 3280, 2100, [("1", -40, -30, "C6_XTAL_P_X"), ("2", 40, -30, "GND"), ("3", 40, 30, "C6_XTAL_N"), ("4", -40, 30, "GND")]),
        "C35": _mk_comp("C35", "18pF", 3400, 2040, [("1", -25, 0, "C6_XTAL_P_X"), ("2", 25, 0, "GND")]),
        "C36": _mk_comp("C36", "18pF", 3400, 2160, [("1", -25, 0, "C6_XTAL_N"), ("2", 25, 0, "GND")]),
        "U5": _mk_comp("U5", "SY8089AAAC", 900, 900, [
            ("1", -40, 30, "VBUS_5V"), ("2", -40, 0, "GND"), ("3", 40, 0, "SW_3V3"), ("4", -40, -30, "VBUS_5V"), ("5", 40, -30, "FB_3V3"),
        ]),
        "L1": _mk_comp("L1", "2.2uH", 1120, 900, [("1", -60, 0, "SW_3V3"), ("2", 60, 0, "VDD_3V3")]),
        "C_IN5": _mk_comp("C_IN5", "10uF", 780, 870, [("1", -25, 0, "VBUS_5V"), ("2", 25, 0, "GND")]),
        "C_OUT5": _mk_comp("C_OUT5", "22uF", 1250, 900, [("1", -25, 0, "VDD_3V3"), ("2", 25, 0, "GND")]),
    }
    # Give L1 realistic body >= 120 mil so keepouts are required
    comps["L1"].bbox = (1040, 820, 1200, 980)
    pcb = ParsedPcb(
        "PCB1", "u_a8", (0, 0, 3800, 2800), [(0, 0), (3800, 0), (3800, 2800), (0, 2800)],
        [], {1: {}, 2: {}, 15: {}, 16: {}},
        {p.net for c in comps.values() for p in c.pads if p.net}, comps, [], [], [], [], 0, [],
    )
    # 1) Series-aware crystal discovery resolves U2 via L_XTAL
    clusters = {cl["xtal"]: cl for cl in discover_crystal_clusters(pcb)}
    assert clusters["X2"]["parent_ic"] == "U2"
    assert clusters["X2"]["series_parts"] == ["L_XTAL"]

    # 2) Layout + keepouts -> clean CARBON
    arch = discover_pcb_architecture(pcb)
    assert "R14" in arch["rext_resistors"]
    sol = solve_carbon_hierarchical_layout(pcb, pcb.board_bbox)
    for des, (nx, ny, nang, nlid) in sol["placements"].items():
        c = pcb.components[des]
        dx, dy = nx - c.x, ny - c.y
        c.x, c.y, c.angle, c.layer_id = nx, ny, nang, nlid
        for p in c.pads:
            p.x += dx
            p.y += dy
        c.bbox = (c.bbox[0] + dx, c.bbox[1] + dy, c.bbox[2] + dx, c.bbox[3] + dy)
    exp_regs, _ = synthesize_emc_keepouts_and_slots(pcb)
    pcb.regions = [
        PcbRegion(f"k_{i}", r.layer_id, list(r.prohibit_types), points_bbox(r.polygon), list(r.polygon), r.name)
        for i, r in enumerate(exp_regs)
    ]
    sc_ok = score_pcb_layout(pcb)
    assert sc_ok["grade"] == "CARBON" and sc_ok["hard_blocked"] is False, sc_ok

    def _move(board: ParsedPcb, ref: str, tx: float, ty: float) -> None:
        c = board.components[ref]
        dx, dy = tx - c.x, ty - c.y
        c.x, c.y = tx, ty
        for p in c.pads:
            p.x += dx
            p.y += dy
        c.bbox = (c.bbox[0] + dx, c.bbox[1] + dy, c.bbox[2] + dx, c.bbox[3] + dy)

    # 3) Single-mutation anti-gaming: deleting keepouts -> L_MISSING_KEEPOUTS, hard_blocked
    b_noreg = copy.deepcopy(pcb)
    b_noreg.regions = []
    sc_nr = score_pcb_layout(b_noreg)
    assert sc_nr["hard_blocked"] is True and sc_nr["grade"] != "CARBON"
    assert any(f["code"] == "L_MISSING_KEEPOUTS" for f in sc_nr["findings"])

    # 4) Single-mutation anti-gaming: moving X2 to far corner -> L_CLOCK_LOOP_REMOTE, NEVER 94 CARBON!
    b_x2 = copy.deepcopy(pcb)
    _move(b_x2, "X2", 235.0, 2650.0)
    sc_x2 = score_pcb_layout(b_x2)
    assert sc_x2["hard_blocked"] is True and sc_x2["grade"] != "CARBON"
    assert any(f["code"] == "L_CLOCK_LOOP_REMOTE" for f in sc_x2["findings"])

    # 5) Single-mutation anti-gaming: moving Buck CIN to far corner -> L_CIN_REMOTE, hard_blocked
    b_cin = copy.deepcopy(pcb)
    _move(b_cin, "C_IN5", 3500.0, 2600.0)
    sc_cin = score_pcb_layout(b_cin)
    assert sc_cin["hard_blocked"] is True and sc_cin["grade"] != "CARBON"
    assert any(f["code"] == "L_CIN_REMOTE" for f in sc_cin["findings"])

    # 6) Single-mutation anti-gaming: moving R14 (CSI_REXT) to far corner -> L_REXT_REMOTE, hard_blocked
    b_rext = copy.deepcopy(pcb)
    _move(b_rext, "R14", 235.0, 2650.0)
    sc_rext = score_pcb_layout(b_rext)
    assert sc_rext["hard_blocked"] is True and sc_rext["grade"] != "CARBON"
    assert any(f["code"] == "L_REXT_REMOTE" for f in sc_rext["findings"])

    # 7) Single-mutation anti-gaming: moving Buck inductor L1 far from U5.SW -> L_SW_NODE_REMOTE, hard_blocked
    b_sw = copy.deepcopy(pcb)
    _move(b_sw, "L1", 3400.0, 2500.0)
    sc_sw = score_pcb_layout(b_sw)
    assert sc_sw["hard_blocked"] is True and sc_sw["grade"] != "CARBON"
    assert any(f["code"] == "L_SW_NODE_REMOTE" for f in sc_sw["findings"])

    # 8) Regulator local switching/feedback nets with VDD_ prefix must NOT be treated as global rails
    from agent_eda_flow.pcb_macros import _is_global_rail
    from agent_eda_flow.pcb_placer import solve_an2867_crystal_sandwich
    from agent_eda_flow.workflow_compiler import audit_crystal_sandwich_order

    assert _is_global_rail("VDD_3V3_SW") is False
    assert _is_global_rail("VDD_HP_FB") is False
    assert _is_global_rail("VDD_3V3_EN") is False
    assert _is_global_rail("VDD_3V3") is True

    # 9) Series-aware AN2867 crystal placement places L_XTAL inline and S4 audit accepts ic_net_a/b
    macro_pos = solve_an2867_crystal_sandwich(pcb, clusters["X2"], (pcb.components["U2"].x, pcb.components["U2"].y, 0.0, 1))
    assert "L_XTAL" in macro_pos and "X2" in macro_pos
    b_ser = copy.deepcopy(pcb)
    for ref, (nx, ny, nang, nlid) in macro_pos.items():
        c = b_ser.components[ref]
        dx, dy = nx - c.x, ny - c.y
        c.x, c.y, c.angle, c.layer_id = nx, ny, nang, nlid
        for p in c.pads:
            p.x += dx
            p.y += dy
    x2_audit = next(r for r in audit_crystal_sandwich_order(b_ser) if r["xtal"] == "X2")
    assert x2_audit["inline_order_ok"] is True


def test_v350_sch_builder_net_sanitization_and_sync_buck_ldo_topologies(tmp_path: Path) -> None:
    """Real Flash regression: leading `$` user nets, dict sheet/block specs, TLV62569 R_en, TLV743 LDO, and mixed passive_bank."""
    from agent_eda_flow.sch_builder import _sanitize_user_net_name, build_schematic_from_spec

    assert _sanitize_user_net_name("$VDD_VO3") == "VDD_VO3"
    assert _sanitize_user_net_name("@VDD_3V3") == "VDD_3V3"
    assert _sanitize_user_net_name("$1N76") == "$1N76"

    spec = {
        "name": "V350SchRegression",
        "sheets": [{"name": "PowerTree"}],
        "blocks": [
            {"name": "5V_to_3V3_Buck", "sheet": 1, "parts": ["U1", "L1", "C1", "C2", "C3", "C4", "R1", "R2", "R3"]},
            {"name": "3V3_to_2V5_LDO", "sheet": 1, "parts": ["U2", "C5", "C6"]},
            {"name": "MixedStraps", "sheet": 1, "parts": ["C10", "C11", "R10", "R11", "R12", "R13"]},
        ],
        "parts": [
            {"id": "U1", "value": "TLV62569DBVR", "mpn": "TLV62569DBVR", "lcsc": "C141836", "footprint": "SOT-23-5",
             "pins": {"1": "EN_3V3", "2": "GND", "3": "SW_3V3", "4": "VBUS_5V", "5": "FB_3V3"}},
            {"id": "L1", "value": "2.2uH", "footprint": "0805", "pins": {"1": "SW_3V3", "2": "VDD_3V3"}},
            {"id": "C1", "value": "10uF", "footprint": "0805", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C2", "value": "100nF", "footprint": "0402", "pins": {"1": "VBUS_5V", "2": "GND"}},
            {"id": "C3", "value": "22uF", "footprint": "0805", "pins": {"1": "VDD_3V3", "2": "GND"}},
            {"id": "C4", "value": "100nF", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "GND"}},
            {"id": "R1", "value": "100k", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "FB_3V3"}},
            {"id": "R2", "value": "22.1k", "footprint": "0402", "pins": {"1": "FB_3V3", "2": "GND"}},
            {"id": "R3", "value": "100k", "footprint": "0402", "pins": {"1": "VBUS_5V", "2": "EN_3V3"}},
            {"id": "U2", "value": "TLV74325PDBVR", "mpn": "TLV74325PDBVR", "lcsc": "C485154", "footprint": "SOT-23-5",
             "pins": {"1": "VDD_3V3", "2": "GND", "3": "VDD_3V3", "4": "NC", "5": "$VDD_2V5"}},
            {"id": "C5", "value": "1uF", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "GND"}},
            {"id": "C6", "value": "1uF", "footprint": "0402", "pins": {"1": "$VDD_2V5", "2": "GND"}},
            {"id": "C10", "value": "1uF", "footprint": "0603", "pins": {"1": "MIC_N", "2": "GND"}},
            {"id": "C11", "value": "1uF", "footprint": "0603", "pins": {"1": "SPK_BYP", "2": "GND"}},
            {"id": "R10", "value": "10k", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "SD_D0"}},
            {"id": "R11", "value": "10k", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "SD_D1"}},
            {"id": "R12", "value": "10k", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "SD_D2"}},
            {"id": "R13", "value": "10k", "footprint": "0402", "pins": {"1": "VDD_3V3", "2": "SD_D3"}},
        ],
    }
    res = build_schematic_from_spec(spec, tmp_path / "out", use_client_lib=False)
    assert not (res.get("erc") or {}).get("errors"), res.get("erc")
    sheets = ((res.get("erc") or {}).get("stats") or {}).get("sheets") or []
    assert sheets and sheets[0]["sheet"].endswith("/PowerTree")
