"""Wave 2 (v4.4) synthetic K230-class stress tests:
1. Root `AGENTS.md` slimmed (<= 5 KB, free of legacy industrial constraints) & `max_tool_calls_per_turn >= 256`;
2. Live (`use_client_lib=True`) & Offline multi-unit splitting for 256-ball K230-class SoCs with zero dropped pins;
3. True 2D BGA Dogbone + 8L `JLC08161H` free VIPPO fanout (zero shorts/overlaps), `specctra_dsn` collar exemption,
   and `pcb_audit` P4 exemption strictly scoped to legal 6L+ BGA VIPPO (ordinary 0402/QFN still flagged);
4. LPDDR4 Byte-lane pin-swap locking & `tune_length_groups` convergence (`skew <= 25 mil`).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from agent_eda_flow.agent_runtime import StudioProjectSession, build_system_prompt
from agent_eda_flow.bga_fanout import detect_bga_arrays, synthesize_bga_fanout
from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbVia
from agent_eda_flow.hs_router import build_lpddr4_length_groups, tune_length_groups
from agent_eda_flow.llm_gateway import ProfileStore
from agent_eda_flow.notify_webhook import WebhookNotifier
from agent_eda_flow.part_facts import PartFactsStore
from agent_eda_flow.pcb_audit import audit_pcb_geometry
from agent_eda_flow.pcb_writer import TrackSpec
from agent_eda_flow.pin_swap import optimize_mcu_pin_swap
from agent_eda_flow.sch_builder import resolve_multi_unit_splits
from agent_eda_flow.specctra_dsn import export_pcb_to_dsn

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_256_k230_spec():
    """Create a synthetic 256-ball K230-class SoC with 4 balanced 64-pin domains."""
    pins: dict[str, str] = {}
    pin_defs: dict[str, str] = {}
    groups: list[dict] = []
    domains = [
        (".DDR", "DDR", 1, "DDR_IO", "LPDDR4_D"),
        (".PWR", "PWR", 2, "PWR_RAIL", "VDD_"),
        (".MIPI", "MIPI", 3, "MIPI_CSI", "CSI_"),
        (".IO", "IO", 4, "PERIPH_IO", "GPIO_"),
    ]
    ball_idx = 0
    for uid, uname, sheet, block, net_pref in domains:
        unit_pins: list[str] = []
        for k in range(64):
            row_l = "ABCDEFGHJKLMNPRT"[ball_idx // 16]
            col_n = (ball_idx % 16) + 1
            pnum = f"{row_l}{col_n}"
            ball_idx += 1
            if uname == "PWR":
                pname = f"VDD_{k}" if k < 32 else f"VSS_{k - 32}"
                net = "VDD_0V8" if k < 16 else ("VDD_1V8" if k < 32 else "GND")
            else:
                pname = f"{uname}_{k}"
                net = f"{net_pref}{k}"
            pin_defs[pnum] = pname
            pins[pnum] = net
            unit_pins.append(pnum)
        groups.append({"id": uid, "name": uname, "sheet": sheet, "block": block, "pins": unit_pins, "power": uname == "PWR"})
    return pins, pin_defs, groups


def _make_8l_bga_board(*, include_bad_0402_qfn_vips: bool = False) -> ParsedPcb:
    """Build an 8-layer `JLC08161H` board with a 10x10 0.65mm BGA (`U1`), an `0402` (`R1`), and a `QFN-48` (`U2`)."""
    pitch_mil = 0.65 / 0.0254  # 25.5906 mil
    pad_d = 12.0  # ~0.30 mm NSMD ball
    cx_bga, cy_bga = 1000.0, 1000.0
    bga_pads: list[PcbPad] = []
    nets: set[str] = {"GND", "VDD_0V8", "VDD_1V8", "SIG_R"}
    for r in range(10):
        for c in range(10):
            px = round(cx_bga + (c - 4.5) * pitch_mil, 3)
            py = round(cy_bga + (r - 4.5) * pitch_mil, 3)
            pnum = f"{'ABCDEFGHJK'[r]}{c + 1}"
            # Mix NC, GND, power rails, and unique signals inside the 10x10 grid
            if (r, c) in {(0, 0), (0, 9), (9, 0), (9, 9)}:
                net = "NC"
            elif (r + c) % 7 == 0 and 2 <= r <= 7 and 2 <= c <= 7:
                net = "GND"
            elif (r, c) in {(3, 4), (4, 5), (5, 4), (6, 5)}:
                net = "VDD_0V8"
            elif (r, c) in {(3, 5), (6, 4)}:
                net = "VDD_1V8"
            else:
                net = f"BGA_SIG_{r}_{c}"
                nets.add(net)
            bga_pads.append(PcbPad(pnum, f"bga_{pnum}", net, 1, px, py, pad_d, pad_d))

    # Ordinary 2-pin 0402 resistor (must NEVER be exempted from P4 solder-mask dam)
    r1_pads = [
        PcbPad("1", "r1_1", "SIG_R", 1, 1800.0, 600.0, 22.0, 24.0),
        PcbPad("2", "r1_2", "GND", 1, 1840.0, 600.0, 22.0, 24.0),
    ]

    # Single-ring QFN-48 (0 interior balls -> must NOT be detected as BGA or exempted from P4!)
    qfn_pads: list[PcbPad] = []
    qfn_cx, qfn_cy = 1800.0, 1200.0
    qfn_pitch = 19.685  # 0.5 mm
    half = 6.5 * qfn_pitch
    pidx = 1
    for side in range(4):
        for k in range(12):
            off = (k - 5.5) * qfn_pitch
            if side == 0:
                px, py, pw, ph = qfn_cx - half, qfn_cy + off, 28.0, 10.0
            elif side == 1:
                px, py, pw, ph = qfn_cx + off, qfn_cy - half, 10.0, 28.0
            elif side == 2:
                px, py, pw, ph = qfn_cx + half, qfn_cy + off, 28.0, 10.0
            else:
                px, py, pw, ph = qfn_cx + off, qfn_cy + half, 10.0, 28.0
            net_q = f"QFN_NET_{pidx}"
            nets.add(net_q)
            qfn_pads.append(PcbPad(str(pidx), f"qfn_{pidx}", net_q, 1, round(px, 2), round(py, 2), pw, ph))
            pidx += 1

    # Matching sink pad for SIG_R so board stays clean
    r2_pads = [
        PcbPad("1", "r2_1", "SIG_R", 1, 2050.0, 600.0, 22.0, 24.0),
        PcbPad("2", "r2_2", "GND", 1, 2090.0, 600.0, 22.0, 24.0),
    ]

    vias: list[PcbVia] = []
    if include_bad_0402_qfn_vips:
        vias.append(PcbVia("bad_r1", "SIG_R", 1800.0, 600.0, 14.0, 8.0))
        vias.append(PcbVia("bad_qfn", "QFN_NET_1", qfn_pads[0].x, qfn_pads[0].y, 14.0, 8.0))

    comps = {
        "U1": PcbComponent(comp_id="c_u1", designator="U1", layer_id=1, x=cx_bga, y=cy_bga, angle=0.0, footprint_name="BGA100_0.65", mpn="K230_SYNTH", lcsc="", value="K230_SYNTH", pads=bga_pads, bbox=(850.0, 850.0, 1150.0, 1150.0)),
        "R1": PcbComponent(comp_id="c_r1", designator="R1", layer_id=1, x=1820.0, y=600.0, angle=0.0, footprint_name="R0402", mpn="10k", lcsc="", value="10k", pads=r1_pads, bbox=(1780.0, 580.0, 1860.0, 620.0)),
        "R2": PcbComponent(comp_id="c_r2", designator="R2", layer_id=1, x=2070.0, y=600.0, angle=0.0, footprint_name="R0402", mpn="10k", lcsc="", value="10k", pads=r2_pads, bbox=(2030.0, 580.0, 2110.0, 620.0)),
        "U2": PcbComponent(comp_id="c_u2", designator="U2", layer_id=1, x=qfn_cx, y=qfn_cy, angle=0.0, footprint_name="QFN-48_0.5", mpn="MCU_QFN", lcsc="", value="MCU_QFN", pads=qfn_pads, bbox=(1650.0, 1050.0, 1950.0, 1350.0)),
    }
    layers = {
        1: {"layerId": 1, "layerName": "TopLayer", "use": True},
        2: {"layerId": 2, "layerName": "BottomLayer", "use": True},
        15: {"layerId": 15, "layerName": "Inner1_GND", "use": True},
        16: {"layerId": 16, "layerName": "Inner2_S1", "use": True},
        17: {"layerId": 17, "layerName": "Inner3_S2", "use": True},
        18: {"layerId": 18, "layerName": "Inner4_PWR", "use": True},
        19: {"layerId": 19, "layerName": "Inner5_S3", "use": True},
        20: {"layerId": 20, "layerName": "Inner6_GND", "use": True},
    }
    outline = [(0.0, 0.0), (2600.0, 0.0), (2600.0, 1800.0), (0.0, 1800.0)]
    return ParsedPcb(
        title="K230_8L",
        uuid="pcb_8l_bga",
        board_bbox=(0.0, 0.0, 2600.0, 1800.0),
        board_outline=outline,
        cutouts=[],
        layers=layers,
        nets=nets,
        components=comps,
        tracks=[],
        vias=vias,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_agents_md_lean_and_unshackled_runtime(tmp_path: Path):
    agents_path = REPO_ROOT / "AGENTS.md"
    agents_bytes = agents_path.read_bytes()
    agents_txt = agents_bytes.decode("utf-8")
    assert len(agents_bytes) <= 5120, f"AGENTS.md too large: {len(agents_bytes)} bytes"
    for banned in ("5 岛", "5-Island", "4 边", "4-Edge", "220VAC"):
        assert banned not in agents_txt, f"Legacy industrial phrase leaked into AGENTS.md: {banned!r}"
    assert "docs/REFERENCE_AND_HISTORY.md" in agents_txt
    assert (REPO_ROOT / "docs" / "REFERENCE_AND_HISTORY.md").is_file()

    sess = StudioProjectSession(
        project_id="p_unshackled",
        name="k230_test",
        project_dir=tmp_path / "proj",
        run_dir=tmp_path / "run",
        profile_store=ProfileStore(tmp_path / "profiles.json"),
        part_facts_store=PartFactsStore(tmp_path / "facts"),
        webhook_notifier=WebhookNotifier(tmp_path / "wh.json"),
    )
    assert sess.max_tool_calls_per_turn >= 256
    prompt = build_system_prompt("pcb", "k230_test", 1, 1, copilot_mode="free")
    assert len(prompt) <= 1200
    assert "第 1 轮必须" not in prompt
    assert "5 岛" not in prompt


def test_live_and_offline_256pin_k230_multi_unit_split():
    pins, pin_defs, groups = _make_256_k230_spec()
    fp_dict = {"auto": "BGA", "pins": 256}
    blocks = [{"title": "CORE", "sheet": 1, "parts": ["U1"]}]

    # 1. Offline mode: 4 functional units, 256/256 pins conserved
    off_parts = [{
        "id": "U1",
        "name": "K230_SYNTH",
        "value": "K230_SYNTH",
        "symbol": {
            "name": "SYM_K230",
            "designator": "U",
            "pitch": 100,
            "pins": [f"{pn}:{pin_defs[pn]}" for pn in pins],
        },
        "footprint": fp_dict,
        "pins": pins,
    }]
    res_off_parts, res_off_blocks, off_map = resolve_multi_unit_splits(
        off_parts, blocks, use_client_lib=False, auto_multi_unit=True, unit_groups={"U1": groups}
    )
    assert off_map["U1"] == ["U1.DDR", "U1.PWR", "U1.MIPI", "U1.IO"]
    merged_off = {}
    for u in res_off_parts[0]["units"]:
        for pn, net in u["pins"].items():
            assert pn not in merged_off
            merged_off[pn] = net
    assert merged_off == pins
    assert len(res_off_blocks) == 4

    # 2. Live (`use_client_lib=True`) single-unit oversized SoC split: no blockade, 100% conserved + metadata kept
    live_parts = [{
        "id": "U1",
        "ic": "K230_SYNTH",
        "lcsc": "C5555555",
        "mpn": "K230_SYNTH",
        "deviceUuid": "dev_k230_uuid",
        "value": "K230_SYNTH",
        "autoNC": True,
        "pins": pins,
    }]
    raw_meta = {
        "U1": {
            "id": "U1",
            "ref_prefix": "U",
            "lcsc": "C5555555",
            "mpn": "K230_SYNTH",
            "deviceUuid": "dev_k230_uuid",
            "pin_defs": pin_defs,
            "footprint": fp_dict,
        }
    }
    res_live_parts, res_live_blocks, live_map = resolve_multi_unit_splits(
        live_parts,
        blocks,
        use_client_lib=True,
        auto_multi_unit=True,
        unit_groups={"U1": groups},
        raw_parts_by_id=raw_meta,
    )
    assert live_map["U1"] == ["U1.DDR", "U1.PWR", "U1.MIPI", "U1.IO"]
    u1_live = res_live_parts[0]
    assert u1_live["lcsc"] == "C5555555"
    assert u1_live["deviceUuid"] == "dev_k230_uuid"
    assert u1_live["liveSplitFromSysLib"] is True
    merged_live = {}
    for u in u1_live["units"]:
        for pn, net in u["pins"].items():
            assert pn not in merged_live
            merged_live[pn] = net
    assert merged_live == pins
    assert {b["title"] for b in res_live_blocks} == {"DDR_IO", "PWR_RAIL", "MIPI_CSI", "PERIPH_IO"}

    # 3. Live native subPartName takes priority and preserves "ic"
    native_groups = [
        {"id": ".1", "subPartName": "K230.1", "sheet": 1, "block": "DDR", "pins": groups[0]["pins"] + groups[1]["pins"]},
        {"id": ".2", "subPartName": "K230.2", "sheet": 2, "block": "IO", "pins": groups[2]["pins"] + groups[3]["pins"]},
    ]
    res_nat_parts, _res_nat_blocks, nat_map = resolve_multi_unit_splits(
        live_parts, blocks, use_client_lib=True, unit_groups={"U1": native_groups}, raw_parts_by_id=raw_meta
    )
    assert res_nat_parts[0]["ic"] == "K230_SYNTH"
    assert nat_map["U1"] == ["U1.1", "U1.2"]
    assert res_nat_parts[0]["units"][0]["subPartName"] == "K230.1"

    # 4. Dropped pin must raise ValueError (never silent loss)
    bad_groups = [dict(g) for g in groups]
    bad_groups[0] = {**bad_groups[0], "pins": bad_groups[0]["pins"][:-1]}
    with pytest.raises(ValueError, match="omit"):
        resolve_multi_unit_splits(
            live_parts, blocks, use_client_lib=True, unit_groups={"U1": bad_groups}, raw_parts_by_id=raw_meta
        )

    # 5. Live single-unit split without footprint/hydration/schematic_only refuses to fabricate pads
    with pytest.raises(ValueError, match="requires"):
        resolve_multi_unit_splits(
            live_parts,
            blocks,
            use_client_lib=True,
            unit_groups={"U1": groups},
            raw_parts_by_id={"U1": {"id": "U1", "ref_prefix": "U", "pin_defs": pin_defs}},
        )


def test_8l_bga_dogbone_and_vippo_and_p4_audit(tmp_path: Path):
    pcb = _make_8l_bga_board()
    arrays = detect_bga_arrays(pcb)
    assert [a.designator for a in arrays] == ["U1"]  # QFN-48 U2 MUST NOT be misclassified as BGA
    assert arrays[0].rows == 10 and arrays[0].cols == 10 and arrays[0].ball_count == 100
    assert arrays[0].interior_count == 64
    assert 0.64 <= arrays[0].pitch_mm <= 0.66

    # Dogbone fanout on 8L 0.65mm BGA
    db_res = synthesize_bga_fanout(pcb, bga_vippo=False, trace_width_mil=4.0, clearance_mil=4.0)
    assert db_res["ok"] is True, db_res["warnings"]
    assert db_res["arrays"][0]["mode"] == "dogbone"
    assert db_res["arrays"][0]["integrity_issues"] == []
    assert db_res["stats"]["nc_skipped"] == 4
    assert db_res["stats"]["outer_escapes"] > 0
    assert all(v.via_d == 14.0 and v.hole_d == 8.0 for v in db_res["vias"])

    # VIPPO fanout on 8L 0.65mm BGA
    vp_res = synthesize_bga_fanout(pcb, bga_vippo=True, trace_width_mil=4.0, clearance_mil=4.0)
    assert vp_res["ok"] is True, vp_res["warnings"]
    assert vp_res["arrays"][0]["mode"] == "vippo"
    assert vp_res["arrays"][0]["integrity_issues"] == []
    assert vp_res["stats"]["nc_skipped"] == 4
    assert vp_res["stats"]["plane_vias"] > 0
    assert vp_res["stats"]["signal_vias"] > 0
    # Verify signal layer assignment spreads across all 3 inner signal layers on 8L (16, 17, 19)
    sig_lids = {lid for net, lid in vp_res["layer_assignments"].items() if net.startswith("BGA_SIG_") and lid >= 15}
    assert sig_lids == {16, 17, 19}

    # P4 audit on legal 8L BGA VIPPO: 0 false positives!
    pcb.vias = [PcbVia(f"v_{i}", v.net, v.x, v.y, v.via_d, v.hole_d) for i, v in enumerate(vp_res["vias"])]
    aud_clean = audit_pcb_geometry(pcb, bga_vippo=True)
    assert not any(f["gate"].startswith("P4_") for f in aud_clean["findings"]), aud_clean["findings"]

    # Illegal via-in-pad on ordinary 0402 (`R1`) and single-ring `QFN-48` (`U2`) MUST still trigger P4!
    pcb_bad = _make_8l_bga_board(include_bad_0402_qfn_vips=True)
    pcb_bad.vias.extend(PcbVia(f"v_{i}", v.net, v.x, v.y, v.via_d, v.hole_d) for i, v in enumerate(vp_res["vias"]))
    aud_bad = audit_pcb_geometry(pcb_bad, bga_vippo=True)
    p4_items = {(f["gate"], f["item"]) for f in aud_bad["findings"] if f["gate"].startswith("P4_")}
    assert ("P4_SMD_TOMBSTONE_DAM", "R1.1") in p4_items
    assert ("P4_SMALL_SMD_VIA_IN_PAD", "U2.1") in p4_items
    assert all(not item.startswith("U1.") for _gate, item in p4_items)

    # BoardPlan parses `bga_vippo` properly and DSN omits U1 QFN collar
    plan_file = tmp_path / "plan_8l.json"
    plan_file.write_text(
        json.dumps({
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC08161H-3313",
            "bga_vippo": True,
            "fabrication": {
                "min_track_mil": 4.0,
                "copper_clearance_mil": 4.0,
                "edge_clearance_mil": 15.0,
                "min_drill_mil": 8.0,
                "min_hole_gap_mil": 10.0,
                "min_annular_ring_mil": 3.0,
            },
        }),
        encoding="utf-8",
    )
    bp = load_board_plan(plan_file)
    assert bp.bga_vippo is True
    dsn_file = tmp_path / "k230.dsn"
    export_pcb_to_dsn(pcb, dsn_file, board_plan=bp, protected_vias=vp_res["vias"])
    dsn_txt = dsn_file.read_text(encoding="utf-8")
    assert "vk_U1_" not in dsn_txt

    plan_bad = tmp_path / "plan_bad.json"
    plan_bad.write_text(plan_file.read_text(encoding="utf-8").replace("true", '"yes"'), encoding="utf-8")
    with pytest.raises(ValueError, match="bga_vippo"):
        load_board_plan(plan_bad)


def test_lpddr4_byte_lane_pin_swap_and_length_tuning():
    # Build synthetic SoC + LPDDR4 target pads with scrambled DQ bits across BOTH byte lanes + fixed pins
    soc_pads: list[PcbPad] = []
    dram_pads: list[PcbPad] = []
    lpddr4_nets = (
        [f"LPDDR4_DQ{i}" for i in range(16)]
        + ["LPDDR4_DQS0_P", "LPDDR4_DQS0_N", "LPDDR4_DM0", "LPDDR4_DQS1_P", "LPDDR4_DQS1_N", "LPDDR4_DM1"]
        + ["LPDDR4_CLK_P", "LPDDR4_CLK_N"]
        + [f"LPDDR4_CA{i}" for i in range(6)]
    )
    for idx, net in enumerate(lpddr4_nets):
        sy = 400.0 + idx * 35.0
        # Scramble target Y coordinates across byte boundaries so unconstrained swap would illegally cross bytes!
        dy = 400.0 + ((len(lpddr4_nets) - 1 - idx) * 35.0)
        soc_pads.append(PcbPad(str(idx + 1), f"s_{idx}", net, 1, 600.0, sy, 14.0, 14.0))
        dram_pads.append(PcbPad(str(idx + 1), f"d_{idx}", net, 1, 1600.0, dy, 14.0, 14.0))

    pcb = ParsedPcb(
        title="LPDDR4",
        uuid="lpddr4_test",
        board_bbox=(0.0, 0.0, 2400.0, 1800.0),
        board_outline=[(0.0, 0.0), (2400.0, 0.0), (2400.0, 1800.0), (0.0, 1800.0)],
        cutouts=[],
        layers={lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18, 19, 20)},
        nets=set(lpddr4_nets),
        components={
            "U1": PcbComponent(comp_id="cu1", designator="U1", layer_id=1, x=600.0, y=900.0, angle=0.0, footprint_name="BGA", mpn="K230", lcsc="", value="K230", pads=soc_pads, bbox=(550.0, 380.0, 650.0, 1450.0)),
            "U2": PcbComponent(comp_id="cu2", designator="U2", layer_id=1, x=1600.0, y=900.0, angle=0.0, footprint_name="BGA", mpn="LPDDR4", lcsc="", value="LPDDR4", pads=dram_pads, bbox=(1550.0, 380.0, 1650.0, 1450.0)),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    sw = optimize_mcu_pin_swap(pcb, mcu_des="U1", allow_rotation_search=False, enforce_pinmux=True)
    fixed_nets = {row["net"] for row in sw["fixed_pin_details"]}
    for must_lock in ("LPDDR4_DQS0_P", "LPDDR4_DQS0_N", "LPDDR4_DM0", "LPDDR4_DQS1_P", "LPDDR4_DQS1_N", "LPDDR4_DM1", "LPDDR4_CLK_P", "LPDDR4_CLK_N", "LPDDR4_CA0", "LPDDR4_CA5"):
        assert must_lock in fixed_nets, f"{must_lock} must remain locked!"
    for row in sw["swap_table"]:
        old_n, new_n = row["old_net"], row["new_net"]
        if old_n.startswith("LPDDR4_DQ"):
            old_b = int(old_n.removeprefix("LPDDR4_DQ")) // 8
            new_b = int(new_n.removeprefix("LPDDR4_DQ")) // 8
            assert old_b == new_b, f"Illegal cross-byte DQ swap: {old_n} -> {new_n}"

    # Build 16-bit LPDDR4 tracks with ~180 mil spread and verify `tune_length_groups` converges <= 25 mil!
    lg_groups = build_lpddr4_length_groups(lpddr4_nets, byte_skew_mil=25.0, ca_skew_mil=25.0)
    assert [g.name for g in lg_groups] == ["LPDDR4_BYTE0", "LPDDR4_BYTE1", "LPDDR4_CA_CLK"]
    tracks: list[TrackSpec] = []
    for idx, net in enumerate(lpddr4_nets):
        y = 200.0 + idx * 50.0
        # Vary lengths across 1200..1380 mil (180 mil initial spread) on dedicated inner signal layer L3
        x_end = 1800.0 + (idx % 7) * 30.0
        tracks.append(TrackSpec(net, 16, 600.0, y, x_end, y, 4.0, False))

    empty_pcb = ParsedPcb(
        title="LPDDR4_TUNE",
        uuid="lpddr4_tune",
        board_bbox=(0.0, 0.0, 2600.0, 1900.0),
        board_outline=[(0.0, 0.0), (2600.0, 0.0), (2600.0, 1900.0), (0.0, 1900.0)],
        cutouts=[],
        layers={lid: {"layerId": lid, "use": True} for lid in (1, 2, 15, 16, 17, 18, 19, 20)},
        nets=set(lpddr4_nets),
        components={},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    tuned, rep = tune_length_groups(empty_pcb, tracks, [], lg_groups, clearance_mil=4.5)
    assert len(rep) == 3
    for r in rep:
        assert r["converged"] is True, r
        assert r["new_spread_mil"] <= 25.0, r
    assert len(tuned) > len(tracks)
    # Verify exact geometric length conservation matches reported spread
    for g in lg_groups:
        lens = [sum(math.hypot(t.x2 - t.x1, t.y2 - t.y1) for t in tuned if t.net == n) for n in g.nets]
        assert max(lens) - min(lens) <= 25.0
