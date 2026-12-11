from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from time import monotonic

import pytest

from agent_eda_flow.blocks import instantiate_block
from agent_eda_flow.board_plan import BoardPlan, Fabrication, Source, load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_placer import run_pcb_place_file
from agent_eda_flow.pcb_router import _rescue_unrouted_fine_grid, route_pcb_builtin
from agent_eda_flow.quality_gate import (
    audit_design_quality,
    audit_project_quality,
    capture_footprint,
    compare_native_schematic_netlist,
)
from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.sch_engine import audit_schematic_canvas, parse_schematics_from_docs
from agent_eda_flow.specctra_dsn import export_pcb_to_dsn, parse_ses_routes
from agent_eda_flow.tapeout_signoff import _extract_pure_schematic_enet, run_tapeout_signoff_file


def _part(ref, mpn, nets):
    return {"id": ref, "mpn": mpn, "pins": nets}


def test_independent_electrical_rules_reject_minimax_failure_modes():
    broken = {
        "parts": [
            _part("U5", "TPS7A4700RGW", {"16": "VCC5V", **dict.fromkeys(map(str, (4, 5, 6, 8, 9, 10, 11, 12)), "GND")}),
            _part("U11", "ESP32-S3", dict.fromkeys(map(str, range(30, 36)), "NC")),
            _part("U14", "PN5321A3HN/C106", {"14": "NFC_OSCIN", "15": "NFC_OSCOUT"}),
            _part("X4", "NX3225SA-16MHz-STD", {"1": "NFC_OSCIN", "3": "NFC_OSCOUT"}),
        ],
    }
    report = audit_design_quality(broken)
    assert {item["code"] for item in report["findings"]} >= {
        "BOOT_FLASH_MISSING", "CLOCK_FREQUENCY", "LDO_SETPOINT",
    }

    broken["parts"][0]["pins"] = {"16": "VCC5V", "8": "GND", "11": "GND", "12": "GND"}
    flash_nets = {str(pin): f"QSPI_{pin}" for pin in range(30, 36)}
    broken["parts"][1]["pins"] = flash_nets
    broken["parts"][3]["mpn"] = "NX3225SA-27.12MHz"
    broken["parts"].append(_part("U16", "W25Q64JVSSIQ", {b: flash_nets[a] for a, b in {"30": "7", "31": "3", "32": "1", "33": "6", "34": "2", "35": "5"}.items()}))
    broken["quality"] = {"devices": {"U5": {"parameters": {"output_v": 3.3}}}}
    codes = {item["code"] for item in audit_design_quality(broken)["findings"]}
    assert not codes & {"BOOT_FLASH_MISSING", "BOOT_FLASH_PINMAP", "CLOCK_FREQUENCY", "LDO_SETPOINT"}
    flash = broken["parts"][-1]["pins"]
    flash["2"], flash["5"] = flash["5"], flash["2"]
    assert "BOOT_FLASH_PINMAP" in {item["code"] for item in audit_design_quality(broken)["findings"]}


def _fixture(tmp_path):
    document = tmp_path / "fixture-source.pdf"
    document.write_bytes(b"%PDF-1.4\nTest fixture for snapshot integrity, not a real datasheet.\n")
    digest = hashlib.sha256(document.read_bytes()).hexdigest()
    footprint = {
        "name": "RES_0603_FIXTURE",
        "pads": [[1, -32, 0, 24, 28], [2, 32, 0, 24, 28]],
        "outline": [-45, -18, 45, 18],
        "silks": [{"path": [-20, 25, "L", 20, 25], "width": 5}],
    }
    spec = {
        "board_name": "QualityFixture",
        "board": {"width_mil": 1600, "height_mil": 1200, "layers": 2},
        "sheets": ["01_Main"],
        "parts": [
            {**_part("R1", "0603WAF1002T5E", {"1": "VCC3V3", "2": "SIG_A"}), "value": "10k", "lcsc": "C25804", "footprint": footprint},
            {**_part("R2", "0603WAF1002T5E", {"1": "SIG_A", "2": "GND"}), "value": "10k", "lcsc": "C25804", "footprint": footprint},
            {**_part("C1", "CC0603KRX7R9BB104", {"1": "VCC3V3", "2": "GND"}), "value": "100nF", "lcsc": "C14663",
             "footprint": {**footprint, "name": "CAP_0603_FIXTURE"}},
        ],
    }
    quality = {
        "profile": "datasheet-v1",
        "sources": {"test": {"document": "Synthetic test", "revision": "1", "url": "https://example.org/fixture.pdf", "file": str(document), "sha256": digest}},
        "devices": {"R1": {"source": "test", "locator": "Table 1", "mpn": "0603WAF1002T5E", "pins": {"2": "SIG_A"}}},
        "direct_links": [["R1.2", "R2.1"]],
    }
    return spec, quality


def test_tps54360_reference_module_rebuild_and_fault_injection(tmp_path):
    spec, quality = _fixture(tmp_path)
    block = instantiate_block("ind.power.buck_24v_5v_tps54360")
    legacy_block = instantiate_block("ind.power.buck_24v_5v_tps54360", include_reference_parts=False)
    assert len(block["parts"]) == len(legacy_block["parts"]) + 2
    counts = {"C": 0, "R": 0, "D": 0, "L": 0, "U": 0}
    spec["parts"] = []
    quality["devices"] = {}
    quality["direct_links"] = [["U1.2", "C1.1"]]  # BOOT is required independently of authored witnesses.
    for entry in block["parts"]:
        prefix = entry["ref_prefix"]
        counts[prefix] += 1
        ref = f"{prefix}{counts[prefix]}"
        part = {**entry, "id": ref}
        if isinstance(part["footprint"], str):
            synthetic_pads = [[int(pin), int(pin) * 14, 0, 8, 10] for pin in part["pins"]]
            part["footprint"] = {"name": f"FP_{ref}", "pads": synthetic_pads, "outline": [0, -12, 140, 12],
                                 "silks": [{"path": [0, 20, "L", 140, 20], "width": 5}]}
        spec["parts"].append(part)
        if prefix in {"U", "D", "L"}:
            quality["devices"][ref] = {"mpn": part["mpn"], "source": "test", "locator": "Fixture, figure 1", "pins": part["pins"]}
        if prefix in {"U", "D"}:
            quality["devices"][ref]["footprint_marker"] = {"pin": "1", "x_mil": 14, "y_mil": 20}
    spec["quality"] = quality
    spec["blocks"] = [{"title": "Reference Buck", "sheet": 1, "parts": [part["id"] for part in spec["parts"]]}]

    broken = deepcopy(spec)
    broken["parts"] = [part for part in broken["parts"] if part["id"] not in {"C6", "C7"}]
    broken["blocks"][0]["parts"] = [part["id"] for part in broken["parts"]]
    rejected_path = tmp_path / "missing-output"
    rejected = build_schematic_from_spec(broken, rejected_path, auto_hydrate=False)
    assert rejected["stage"] == "design-input" and not rejected_path.exists()
    assert "BUCK_OUTPUT_CAP" in {f["code"] for f in rejected["design_quality"]["findings"]}

    for name in ("clean-a", "clean-b"):
        candidate = tmp_path / name
        result = build_schematic_from_spec(spec, candidate, auto_hydrate=False)
        assert result["ok"], result.get("design_quality")
        assert result["topology_metrics"]["reference_buck_blocks"] == 1
        report = audit_project_quality(candidate, require=True)
        assert report["ok"] and report["physical_pins_checked"] == 39
        docs = load_project_docs(candidate)
        enet = _extract_pure_schematic_enet(docs)
        pins = {c["props"]["Designator"]: c["pinInfoMap"] for c in enet["components"].values()}
        assert pins["C3"]["1"]["wire_island"] == pins["U1"]["1"]["wire_island"]
        assert pins["C3"]["2"]["wire_island"] == pins["U1"]["8"]["wire_island"]
        canvas = parse_schematics_from_docs(docs)[0]
        coords = {p.designator: p.x for p in canvas.components if p.kind == "part"}
        assert coords["C1"] < coords["U1"] < coords["L1"] < coords["C6"] < coords["C7"]
        ports = {p.value: p.x for p in canvas.components if p.kind == "opc"}
        assert set(ports) == {"VDD24V", "VCC5V"}
        assert ports["VDD24V"] < coords["C1"] < coords["C7"] < ports["VCC5V"]

    a4_spec = {**spec, "frame": {"paper": "A4"}}
    oversized = tmp_path / "oversized"
    rejected = build_schematic_from_spec(a4_spec, oversized, auto_hydrate=False)
    assert rejected["stage"] == "schematic-paper" and "01_Main" in rejected["error"]
    assert not list(oversized.glob("*.eprj3"))

    sheet = next(candidate.glob("sch/*/*.esch2"))
    raw = sheet.read_text(encoding="utf-8").splitlines()
    records = []
    for line in raw:
        head, separator, data = line.partition("||")
        if separator and data != "|":
            records.append((json.loads(head), json.loads(data[:-1])))
    c1 = next(body["parentId"] for header, body in records if header["type"] == "ATTR"
              and body.get("key") == "Designator" and body.get("value") == "C1")
    boot = pins["U1"]["1"]["net"]
    boot_groups = {body["parentId"] for header, body in records if header["type"] == "ATTR"
                   and body.get("key") in {"NET", "AgentEDA Net"} and body.get("value") == boot}
    vertical = next(header["id"] for header, body in records if header["type"] == "LINE"
                    and body["lineGroup"] in boot_groups and body["startX"] == body["endX"])
    edited = []
    for line in raw:
        head, sep, data = line.partition("||")
        header = json.loads(head) if sep else {}
        if header.get("id") == vertical:
            continue
        if header.get("type") == "COMPONENT" and header.get("id") == c1:
            value = json.loads(data[:-1])
            value["partId"] = "wrong-library-part"
            line = head + sep + json.dumps(value) + "|"
        edited.append(line)
    sheet.write_text("\n".join(edited) + "\n", encoding="utf-8")
    findings = audit_project_quality(candidate, require=True)["findings"]
    assert {(f["code"], f["ref"]) for f in findings} >= {("SCH_SYMBOL_PART_ID", "C1"), ("BUCK_BOOT_DIRECT", "U1.1")}
    assert not any(f["code"] == "SCH_PIN_MISMATCH" and f["ref"] in {"U1.1", "C3.1"} for f in findings)


def test_design_quality_round_trip_and_native_footprint_capture(tmp_path):
    spec, quality = _fixture(tmp_path)
    donor = tmp_path / "donor"
    assert build_schematic_from_spec(spec, donor, auto_hydrate=False)["ok"]
    fp = capture_footprint(donor, "R1")
    assert any(kind == "POLY" and body["layerId"] == 3 for _, kind, body in fp["artwork"])
    spec["parts"][0]["footprint"] = fp
    spec["quality"] = quality
    release = tmp_path / "release"
    result = build_schematic_from_spec(spec, release, auto_hydrate=False)
    assert result["ok"], result["design_quality"]
    report = audit_project_quality(release, require=True)
    assert report["ok"] and report["physical_pins_checked"] == 6
    assert report["direct_links_checked"] == 1
    assert capture_footprint(release, "R1")["artwork"] == fp["artwork"]

    # A stale PCB may still have perfectly clean PAD_NETs after a schematic-only edit.
    sheet = next(release.glob("sch/*/*.esch2"))
    sheet.write_text(sheet.read_text(encoding="utf-8").replace("SIG_A", "SIG_TAMPERED"), encoding="utf-8")
    codes = {f["code"] for f in audit_project_quality(release, require=True)["findings"]}
    assert "SCH_PIN_MISMATCH" in codes
    assert run_pcb_place_file(release)["stage"] == "design-quality"
    assert run_tapeout_signoff_file(release)["exit_code"] == 1
    original = sheet.read_bytes()
    with pytest.raises(ValueError, match="empty output"):
        build_schematic_from_spec(spec, release, auto_hydrate=False)
    assert sheet.read_bytes() == original


def test_strict_schematic_spills_whole_blocks_to_numbered_a4_pages(tmp_path):
    spec, quality = _fixture(tmp_path)
    template = spec["parts"][0]
    spec["parts"] = []
    spec["blocks"] = []
    spec["frame"] = {"paper": "A4"}
    quality["devices"] = {}
    quality["direct_links"] = []
    spec["quality"] = quality
    block_refs = []
    for i in range(12):
        first, second = f"R{2 * i + 1}", f"R{2 * i + 2}"
        block_refs.append({first, second})
        signal = f"SIG_{i}"
        spec["parts"].extend([
            {**template, "id": first, "pins": {"1": "VCC3V3", "2": signal}},
            {**template, "id": second, "pins": {"1": signal, "2": "GND"}},
        ])
        spec["blocks"].append({"title": f"Channel {i + 1}", "sheet": 1, "parts": [first, second]})
        quality["direct_links"].append([f"{first}.2", f"{second}.1"])

    candidate = tmp_path / "paged"
    result = build_schematic_from_spec(spec, candidate, auto_hydrate=False)
    assert result["ok"], result
    docs = load_project_docs(candidate)
    pages = parse_schematics_from_docs(docs)
    assert len(pages) == result["sheet_count"] > 1
    assert {(page.width, page.height) for page in pages} == {(1170, 825)}
    page_refs = [{part.designator for part in page.components if part.kind == "part"} for page in pages]
    assert all(sum(refs <= present for present in page_refs) == 1 for refs in block_refs)
    frame_number = []
    for doc in (doc for doc in docs if doc.doc_type == "SCH_PAGE"):
        attrs = [b for _, kind, b in doc.records.values() if kind == "ATTR"]
        assert not any(attr.get("key") == "NET" for attr in attrs)
        frame = {attr["key"]: attr["value"] for attr in attrs if attr.get("key") in {"@Page Count", "@Page No"}}
        frame_number.append(int(frame["@Page No"]))
        assert int(frame["@Page Count"]) == len(pages)
    assert sorted(frame_number) == list(range(1, len(pages) + 1))


def test_schematic_only_build_checks_native_pin_groups_and_channel_coverage(tmp_path):
    spec, quality = _fixture(tmp_path)
    quality["channel_sets"] = {"input": {"count": 2, "channels": [["R1"]]}}
    spec.update(quality=quality, schematic_only=True)
    rejected = build_schematic_from_spec(spec, tmp_path / "missing_channel", auto_hydrate=False)
    assert "CHANNEL_COUNT" in {finding["code"] for finding in rejected["design_quality"]["findings"]}
    quality["channel_sets"]["input"]["channels"].append(["R2"])
    output = tmp_path / "schematic_only"
    result = build_schematic_from_spec(spec, output, auto_hydrate=False)
    assert result["ok"], result.get("design_quality")
    assert not result["design_quality"]["assembly_checked"]
    assert not list(output.rglob("*.epcb2"))
    native = {"parts": [{"ref": p["id"], "pins": {n: "$" + v for n, v in p["pins"].items()}} for p in spec["parts"]]}
    assert compare_native_schematic_netlist(spec, native)["passed"]
    native["parts"][0]["pins"]["2"] = "$OPEN_ISLAND"
    checked = compare_native_schematic_netlist(spec, native)
    assert not checked["passed"] and ("R1.2", "R2.1") in checked["missing_groups"]


def test_real_library_shape_and_six_mil_ses_round_trip(tmp_path):
    spec, _ = _fixture(tmp_path)
    project = tmp_path / "dsn_source"
    assert build_schematic_from_spec(spec, project, auto_hydrate=False)["ok"]
    source = {"url": "https://example.org/spec", "section": "Fixture", "basis": "Reproducible geometry"}
    plan_path = tmp_path / "board-plan.json"
    plan_path.write_text(json.dumps({
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC-2L-1.6MM",
        "fabrication": {"min_track_mil": 6, "copper_clearance_mil": 6.5, "edge_clearance_mil": 16,
                        "min_drill_mil": 12, "min_hole_gap_mil": 10, "min_annular_ring_mil": 6, "source": source},
        "nets": [{"name": "SIG_A", "min_width_mil": 6, "priority": True, "layers": [1], "source": source}],
        "channel_arrays": [
            {"name": "inputs", "origin": [301, 603], "pitch": [250, 0],
             "template": [{"dx": 0, "dy": 0, "angle": 90}], "channels": [["R1"], ["R2"]]},
        ],
    }), encoding="utf-8")
    plan = load_board_plan(plan_path)
    assert [(a.ref, a.x, a.y, a.angle) for a in plan.anchors] == [
        ("R1", 301.0, 603.0, 90.0), ("R2", 551.0, 603.0, 90.0),
    ]
    placement = run_pcb_place_file(project, board_plan=plan)
    assert placement["ok"] and placement["stats"]["declared_channel_arrays"] == {"inputs": 2}
    dsn = tmp_path / "board.dsn"
    export_pcb_to_dsn(parse_pcb_from_docs(load_project_docs(project)), dsn, board_plan=plan)
    text = dsn.read_text(encoding="utf-8")
    assert "planned_0" in text and "(use_layer TopLayer)" in text
    assert "(width 6)" in text and "(clearance 6.5)" in text
    ses = tmp_path / "board.ses"
    ses.write_text("(session run (routes (resolution mil 10) (network_out (net SIG_A (wire (path TopLayer 60 0 0 200 0))))))", encoding="utf-8")
    assert parse_ses_routes(ses)["tracks"][0].width == 6.0

def test_fabrication_plan_enables_escape_on_half_mm_pitch():
    nets = {f"N{i}" for i in range(6)}
    pins = []
    endpoints = {}
    for i in range(6):
        y, net = 535 + i * 19.7, f"N{i}"
        pins.extend([
            PcbPad(str(i + 1), f"L{i}", net, 1, 510, y, 30, 9, 0),
            PcbPad(str(i + 7), f"R{i}", "", 1, 710, y, 30, 9, 0),
        ])
        sy = 300 + i * 105
        endpoints[f"TP{i}"] = PcbComponent(
            f"eTP{i}", f"TP{i}", 1, 215, sy, 0,
            pads=[PcbPad("1", f"T{i}", net, 1, 215, sy, 24, 24, 0)],
            bbox=(203, sy - 12, 227, sy + 12),
        )
    ic = PcbComponent("eU1", "U1", 1, 610, 600, 0, pads=pins, bbox=(495, 530, 725, 645))
    pcb = ParsedPcb(
        title="fine-test", uuid="a", board_bbox=(0, 0, 1300, 1100),
        board_outline=[(0, 0), (1300, 0), (1300, 1100), (0, 1100)], cutouts=[],
        layers={1: {}, 2: {}, 15: {}, 16: {}}, nets=nets, components={"U1": ic, **endpoints},
        tracks=[], vias=[], regions=[], pours=[], poured_count=0, silk_texts=[],
    )
    plan = BoardPlan("JLC04161H-7628", Fabrication(
        6, 6, 16, 12, 10, 6, Source("https://example.org", "p1", "Test fixture"),
    ), (), (), ())
    result = route_pcb_builtin(pcb, board_plan=plan, max_passes=1)
    assert result["fine_pitch_escape_candidates"] == 6
    assert result["fine_pitch_escapes_used"] > 0
    assert result["connections_routed"] == result["connections_total"] == 6

    a, b = pins[0], endpoints["TP0"].pads[0]
    all_pads = pins + [pad for part in endpoints.values() for pad in part.pads]
    _, _, failed = _rescue_unrouted_fine_grid(
        pcb, [("N0", a, b, 9.0)], [], [], all_pads, 24.2, 12.1,
        fabrication=plan.fabrication, plan_widths={"N0": 9}, deadline=monotonic() - 1,
    )
    assert failed[0]["reason"] == "fine_grid_budget_exhausted"
    tracks, _, _ = _rescue_unrouted_fine_grid(
        pcb, [("N0", a, b, 9.0)], [], [], all_pads, 24.2, 12.1,
        fabrication=plan.fabrication, plan_widths={"N0": 9}, deadline=monotonic() + 5,
    )
    assert tracks and min(t.width for t in tracks) >= 9


def test_carbon_a3_preset_one_shot_multi_zone_and_channels(tmp_path):
    """Carbon A3 preset packs a full power sheet + 4 DI channels cleanly onto 2 A3 pages with SOLID frames & #AA00AA headers."""
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "CarbonA3_OneShot_Check",
        "preset": "carbon-a3",
        "schematic_only": True,
        "prune_single_pin_nets": True,
        "sheets": ["01_电源电路", "02_24V隔离数字输入"],
        "block_instances": [
            {"block_id": "ind.power.24v_surge_entry", "sheet": 1, "title": "24V输入防护"},
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1, "title": "TPS54360 5V降压"},
            {"block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv", "sheet": 1, "title": "3.3V稳压电路"},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 0, "sheet": 2, "title": "光耦DI 1"},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 1, "sheet": 2, "title": "光耦DI 2"},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 2, "sheet": 2, "title": "光耦DI 3"},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 3, "sheet": 2, "title": "光耦DI 4"},
        ],
    }
    out = tmp_path / "carbon_a3_one_shot"
    res = build_schematic_from_spec(spec, out, auto_hydrate=False)
    assert res["ok"], res
    assert res["sheet_count"] == 2
    assert res["topology_metrics"]["reference_buck_blocks"] == 1
    assert res["canvas_audit"]["passed"] is True
    assert res["canvas_audit"]["summary"]["error_count"] == 0
    assert res["canvas_audit"]["summary"]["sparse_sheets"] == []

    sheets = parse_schematics_from_docs(load_project_docs(out))
    assert len(sheets) == 2
    for idx_sh, sh in enumerate(sheets, 1):
        assert sh.size_name == "A3"
        bento_boxes = [
            r for r in sh.rects
            if r.x2 <= sh.width + 25 and r.stroke_style == "SHORT_DASH"
            and not (r.x1 <= 15 and r.x2 >= sh.width - 15)
        ]
        magenta_titles = [t for t in sh.texts if t.x < sh.width and t.color.upper() == "#AA00AA"]
        assert len(bento_boxes) >= (3 if idx_sh == 1 else 1)
        assert len(magenta_titles) == len(bento_boxes)
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["lint_errors"] == 0
    assert res["standardization"]["lcsc_coverage_pct"] == 100.0
    assert res["standardization"]["basic_parts"] > 0
    # Verify standardized LCSC BOM attributes are embedded in the native .esch2 schematic
    sch1_text = (out / "sch" / "Schematic1" / "01_电源电路.esch2").read_text(encoding="utf-8")
    assert '"key":"Supplier Part"' in sch1_text
    assert '"key":"Manufacturer Part"' in sch1_text
    assert '"key":"Add into BOM"' in sch1_text
    aud = audit_schematic_canvas(out, strict_opc=True)
    assert aud["passed"] is True
    assert all(sh["netports"] == 0 for sh in aud["sheets"])
    assert sum(sh["opcs"] for sh in aud["sheets"]) > 0


def test_carbon_atomic_decomposer_and_strict_opc_gate(tmp_path):
    """Carbon atomic decomposer peels Crystal/Flash/SWD/Decoupling/Reset off Hero MCU with zero Netports & 100/100 lint."""
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "CarbonAtomic_Decompose_Check",
        "preset": "carbon-a3",
        "schematic_only": True,
        "prune_single_pin_nets": True,
        "sheets": ["01_主控电路"],
        "block_instances": [
            {"block_id": "mcu.stm32h750vbt6_core_qspi", "sheet": 1, "title": "STM32H750主控"},
        ],
    }
    out = tmp_path / "carbon_atomic"
    res = build_schematic_from_spec(spec, out, auto_hydrate=False)
    assert res["ok"], res
    assert res["sheet_count"] == 1
    assert res["summary"]["lint_score"] == 100
    assert res["summary"]["lint_errors"] == 0
    assert res["standardization"]["lcsc_coverage_pct"] == 100.0
    assert res["canvas_audit"]["passed"] is True
    assert res["canvas_audit"]["summary"]["error_count"] == 0
    aud = audit_schematic_canvas(out, strict_opc=True)
    assert aud["passed"] is True
    assert all(sh["netports"] == 0 for sh in aud["sheets"])
    assert sum(sh["opcs"] for sh in aud["sheets"]) >= 6
    sheets = parse_schematics_from_docs(load_project_docs(out))
    assert len(sheets) == 1
    bento_boxes = [
        r for r in sheets[0].rects
        if r.x2 <= sheets[0].width + 25 and r.stroke_style == "SHORT_DASH"
        and not (r.x1 <= 15 and r.x2 >= sheets[0].width - 15)
    ]
    # Monolithic STM32H750 block auto-decomposes into MCU units + Crystal + Flash + SWD + Decoupling + Reset!
    assert len(bento_boxes) >= 6


def test_standardize_part_spec_auto_binds_jlcpcb_basic_and_hv_derating():
    """Bare AI passives auto-bind verified JLCPCB Basic LCSC C-codes and respect >=50V derating on 24V rails."""
    from agent_eda_flow.parts_catalog import standardize_part_spec

    r_pt, auto_r = standardize_part_spec({
        "id": "R1", "ref_prefix": "R", "value": "10k", "mpn": "10k", "lcsc": "", "footprint": "",
        "pins": {"1": "VDD3V3", "2": "MCU_NRST"},
    })
    assert auto_r is True
    assert r_pt["lcsc"] == "C25804"
    assert r_pt["mpn"] == "0603WAF1002T5E"
    assert r_pt["jlcpcb_part_class"] == "Basic Part"

    c_hv, auto_c = standardize_part_spec({
        "id": "C1", "ref_prefix": "C", "value": "10uF", "mpn": "10uF", "lcsc": "", "footprint": "",
        "pins": {"1": "VDD24V", "2": "GND"},
    })
    assert auto_c is True
    assert c_hv["lcsc"] == "C13585"
    assert c_hv["footprint"] == "C1206"


