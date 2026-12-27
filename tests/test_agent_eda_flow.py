"""Comprehensive test suite & clean-room hygiene gate for `agent-eda-flow` v0.5.0."""

from __future__ import annotations

import copy
import io
import json
import math
import re
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_eda_flow.audit import LCSC_RE, audit_enet_data
from agent_eda_flow.blocks import get_block, instantiate_block, list_blocks
from agent_eda_flow.bom_optimizer import optimize_bom_from_enet
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.env_paths import assert_not_inside_obsidian_vault
from agent_eda_flow.eprj3_bridge import (
    block_to_eprj3_fragment,
    get_vendor_eprj3_root,
    run_full_eprj3_gates,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbPour,
    PcbRegion,
    PcbSilkText,
    PcbTrack,
    PcbVia,
    extract_enet_from_project,
)
from agent_eda_flow.handoff import generate_handoff_bundle
from agent_eda_flow.ibom import render_ibom_html
from agent_eda_flow.lib_builder import validate_custom_part_spec
from agent_eda_flow.mcp_server import dispatch_tool, run_mcp_stdio
from agent_eda_flow.pcb_audit import audit_pcb_geometry, render_pcb_audit_svg
from agent_eda_flow.pcb_placer import auto_place_pcb
from agent_eda_flow.pcb_router import (
    _chamfer_90deg_polyline,
    route_pcb_builtin,
    tune_diff_pair_lengths,
)
from agent_eda_flow.pcb_writer import TrackSpec
from agent_eda_flow.physics_solver import parse_eng_value, solve_schematic_physics
from agent_eda_flow.sch_kit import (
    build_4pin_crystal_plan,
    check_boxes_against_frames,
    compute_bento_frame_rect,
    compute_pin_gap_bridges,
    get_opc_spec,
    is_valid_sys_lib_uuid,
    snap5,
)
from agent_eda_flow.si_pi_engine import (
    audit_pcb_power_integrity,
    build_stackup_design_profile,
    calc_ipc2152_trace_current,
)
from agent_eda_flow.spec_gate import init_task_workspace, validate_design_spec
from agent_eda_flow.specctra_dsn import parse_ses_routes
from agent_eda_flow.spice_gen import generate_spice_deck

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_DIR = REPO_ROOT / "examples" / "stm32f407-industrial-4g"

BANNED_CLEANROOM_PATTERNS = re.compile(
    r"(高昌|赫力|中举|本新机电|举升机|刘峻丞|GC-4G-CTRL|GcCarLifts|GcMes|GcBenxin|K3Cloud"
    r"|juncheng\.liu|GZDZ0098|JcDesktop|Jclaptop|JensonLiu|Obsidian_Knowledge_Vault"
    r"|AgentBrowserBridge-CrossBrowser|10\.1\.3\.|9f57e113|a1cf06b8|6937c648)",
    re.IGNORECASE,
)


def test_cleanroom_hygiene_zero_employer_leaks():
    """Ensure the public repository (including vendored files & manuals) contains zero private/employer leaks."""
    checked = 0
    for p in REPO_ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(
            part in p.parts
            for part in (".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", "out")
        ):
            continue
        if p.name == "test_agent_eda_flow.py":
            continue
        if p.suffix.lower() in {".py", ".md", ".json", ".toml", ".yml", ".yaml", ".js", ".mjs"}:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            m = BANNED_CLEANROOM_PATTERNS.search(txt)
            assert m is None, f"Clean-room leak '{m.group(0)}' found in {p.relative_to(REPO_ROOT)}"
            checked += 1
    assert checked >= 55


def test_open_source_skill_playbook_completeness_and_links():
    """Ensure all 14 playbook manuals exist, have zero wiki-links, and resolve relative links."""
    skill_dir = REPO_ROOT / "skills" / "agent-eda-flow"
    refs_dir = skill_dir / "references"
    assert (skill_dir / "SKILL.md").is_file()
    ref_files = sorted(refs_dir.glob("*.md"))
    assert len(list(refs_dir.glob("sch-[0-9][0-9]-*.md"))) == 8
    assert len(list(refs_dir.glob("pcb-[0-9][0-9]-*.md"))) == 6
    assert (refs_dir / "pcb-design-sources.md").is_file()
    assert (refs_dir / "pcb-design-workflow.md").is_file()

    md_link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    docs_to_check = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "README_EN.md",
        skill_dir / "SKILL.md",
        *ref_files,
    ]
    links_checked = 0
    for doc in docs_to_check:
        txt = doc.read_text(encoding="utf-8")
        # Ensure zero unported Obsidian [[wiki-links]] outside fenced code blocks
        txt_no_code = re.sub(r"```.*?```", "", txt, flags=re.DOTALL)
        txt_no_code = re.sub(r"`[^`]*`", "", txt_no_code)
        rel_doc = doc.relative_to(REPO_ROOT)
        assert "[[" not in txt_no_code, f"Unported Obsidian wiki-link in {rel_doc}"

        for raw_target in md_link_re.findall(txt_no_code):
            target = raw_target.strip().split("#", 1)[0].strip()
            if not target or target.startswith(("http://", "https://", "mailto:")):
                continue
            resolved = (doc.parent / target).resolve()
            assert resolved.exists(), (
                f"Broken relative link '{raw_target}' in {rel_doc} -> {resolved}"
            )
            links_checked += 1
    assert links_checked >= 40


def test_vault_isolation_and_spec_freeze_gate():
    with tempfile.TemporaryDirectory() as tmp:
        fake_vault = Path(tmp) / "ObsVault"
        (fake_vault / ".obsidian").mkdir(parents=True)
        with pytest.raises(ValueError):
            assert_not_inside_obsidian_vault(fake_vault / "work")

        wdir = Path(tmp) / "ext_work"
        manifest = init_task_workspace("pilot-board", "uuid-001", wdir)
        spec_file = Path(manifest["designSpec"])
        assert not validate_design_spec(spec_file)["passed"]

    example_spec = EXAMPLE_DIR / "design-spec.md"
    res = validate_design_spec(example_spec)
    assert res["passed"] is True, res


def test_geometry_crystal_and_bento_overflow():
    assert snap5(12.6) == 15
    assert is_valid_sys_lib_uuid("0819f05c4eef4c71ace90d822a990e87")
    assert not is_valid_sys_lib_uuid("short_id")
    assert get_opc_spec("LEFT", "OUT", "MCU_TX", 100, 200)["rotation"] == 180
    assert get_opc_spec("RIGHT", "OUT", "MCU_TX", 300, 200)["rotation"] == 0

    plan = build_4pin_crystal_plan(
        cx=500,
        cy=500,
        xtal_pins={
            "1": {"x": 480, "y": 490},
            "2": {"x": 520, "y": 490},
            "3": {"x": 520, "y": 510},
            "4": {"x": 480, "y": 510},
        },
        left_cap_pins=((440, 475), (440, 435)),
        right_cap_pins=((560, 495), (560, 455)),
        left_sig=("BI", "MCU_HSE_IN"),
        right_sig=("BI", "MCU_HSE_OUT"),
    )
    assert sorted(f[4] for f in plan["flags"]) == [0, 0, 0, 180]

    rect = compute_bento_frame_rect([(100, 200, 300, 400)])
    frame = {"id": "F1", "title": "Power", "rect": rect}
    assert check_boxes_against_frames([{"kind": "part:U1", "box": [100, 200, 300, 400]}], [], [frame]) == []
    assert len(check_boxes_against_frames([{"kind": "lbl:OPC", "box": [10, 200, 300, 400]}], [], [frame])) == 1
    assert compute_pin_gap_bridges({"1": (100, 220)}, {"1": (100, 215)}) == [[100, 215, 100, 220]]


def test_24_industrial_blocks_and_eprj3_fragment_export():
    blocks = list_blocks()
    assert len(blocks) == 24
    for bmeta in blocks:
        blk = get_block(bmeta["id"])
        assert len(blk["pcb_layout_redlines"]) >= 1
        for part in blk["bom"]:
            assert LCSC_RE.match(part["lcsc"])

    ch0 = instantiate_block("ind.io.do_24v_highside_pmos", instance_idx=0)
    ch1 = instantiate_block("ind.io.do_24v_highside_pmos", instance_idx=1)
    assert ch0["resolved_ports"]["VALVE_OUT"] == "24V_OUT0"
    assert ch1["resolved_ports"]["VALVE_OUT"] == "24V_OUT1"
    i0 = {n for p in ch0["parts"] for n in p["pins"].values() if n.startswith("_")}
    i1 = {n for p in ch1["parts"] for n in p["pins"].values() if n.startswith("_")}
    assert i0.isdisjoint(i1)

    frag = block_to_eprj3_fragment("ind.io.do_24v_highside_pmos", instance_idx=0)
    assert frag["schema"] == "agent-eda-flow/eprj3-block-fragment/v1"
    assert len(frag["parts"]) == len(ch0["parts"])
    assert "GND" in frag["powers"]


def test_audit_gates_and_fault_injections():
    enet = json.loads((EXAMPLE_DIR / "sample_clean.enet").read_text(encoding="utf-8"))
    ok_res = audit_enet_data(enet)
    assert ok_res["passed"] is True, ok_res

    bad_sp = copy.deepcopy(enet)
    bad_sp["components"]["u_mcu"]["pinInfoMap"]["1"]["net"] = "MCU_TYPO_ORPHAN"
    assert any(e["gate"] == "G1_SINGLE_PIN_NET" for e in audit_enet_data(bad_sp)["errors"])

    bad_can = copy.deepcopy(enet)
    bad_can["components"]["u_can"]["pinInfoMap"]["7"]["net"] = "GND"
    assert any(e["gate"] == "G2_BUS_GND_SHORT" for e in audit_enet_data(bad_can)["errors"])

    bad_op = copy.deepcopy(enet)
    bad_op["components"]["u_opamp"]["pinInfoMap"]["6"]["net"] = ""
    assert any(e["gate"] == "G4_UNTERMINATED_OPAMP" for e in audit_enet_data(bad_op)["errors"])


def test_reverse_physics_solver_and_esd_matrix():
    assert parse_eng_value("68kΩ", "R") == pytest.approx(68_000.0)
    assert parse_eng_value("4k7", "R") == pytest.approx(4_700.0)
    assert parse_eng_value("100nF/50V", "C") == pytest.approx(1e-7)
    assert parse_eng_value("22pF", "C") == pytest.approx(22e-12)

    synth_enet = {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "TPS54360DDAR", "Add into BOM": "yes"},
                "pinInfoMap": {"5": {"name": "FB", "net": "FB_5V"}},
            },
            "r1": {
                "props": {"Designator": "R1", "Value": "53.6kΩ", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "VCC5V"}, "2": {"name": "2", "net": "FB_5V"}},
            },
            "r2": {
                "props": {"Designator": "R2", "Value": "10.2kΩ", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "FB_5V"}, "2": {"name": "2", "net": "GND"}},
            },
            "u2": {
                "props": {"Designator": "U2", "Manufacturer Part": "STM32F407VET6", "Add into BOM": "yes"},
                "pinInfoMap": {"10": {"name": "PA0_ADC", "net": "ADC_24V_SENSE"}},
            },
            "r3": {
                "props": {"Designator": "R3", "Value": "68kΩ", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "VDD24V"}, "2": {"name": "2", "net": "ADC_24V_SENSE"}},
            },
            "r4": {
                "props": {"Designator": "R4", "Value": "15kΩ", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "ADC_24V_SENSE"}, "2": {"name": "2", "net": "GND"}},
            },
            "x1": {
                "props": {"Designator": "X1", "Value": "8MHz", "Add into BOM": "yes"},
                "pinInfoMap": {
                    "1": {"name": "OSC_IN", "net": "HSE_IN"},
                    "2": {"name": "GND", "net": "GND"},
                    "3": {"name": "OSC_OUT", "net": "HSE_OUT"},
                },
            },
            "c1": {
                "props": {"Designator": "C1", "Value": "20pF", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "HSE_IN"}, "2": {"name": "2", "net": "GND"}},
            },
            "c2": {
                "props": {"Designator": "C2", "Value": "20pF", "Add into BOM": "yes"},
                "pinInfoMap": {"1": {"name": "1", "net": "HSE_OUT"}, "2": {"name": "2", "net": "GND"}},
            },
            "cn1": {
                "props": {"Designator": "CN1", "Manufacturer Part": "CONN_UART", "Add into BOM": "yes"},
                "pinInfoMap": {
                    "1": {"name": "GND", "net": "GND"},
                    "2": {"name": "RX", "net": "EXT_UART_RX"},
                },
            },
        }
    }
    res = solve_schematic_physics(synth_enet)
    assert res["passed"] is False  # Caught 4.34V overvoltage on 3.3V STM32 ADC pin!
    assert res["regulators"][0]["computed_vout_v"] == pytest.approx(5.004, abs=0.01)
    assert res["crystals"][0]["computed_cl_pf"] == pytest.approx(13.0, abs=0.1)
    cats = {f["category"] for f in res["findings"]}
    assert "ADC_PIN_OVERVOLTAGE" in cats
    assert "CONNECTOR_ESD_GAP" in cats


def test_jlcpcb_bom_feeder_optimizer_preserves_e96_precision():
    synth_enet = {
        "components": {
            "r_ext_5k1": {
                "props": {
                    "Designator": "R10",
                    "Value": "5.1kΩ",
                    "FootprintName": "R1206",
                    "Supplier Part": "C26033",
                    "Add into BOM": "yes",
                },
                "pinInfoMap": {},
            },
            "r_e96_10k2": {
                "props": {
                    "Designator": "R5",
                    "Value": "10.2kΩ",
                    "FootprintName": "R0603",
                    "Supplier Part": "C22772",
                    "Add into BOM": "yes",
                },
                "pinInfoMap": {},
            },
            "c_basic": {
                "props": {
                    "Designator": "C1",
                    "Value": "100nF",
                    "FootprintName": "C0603",
                    "Supplier Part": "C14663",
                    "Add into BOM": "yes",
                },
                "pinInfoMap": {},
            },
        }
    }
    res = optimize_bom_from_enet(synth_enet)
    assert res["summary"]["basic_part_lines"] == 1
    assert res["summary"]["extended_part_lines"] == 2
    assert res["summary"]["optimizable_passive_lines"] == 1
    assert res["basic_replacements"][0]["suggested_basic_lcsc"] == "C17936"
    assert res["summary"]["potential_feeder_savings_cny"] == 20.0


def test_pcb_deep_auditor_10_gates_ibom_and_red_circle_svg():
    pcb = ParsedPcb(
        title="FaultyIndustrialBoard",
        uuid="deadbeef12345678",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}},
        nets={"GND", "VDD3V3", "VPP24V", "AC_220V_L", "MCU_VCAP1", "ANT_MAIN", "USB_DP", "USB_DM", "ETH_RX_CLK"},
        components={
            "U1": PcbComponent(
                comp_id="u1",
                designator="U1",
                layer_id=1,
                x=1000.0,
                y=1000.0,
                angle=0.0,
                pads=[
                    PcbPad("1", "e1", "MCU_VCAP1", 1, 1000.0, 1000.0, 20.0, 20.0),
                    PcbPad("EP", "e9", "GND", 1, 1050.0, 1050.0, 100.0, 100.0),
                ],
                bbox=(900.0, 900.0, 1150.0, 1150.0),
            ),
            "C1": PcbComponent(
                comp_id="c1",
                designator="C1",
                layer_id=1,
                x=1800.0,
                y=1000.0,
                angle=0.0,
                value="2.2uF",
                lcsc="C14663",
                pads=[
                    PcbPad("1", "e1", "MCU_VCAP1", 1, 1780.0, 1000.0, 30.0, 30.0),
                    PcbPad("2", "e2", "GND", 1, 1820.0, 1000.0, 30.0, 30.0),
                ],
                bbox=(1760.0, 980.0, 1840.0, 1020.0),
            ),
            "X1": PcbComponent(
                comp_id="x1",
                designator="X1",
                layer_id=1,
                x=600.0,
                y=600.0,
                angle=0.0,
                pads=[PcbPad("1", "e1", "GND", 1, 600.0, 600.0, 30.0, 30.0)],
                bbox=(560.0, 560.0, 640.0, 640.0),
            ),
            "CN1": PcbComponent(
                comp_id="cn1",
                designator="CN1",
                layer_id=1,
                x=200.0,
                y=200.0,
                angle=0.0,
                pads=[
                    PcbPad("1", "e1", "AC_220V_L", 12, 200.0, 200.0, 60.0, 60.0, hole_d=35.0),
                    PcbPad("2", "e2", "GND", 12, 280.0, 200.0, 60.0, 60.0, hole_d=35.0),
                ],
                bbox=(150.0, 150.0, 330.0, 250.0),
            ),
        },
        tracks=[
            PcbTrack("t_in", "VDD3V3", 15, 500.0, 500.0, 700.0, 500.0, 10.0),
            PcbTrack("t_rf", "ANT_MAIN", 1, 2000.0, 1500.0, 2300.0, 1500.0, 24.0),
            PcbTrack("t_dp", "USB_DP", 1, 1200.0, 1200.0, 1500.0, 1200.0, 8.0),
            PcbTrack("t_dm", "USB_DM", 1, 1200.0, 1220.0, 1350.0, 1220.0, 8.0),
            PcbTrack("t_hs1", "ETH_RX_CLK", 1, 2500.0, 300.0, 2600.0, 300.0, 6.0),
            PcbTrack("t_hs4", "ETH_RX_CLK", 2, 2600.0, 300.0, 2700.0, 300.0, 6.0),
            PcbTrack("t_24v_thin", "VPP24V", 1, 400.0, 1700.0, 900.0, 1700.0, 8.0),
            *[PcbTrack(f"t_pad{k}", "GND", 1, float(10 * k), 10.0, float(10 * k + 5), 10.0, 10.0) for k in range(6)],
        ],
        vias=[
            PcbVia("v_micro", "GND", 1838.0, 1000.0, 8.0, 18.0),
            PcbVia("v_hs", "ETH_RX_CLK", 2600.0, 300.0, 12.0, 24.0),
        ],
        regions=[
            PcbRegion("r_l2_cut", 15, ["COPPER", "PLANE"], (550.0, 550.0, 650.0, 650.0), [(550.0, 550.0), (650.0, 650.0)]),
        ],
        pours=[PcbPour("p1", "GND", 1, "GND_L1", (0.0, 0.0, 3000.0, 2000.0))],
        poured_count=0,
        silk_texts=[
            PcbSilkText("s_bot", 4, 400.0, 400.0, "REV_BACKWARDS", 40.0, 0.0, mirror=False),
        ],
    )

    rep = audit_pcb_geometry(pcb)
    assert rep["passed"] is False
    gates = {f["gate"] for f in rep["findings"]}
    for expected in (
        "P1_HV_CREEPAGE",
        "P2_INNER_PLANE_SIGNAL",
        "P2_L2_GND_SHIELD_CUT",
        "P3_JLCPCB_PAID_MICROVIA",
        "P4_SMD_TOMBSTONE_DAM",
        "P5_CRITICAL_CAP_DISTANCE",
        "P6_RF_IMPEDANCE_WIDTH",
        "P6_DIFF_PAIR_SKEW",
        "P7_BOTTOM_SILK_UNMIRRORED",
        "P8_MISSING_EP_THERMAL_VIAS",
        "P9_MISSING_RETURN_VIA",
        "P10_UNPOURED_COPPER_ZONES",
        "P10_THIN_POWER_TRUNK",
    ):
        assert expected in gates, f"Missing gate {expected}"

    svg = render_pcb_audit_svg(pcb, rep)
    assert "P1_HV_CREEPAGE" in svg
    assert "ACTION REQUIRED" in svg

    ibom_html = render_ibom_html(pcb)
    assert "Interactive BOM" in ibom_html
    assert "localStorage" in ibom_html
    assert "https://" not in ibom_html and "http://" not in ibom_html  # 100% offline zero-CDN!


def test_eprj3_build_custom_lib_diff_ibom_and_one_shot_review():
    fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "ai-resistor-link.json"
    design_v1 = json.loads(fixture.read_text(encoding="utf-8"))
    design_v2 = copy.deepcopy(design_v1)
    # Move R2 in v2 so `agent-eda diff` detects moved component + rerouted track
    for part in design_v2.get("parts", []):
        if part.get("id") == "R2" and "pcb" in part:
            part["pcb"]["x"] = float(part["pcb"]["x"]) + 120.0

    with tempfile.TemporaryDirectory() as tmp:
        p1 = Path(tmp) / "rev1"
        p2 = Path(tmp) / "rev2"
        d2_json = Path(tmp) / "design_v2.json"
        d2_json.write_text(json.dumps(design_v2), encoding="utf-8")

        assert cli_main(["eprj3", "build", "--", "--design", str(fixture), "--dir", str(p1)]) == 0
        assert cli_main(["eprj3", "build", "--", "--design", str(d2_json), "--dir", str(p2)]) == 0

        # 1. Test `lib-build` validation & custom IC staging into p2/.tmp/library
        bad_spec = {"name": "BAD_IC", "pins": [{"num": "1", "name": "VCC"}], "pads": []}
        assert len(validate_custom_part_spec(bad_spec)) >= 2

        good_spec = {
            "name": "THVD1410_SOIC8_CUSTOM",
            "designator_prefix": "U",
            "datasheet_source": "TI_THVD1410_SLASEF3B.pdf#p4",
            "pin1_verified": True,
            "body_size_mil": [155.0, 195.0],
            "pins": [
                {"num": "1", "name": "RO", "side": "left"},
                {"num": "2", "name": "RE_N", "side": "left"},
                {"num": "3", "name": "DE", "side": "left"},
                {"num": "4", "name": "DI", "side": "left"},
                {"num": "5", "name": "GND", "side": "right"},
                {"num": "6", "name": "A", "side": "right"},
                {"num": "7", "name": "B", "side": "right"},
                {"num": "8", "name": "VCC", "side": "right"},
            ],
            "pads": [
                {"num": "1", "x": -106.0, "y": 75.0, "w": 60.0, "h": 24.0},
                {"num": "2", "x": -106.0, "y": 25.0, "w": 60.0, "h": 24.0},
                {"num": "3", "x": -106.0, "y": -25.0, "w": 60.0, "h": 24.0},
                {"num": "4", "x": -106.0, "y": -75.0, "w": 60.0, "h": 24.0},
                {"num": "5", "x": 106.0, "y": -75.0, "w": 60.0, "h": 24.0},
                {"num": "6", "x": 106.0, "y": -25.0, "w": 60.0, "h": 24.0},
                {"num": "7", "x": 106.0, "y": 25.0, "w": 60.0, "h": 24.0},
                {"num": "8", "x": 106.0, "y": 75.0, "w": 60.0, "h": 24.0},
            ],
        }
        spec_json = Path(tmp) / "thvd1410_spec.json"
        spec_json.write_text(json.dumps(good_spec), encoding="utf-8")
        assert cli_main(["lib-build", "--spec", str(spec_json), "--dir", str(p2)]) == 0
        assert (p2 / ".tmp" / "library" / "symbol" / "THVD1410_SOIC8_CUSTOM.json").is_file()
        assert (p2 / ".tmp" / "library" / "footprint" / "THVD1410_SOIC8_CUSTOM.json").is_file()

        # 2. Test `diff` + Red/Green visual PCB diff SVG
        diff_svg = Path(tmp) / "pr_diff.svg"
        assert cli_main(["diff", "--old", str(p1), "--new", str(p2), "--svg", str(diff_svg)]) == 0
        assert diff_svg.is_file()
        svg_txt = diff_svg.read_text(encoding="utf-8")
        assert "#10B981" in svg_txt and "#EF4444" in svg_txt

        # 3. Test `ibom` + `review` one-shot snapshot
        ibom_out = Path(tmp) / "ibom.html"
        assert cli_main(["ibom", "--path", str(p2), "--out", str(ibom_out)]) == 0
        assert ibom_out.is_file()

        rev_dir = Path(tmp) / "review_out"
        # fixture parts lack LCSC C-codes so `review` returns 1 (netlist BOM gate), while writing both artifacts
        cli_main(["review", "--path", str(p2), "--out-dir", str(rev_dir)])
        assert (rev_dir / "pcb_audit.svg").is_file()
        assert (rev_dir / "ibom.html").is_file()

        enet = extract_enet_from_project(p1)
        assert len(enet["components"]) == 2


def test_pcb_auto_place_route_pour_silk_and_100_score_drc():
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    with tempfile.TemporaryDirectory() as tmp:
        bdir = Path(tmp) / "blink_auto"
        assert cli_main(["eprj3", "build", "--", "--design", str(blink_fixture), "--dir", str(bdir)]) == 0
        assert cli_main(["pcb-place", "--legacy-auto", "--path", str(bdir), "--auto-resize-board"]) == 0
        assert cli_main(["pcb-route", "--legacy-auto", "--path", str(bdir), "--grid", "10"]) == 0
        assert cli_main(["pcb-silk", "--path", str(bdir)]) == 0

        # Verify ALL 4 official easyeda-eprj3 gates pass with 100/100 DRC score!
        gates_res = run_full_eprj3_gates(bdir)
        assert gates_res["passed"] is True, gates_res
        assert gates_res["drc"]["errors"] == 0
        assert gates_res["drc"]["warnings"] == 0
        assert gates_res["drc"]["score"] == 100

        # Also test Specctra .dsn export & .ses import with 4-layer inner-plane protection
        dsn_file = Path(tmp) / "blink.dsn"
        assert cli_main(["dsn-export", "--path", str(bdir), "--out", str(dsn_file)]) == 0
        dsn_txt = dsn_file.read_text(encoding="utf-8")
        assert "(host_cad agent-eda-flow)" in dsn_txt

        ses_file = Path(tmp) / "synth.ses"
        ses_file.write_text(
            '(session "blink"\n'
            "  (routes\n"
            "    (resolution mil 1000)\n"
            "    (network_out\n"
            '      (net "CTRL"\n'
            "        (wire (path TopLayer 8000 100000 100000 300000 100000))\n"
            "        (wire (path Inner1 8000 300000 100000 300000 250000))\n"
            "        (via via_sig_24_12 300000 100000)\n"
            "      )\n"
            "    )\n"
            "  )\n"
            ")\n",
            encoding="utf-8",
        )
        parsed_ses = parse_ses_routes(ses_file, forbid_inner_layers=True)
        assert parsed_ses["tracks_count"] == 1
        assert parsed_ses["vias_count"] == 1
        assert parsed_ses["rejected_inner_segments"] == 1
        assert cli_main(["ses-import", "--path", str(bdir), "--ses", str(ses_file)]) == 0


def test_cli_and_mcp_stdio_roundtrip():
    enet_path = str(EXAMPLE_DIR / "sample_clean.enet")
    spec_path = str(EXAMPLE_DIR / "design-spec.md")
    assert cli_main(["audit", "--enet", enet_path, "--spec", spec_path, "--json"]) == 0
    assert cli_main(["physics", "--enet", enet_path, "--json"]) == 0
    assert cli_main(["bom-optimize", "--enet", enet_path, "--json"]) == 0

    with tempfile.TemporaryDirectory() as tmp:
        assert cli_main(["handoff", "--enet", enet_path, "--out-dir", tmp, "--project", "ci_pilot"]) == 0
        hw = json.loads((Path(tmp) / "hardware_spec.json").read_text(encoding="utf-8"))
        assert hw["mcu"] == "STM32F407ZET6"
        assert (Path(tmp) / "board_pins.h").is_file()

    bundle = generate_handoff_bundle(json.loads(Path(enet_path).read_text(encoding="utf-8")))
    assert "BOARD_UART1_TX_PORT_NAME" in bundle["board_pins_h"]

    reqs = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "eda_bom_optimize", "arguments": {"project_path": enet_path}},
                }
            ),
        ]
    )
    out_buf = io.StringIO()
    with patch("sys.stdin", io.StringIO(reqs + "\n")), patch("sys.stdout", out_buf):
        assert run_mcp_stdio() == 0
    lines = [json.loads(ln) for ln in out_buf.getvalue().strip().splitlines()]
    assert len(lines) == 3
    assert len(lines[1]["result"]["tools"]) == 53
    assert len(dispatch_tool("eda_blocks_list", {"category": "power"})) == 6
    imp_mcp = dispatch_tool("eda_calc_impedance", {"stackup_code": "JLC04161H-3313", "mode": "cpwg", "target_ohm": 50.0, "gap_mil": 12.0})
    assert 5.5 <= imp_mcp["solved_width_mil"] <= 7.0
    sp_mcp = dispatch_tool("eda_export_spice", {"project_path": enet_path})
    assert sp_mcp["ok"] is True and ".end" in sp_mcp["deck_text"]


def test_v050_si_pi_placer_steiner_trombone_spice_and_auto_layout():
    # 1. JLCPCB Stackup SI Field Solver (7628 vs 3313 physical monotonicity)
    prof_7628 = build_stackup_design_profile("JLC04161H-7628")
    prof_3313 = build_stackup_design_profile("JLC04161H-3313")
    w_cpwg_7628 = prof_7628["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"]
    w_ms_7628 = prof_7628["rf_50ohm_microstrip"]["solved_width_mil"]
    w_cpwg_3313 = prof_3313["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"]
    assert 12.2 <= w_cpwg_7628 < w_ms_7628 <= 15.5
    assert 5.5 <= w_cpwg_3313 < prof_3313["rf_50ohm_microstrip"]["solved_width_mil"] <= 7.6

    # 2. IPC-2152 Trace Current & Routed Power-Integrity Neck Auditor
    tc = calc_ipc2152_trace_current(24.0, 1500.0, cu_oz=1.0, delta_t_c=20.0, load_current_a=2.0)
    assert tc["max_current_a"] > 2.0 and tc["ir_drop_mv"] > 50.0
    thin_pcb = ParsedPcb(
        title="ThinRailTest",
        uuid="pi01",
        board_bbox=(0.0, 0.0, 2000.0, 1200.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={1: {}, 2: {}},
        nets={"VPP24V", "GND"},
        components={},
        tracks=[PcbTrack("t1", "VPP24V", 1, 100.0, 500.0, 1600.0, 500.0, 8.0)],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    pi_rep = audit_pcb_power_integrity(thin_pcb)
    assert pi_rep["rails_analyzed"] == 1
    assert len(pi_rep["pi_warnings"]) == 1

    # 3. Placer Inline TVS Chain (`CN1 -> D1(TVS) -> U1`) & Pin-Rotation Awareness
    tvs_pcb = ParsedPcb(
        title="InlineTvsTest",
        uuid="pl01",
        board_bbox=(0.0, 0.0, 1800.0, 1200.0),
        board_outline=[(0.0, 0.0), (1800.0, 0.0), (1800.0, 1200.0), (0.0, 1200.0)],
        cutouts=[],
        layers={1: {}, 2: {}},
        nets={"RS485_A", "GND"},
        components={
            "CN1": PcbComponent(
                comp_id="cn1",
                designator="CN1",
                layer_id=1,
                x=150.0,
                y=600.0,
                angle=0.0,
                pads=[PcbPad("1", "e1", "RS485_A", 1, 150.0, 600.0, 40.0, 40.0)],
                bbox=(110.0, 560.0, 190.0, 640.0),
            ),
            "U1": PcbComponent(
                comp_id="u1",
                designator="U1",
                layer_id=1,
                x=1200.0,
                y=600.0,
                angle=0.0,
                pads=[PcbPad("1", "e1", "RS485_A", 1, 1140.0, 600.0, 24.0, 24.0)],
                bbox=(1120.0, 540.0, 1280.0, 660.0),
            ),
            "D1": PcbComponent(
                comp_id="d1",
                designator="D1",
                layer_id=1,
                x=900.0,
                y=150.0,
                angle=0.0,
                mpn="SMBJ24CA",
                pads=[
                    PcbPad("1", "e1", "RS485_A", 1, 870.0, 150.0, 30.0, 30.0),
                    PcbPad("2", "e2", "GND", 1, 930.0, 150.0, 30.0, 30.0),
                ],
                bbox=(850.0, 120.0, 950.0, 180.0),
            ),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    pl_out = auto_place_pcb(tvs_pcb, seed=42)
    assert pl_out["stats"]["inline_protectors_aligned"] == 1
    cn_pos = (pl_out["placements"]["CN1"].x, pl_out["placements"]["CN1"].y)
    u_pos = (pl_out["placements"]["U1"].x, pl_out["placements"]["U1"].y)
    d_pos = (pl_out["placements"]["D1"].x, pl_out["placements"]["D1"].y)
    # Verify D1 sits closer to CN1 than U1 is to CN1
    assert math.hypot(d_pos[0] - cn_pos[0], d_pos[1] - cn_pos[1]) < math.hypot(u_pos[0] - cn_pos[0], u_pos[1] - cn_pos[1])

    # 4. Router 45-deg Corner Chamfering + 135-deg Diff Trombone Skew Tuning + Steiner Multi-Pin Net
    chamfered = _chamfer_90deg_polyline([(0.0, 0.0), (100.0, 0.0), (100.0, 100.0)], chamfer_mil=15.0)
    assert len(chamfered) == 4
    assert chamfered[1] == (85.0, 0.0) and chamfered[2] == (100.0, 15.0)

    raw_diff_tracks = [
        TrackSpec(net="USB_DP", layer_id=1, x1=100.0, y1=300.0, x2=600.0, y2=300.0, width=10.0),
        TrackSpec(net="USB_DM", layer_id=1, x1=100.0, y1=380.0, x2=555.0, y2=380.0, width=10.0),
    ]
    tuned_tracks, tuned_meta = tune_diff_pair_lengths(raw_diff_tracks, [], (0.0, 0.0, 1200.0, 800.0))
    assert len(tuned_meta) == 1
    assert tuned_meta[0]["old_skew_mil"] == 45.0
    assert tuned_meta[0]["new_skew_mil"] <= 1.0
    assert len(tuned_tracks) > len(raw_diff_tracks)

    steiner_pcb = ParsedPcb(
        title="Steiner3Pin",
        uuid="st01",
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        cutouts=[],
        layers={1: {}, 2: {}},
        nets={"SPI_SCK"},
        components={
            "U1": PcbComponent("u1", "U1", 1, 150.0, 400.0, 0.0, pads=[PcbPad("1", "e1", "SPI_SCK", 1, 150.0, 400.0, 24.0, 24.0)], bbox=(130.0, 380.0, 170.0, 420.0)),
            "U2": PcbComponent("u2", "U2", 1, 750.0, 400.0, 0.0, pads=[PcbPad("1", "e1", "SPI_SCK", 1, 750.0, 400.0, 24.0, 24.0)], bbox=(730.0, 380.0, 770.0, 420.0)),
            "U3": PcbComponent("u3", "U3", 1, 450.0, 520.0, 0.0, pads=[PcbPad("1", "e1", "SPI_SCK", 1, 450.0, 520.0, 24.0, 24.0)], bbox=(430.0, 500.0, 470.0, 540.0)),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    rt_st = route_pcb_builtin(steiner_pcb, grid_mil=15.0)
    assert rt_st["ok"] is True and rt_st["connections_routed"] == 2

    # 5. SPICE `.cir` Simulation Deck Generator (`focus_net`, `0-ohm -> 1m`, Ferrite Bead & Schottky)
    spice_enet = {
        "components": {
            "r0": {"props": {"Designator": "R0", "Value": "0Ω"}, "pinInfoMap": {"1": {"net": "24V_IN"}, "2": {"net": "N_MID"}}},
            "fb1": {"props": {"Designator": "FB1", "Value": "600Ω@100MHz"}, "pinInfoMap": {"1": {"net": "N_MID"}, "2": {"net": "ADC_IN"}}},
            "c1": {"props": {"Designator": "C1", "Value": "100nF"}, "pinInfoMap": {"1": {"net": "ADC_IN"}, "2": {"net": "GND"}}},
            "d1": {"props": {"Designator": "D1", "Manufacturer Part": "SS34"}, "pinInfoMap": {"1": {"name": "A", "net": "GND"}, "2": {"name": "K", "net": "24V_IN"}}},
            "r_far": {"props": {"Designator": "R99", "Value": "10kΩ"}, "pinInfoMap": {"1": {"net": "OTHER_A"}, "2": {"net": "GND"}}},
        }
    }
    sp_focus = generate_spice_deck(spice_enet, focus_net="ADC_IN", stim_net="24V_IN")
    assert sp_focus["elements_exported"] == 3  # R99 excluded, D1 across 24V_IN<->GND excluded by rail boundary
    assert "R_R0 N_24V_IN N_MID 1m" in sp_focus["deck_text"]
    assert "L_FB_FB1" in sp_focus["deck_text"]
    assert "VSTIM N_24V_IN 0 DC 24 AC 1.0" in sp_focus["deck_text"]

    # 6. One-Click `auto-layout` CLI Closed-Loop (`100/100` Official eprj3 DRC!)
    blink_fixture = get_vendor_eprj3_root() / "test" / "fixtures" / "blink.json"
    with tempfile.TemporaryDirectory() as tmp:
        bdir = Path(tmp) / "blink_oneclick"
        svg_p = Path(tmp) / "oneclick.svg"
        ibom_p = Path(tmp) / "oneclick_ibom.html"
        assert cli_main(["eprj3", "build", "--", "--design", str(blink_fixture), "--dir", str(bdir)]) == 0
        assert cli_main(["auto-layout", "--legacy-auto", "--path", str(bdir), "--stackup", "JLC04161H-7628", "--svg", str(svg_p), "--ibom", str(ibom_p)]) == 0
        assert svg_p.is_file() and ibom_p.is_file()
        assert cli_main(["impedance", "--stackup", "JLC04161H-7628"]) == 0
        assert cli_main(["pi-audit", "--path", str(bdir), "--width", "20"]) == 0
        assert cli_main(["spice", "--project", str(bdir), "--json"]) == 0
