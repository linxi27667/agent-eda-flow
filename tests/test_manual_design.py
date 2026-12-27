"""Offline design gestures. No client, placement or routing engines."""

import json
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from agent_eda_flow.cli import main
from agent_eda_flow.eprj3_bridge import run_eprj3_script
from agent_eda_flow.eprj3_parser import load_project_docs, parse_pcb_from_docs
from agent_eda_flow.manual_design import draw_pcb, draw_schematic
from agent_eda_flow.pcb_writer import read_native_net_attributes
from agent_eda_flow.sch_engine import parse_schematics_from_docs
from agent_eda_flow.signal_trace import trace_signal

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/manual-link"
DESIGN = EXAMPLE / "design.json"
NODE = pytest.mark.skipif(not shutil.which("node"), reason="Node required for V4 writer")


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path


def snapshot(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def test_trace_multi_drop_unknown_dnp_and_supply_boundary(tmp_path):
    parts = {
        "U6": {"A3": "TX"},
        "Z9": {"1": "TX", "2": "LINE"},
        "U8": {"3": "LINE"},
        "U7": {"2": "LINE"},
        "C8": {"1": "LINE", "2": "AGND"},
        "R7": {"1": "LINE", "2": "VCC"},
        "R8": {"1": "LINE", "2": "SPARE"},
    }
    nets = {}
    rows = []
    for ref, pins in parts.items():
        state = "DNP" if ref == "R8" else "FITTED"
        rows.append(
            {
                "designator": ref,
                "assembly_state": state,
                "pad_connections": {n: {"net": name} for n, name in pins.items()},
            }
        )
        for num, name in pins.items():
            nets.setdefault(name, []).append({"designator": ref, "pad_num": num})
    data = {
        "source_sha256": "input",
        "components": rows,
        "nets": [
            {
                "net_name": name,
                "pads": pads,
                "net_role": {"AGND": "ground", "VCC": "power"}.get(name, "signal"),
            }
            for name, pads in nets.items()
        ],
        "series_signal_chains": [
            {
                "series_component": "Z9",
                "side_a": {"pad_num": "1", "net_name": "TX"},
                "side_b": {"pad_num": "2", "net_name": "LINE"},
            }
        ],
    }
    save(tmp_path / "electrical_topology.json", data)
    report = trace_signal(tmp_path, pin="U6.A3")
    assert [n["net"] for n in report["nets"]] == ["TX", "LINE"]
    assert report["nets"][1]["terminal_count"] == 6
    assert report["nets"][0]["board"] == "UNMEASURED"
    assert {p["ref"]: p["kind"] for p in report["links"]} == {
        "Z9": "declared_series",
        "C8": "rail_branch",
        "R7": "rail_branch",
        "R8": "not_traversed",
    }
    assert len(trace_signal(tmp_path, net="VCC")["nets"]) == 1
    assert len(trace_signal(tmp_path, net="TX", hops=0)["nets"]) == 1
    with pytest.raises(ValueError, match="Unknown net"):
        trace_signal(tmp_path, net="tx")
    with pytest.raises(ValueError, match="No placed"):
        trace_signal(tmp_path, net="TX", views=tmp_path.parent / "unused")
    save(tmp_path / "bom_and_variants.json", {"source_sha256": "other", "components": []})
    with pytest.raises(ValueError, match="inconsistent"):
        trace_signal(tmp_path, net="TX")


@NODE
def test_manual_sheet_edit_and_reject_net_rename(tmp_path):
    a, b = tmp_path / "A", tmp_path / "B"
    probe = draw_schematic(DESIGN)
    assert {tuple(p["sheetAt"]) for p in probe["parts"][0]["pins"]} == {(280, 300), (320, 300)}
    result = draw_schematic(DESIGN, a)
    assert result["erc"] == {"errors": 0, "warnings": 0}
    assert result["canvas"]["delivery_ready"] and not result["eligible_for_release"]
    assert not list(a.rglob("*.epcb2"))
    before = snapshot(a)
    spec = json.loads(DESIGN.read_text(encoding="utf8"))
    spec["sch"]["place"]["R2"] = [550, 300, 0]
    spec["sch"]["wires"][0]["points"][-1] = [530, 300]
    spec["sch"]["wires"][1]["points"][-1] = [570, 300]
    source = save(tmp_path / "rev.json", spec)
    assert draw_schematic(source, b, base=a)["base_compared"]
    (sheet,) = parse_schematics_from_docs(load_project_docs(b))
    assert sheet.title == "01_电阻回路" and sheet.size_name == "A4"
    assert len(sheet.wires) == 6 and any(line[1:] == (320, 300, 530, 300) for line in sheet.wires)
    assert any(r.stroke_color == "#000000" and r.stroke_style == "SHORT_DASH" for r in sheet.rects)
    trace = trace_signal(b, pin="R2.1", views=tmp_path / "sch_views")
    assert trace["parts"]["R2"]["lcsc"] == "C25804"
    assert ET.parse(trace["views"]["files"][0]).getroot().tag.endswith("svg")
    assert trace["nets"][0]["terminals"][1]["symbols"][0]["tip"] == [530, 300]
    with pytest.raises(FileExistsError):
        draw_schematic(source, a)
    changed = tmp_path / "changed"
    source.write_text(
        source.read_text(encoding="utf-8").replace("LINK", "RENAMED"), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Pin/net"):
        draw_schematic(source, changed, base=a)
    spec["parts"][1]["value"] = "22k"
    with pytest.raises(ValueError, match="BOM"):
        draw_schematic(save(source, spec), changed, base=a)
    spec["sch"]["wires"][0]["points"][-1] = [520, 300]
    with pytest.raises(ValueError, match="R2.1"):
        draw_schematic(save(source, spec), changed)
    assert not changed.exists() and before == snapshot(a)


def test_client_is_explicit(tmp_path):
    design = save(tmp_path / "client.json", {"parts": [{"ic": "example"}]})
    with pytest.raises(ValueError, match="--live"):
        draw_schematic(design)


@pytest.fixture(scope="module")
def seed(tmp_path_factory):
    board = tmp_path_factory.mktemp("manual") / "seed"
    result = run_eprj3_script("build", ["--design", str(DESIGN), "--dir", str(board)])
    assert result["ok"], result
    return board


@NODE
def test_manual_pcb_verify_and_rework(tmp_path, seed, capsys):
    before = snapshot(seed)
    dest = tmp_path / "edited"
    assert (
        main(
            [
                "draw-pcb",
                "--path",
                str(seed),
                "--patch",
                str(EXAMPLE / "actions.json"),
                "--out",
                str(dest),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["unchanged_pad_count"] == 4 and not result["eligible_for_release"]
    assert {f["code"] for f in result["offline_drc"]["findings"]} == {"D004"}
    pcb = parse_pcb_from_docs(load_project_docs(dest))
    c = pcb.components["R2"]
    assert (c.x, c.y, c.angle) == (370, 180, 90)
    assert (pcb.components["R1"].x, pcb.components["R1"].angle) == (150, 0)
    assert read_native_net_attributes(dest)["LINK"]["specialColor"] == "#42a5ff"
    assert len(pcb.tracks) == 2 and (pcb.vias[0].hole_d, pcb.vias[0].via_d) == (12, 26)
    assert all(
        (dest / path).read_bytes() == data
        for path, data in before.items()
        if path.suffix != ".epcb2"
    )
    assert main(["signal", "--path", str(dest), "--pin", "R2.1", "--hops", "0"]) == 0
    row = json.loads(capsys.readouterr().out)["nets"][0]
    assert (
        row["board"]["line_total_mil"] == 65.695 and len(row["board"]["estimated_pad_groups"]) == 2
    )
    assert row["terminals"][1]["pads"][0]["xy_mil"] == [370, 150.34]
    assert row["terminals"][1]["symbols"][0]["tip"] == [580, 300]
    with pytest.raises(ValueError, match="readback mismatch"):
        draw_pcb(dest, json.loads((EXAMPLE / "actions.json").read_text()), tmp_path / "duplicate")
    removed = tmp_path / "revision"
    draw_pcb(
        dest,
        {"remove_track_ids": result["added_track_ids"], "remove_via_ids": result["added_via_ids"]},
        removed,
    )
    after = parse_pcb_from_docs(load_project_docs(removed))
    assert not after.tracks and not after.vias
    assert before == snapshot(seed)


@NODE
def test_overlay_and_cli_fail_closed(tmp_path, seed, capsys):
    pytest.importorskip("numpy")
    dest = tmp_path / "views"
    files = trace_signal(seed, net="LINK", views=dest)["views"]["files"]
    assert len(files) == 2 and Path(files[1]).read_bytes().startswith(b"\x89PNG")
    assert main(["signal", "--path", str(seed), "--net", "MISSING"]) == 2
    assert "Unknown net" in capsys.readouterr().err
    with pytest.raises(ValueError, match="outside"):
        draw_pcb(seed, {"colors": {"LINK": "#123456"}}, seed / "nested")


@NODE
@pytest.mark.parametrize(
    "action,match",
    [
        ({"placements": {"NOPE": {"angle": 90}}}, "Unknown"),
        ({"placements": {"R2": {"pos_mil": [0, float("nan")]}}}, "finite"),
        ({"colors": {"TYPO": "#012345"}}, "Unknown pad net"),
        ({"colors": {"LINK": "red"}}, "RRGGBB"),
        (
            {
                "tracks": [
                    {
                        "net": "LINK",
                        "layer_id": 15,
                        "width_mil": 8,
                        "points_mil": [[100, 100], [200, 100]],
                    }
                ]
            },
            "layer",
        ),
        (
            {
                "tracks": [
                    {
                        "net": "LINK",
                        "layer_id": 1,
                        "width_mil": 8,
                        "points_mil": [[179.66, 150], [120.34, 150]],
                    }
                ]
            },
            "D001",
        ),
        (
            {"vias": [{"net": "LINK", "pos_mil": [150, 150], "od_mil": 14, "drill_mil": 8}]},
            "undersized",
        ),
        ({"remove_track_ids": ["bad"]}, "Unknown"),
        ({"clear_tracks": True}, "Expected fields"),
    ],
)
def test_reject_bad_actions(seed, tmp_path, action, match):
    dest = tmp_path / "bad"
    before = snapshot(seed)
    with pytest.raises(ValueError, match=match):
        draw_pcb(seed, action, dest)
    assert not dest.exists() and before == snapshot(seed)


@NODE
def test_progress_preserves_schematic_only_and_manual_defaults(tmp_path):
    from agent_eda_flow.agent_runtime import build_system_prompt
    from agent_eda_flow.workflow_compiler import build_agent_roadmap

    base = tmp_path / "draft"
    draw_schematic(DESIGN, base)
    for mode in ("free", "strict"):
        prompt = build_system_prompt("pcb", "manual", 1, 1, copilot_mode=mode)
        assert "draw-pcb" in prompt and "eda_pcb_route(" not in prompt
    roadmap = build_agent_roadmap(project_path=base)
    assert roadmap["entry_mode"] == "from_existing_schematic" and roadmap["start_at_phase"] == 1
    assert "sch-audit" in roadmap["recommended_next_command"]
    commands = [command for phase in roadmap["phases"] for command in phase["cli_sequence"]]
    assert any("draw-sch" in command for command in commands)
    assert any("draw-pcb" in command for command in commands)
    assert not any(
        cmd in command for command in commands for cmd in ("pcb-route", "pcb-place", "auto-layout")
    )


@NODE
def test_electrical_gate_blocks_before_copy(tmp_path, seed, monkeypatch):
    import agent_eda_flow.manual_design as manual

    monkeypatch.setattr(
        manual,
        "audit_project_electrical_rules",
        lambda _: {"ok": False, "findings": [{"code": "POWER_CONFLICT"}]},
    )
    dest = tmp_path / "blocked"
    with pytest.raises(ValueError, match="POWER_CONFLICT"):
        draw_pcb(seed, {"colors": {"LINK": "#123456"}}, dest)
    assert not dest.exists()


@NODE
def test_cross_page_opc_direction_and_flag_readback(tmp_path):
    base = tmp_path / "base"
    draw_schematic(DESIGN, base)
    spec = json.loads(DESIGN.read_text(encoding="utf8"))
    spec.update(sheets=2, sheetNames=["01_电阻入口", "02_电阻出口"], blocks=[])
    sch = spec["sch"]
    sch.update(place={}, wires=[], flags=[], ports=[], frames={})
    for i, side in [(1, 1), (2, -1)]:
        ref = f"R{i}"
        spec["blocks"].append({"title": spec["sheetNames"][i - 1], "sheet": i, "parts": [ref]})
        sch["place"][ref] = [300, 300, 0]
        sch["frames"][str(i)] = [130, 150, 470, 420]
        x, y = 300 + 20 * side, 300 - 20 * side
        sch["wires"].extend(
            [
                {"net": "LINK", "sheet": i, "points": [[x, 300], [x + side * 50, 300]]},
                {
                    "net": "RETURN",
                    "sheet": i,
                    "points": [[y, 300], [y - side * 30, 300], [y - side * 30, 220]],
                },
            ]
        )
        sch["ports"].append(
            {
                "net": "LINK",
                "kind": "OUT" if i == 1 else "IN",
                "sheet": i,
                "at": [x + side * 50, 300],
                "direction": [side, 0],
            }
        )
        sch["flags"].append(
            {"net": "RETURN", "kind": "down", "sheet": i, "at": [y - side * 30, 220]}
        )
    out = tmp_path / "two"
    report = draw_schematic(save(tmp_path / "two.json", spec), out, base=base)
    assert report["canvas"]["delivery_ready"] and report["base_compared"]
    sheets = parse_schematics_from_docs(load_project_docs(out))
    assert len(sheets) == 2
    for sheet in sheets:
        assert {c.kind for c in sheet.components} == {"part", "opc", "power"}
    sch["ports"][1]["direction"] = [1, 0]
    bad = save(tmp_path / "bad.json", spec)
    assert main(["draw-sch", "--design", str(bad), "--out", str(tmp_path / "bad")]) == 1


@NODE
def test_partial_edit_retains_precision_and_respects_locks(tmp_path, seed):
    board = tmp_path / "source"
    added = draw_pcb(seed, json.loads((EXAMPLE / "actions.json").read_text()), board)
    # Simulate a saved high-precision native project with locks.
    components = parse_pcb_from_docs(load_project_docs(board)).components
    locked = {components["R1"].comp_id, *added["added_track_ids"], *added["added_via_ids"]}
    file = next((board / "pcb").glob("*.epcb2"))
    rows = file.read_text(encoding="utf-8").splitlines()
    for i, row in enumerate(rows):
        head, _, data = row.partition("||")
        rid = json.loads(head).get("id")
        if rid in locked or rid == components["R2"].comp_id:
            body = json.loads(data.removesuffix("|"))
            if rid in locked:
                body["locked"] = True
            else:
                body["x"] = 370.123456
            rows[i] = head + "||" + json.dumps(body) + "|"
    file.write_text("\n".join(rows) + "\n", encoding="utf-8")
    before = snapshot(board)
    dest = tmp_path / "rotation"
    for actions in [
        {"placements": {"R1": {"angle": 180}}},
        {"remove_track_ids": added["added_track_ids"]},
        {"remove_via_ids": added["added_via_ids"]},
    ]:
        with pytest.raises(ValueError, match="(?i)locked"):
            draw_pcb(board, actions, dest)
        assert not dest.exists()
    draw_pcb(board, {"placements": {"R2": {"angle": -90}}}, dest)
    rotated = parse_pcb_from_docs(load_project_docs(dest)).components["R2"]
    assert (rotated.x, rotated.y, rotated.angle) == (370.123456, 180, 270)
    assert before == snapshot(board)


@NODE
def test_declared_nc_cannot_land_on_a_named_net(tmp_path):
    spec = json.loads(DESIGN.read_text(encoding="utf-8"))
    spec["parts"][1]["pins"]["1"] = "NC"
    dest = tmp_path / "nc"
    with pytest.raises(ValueError, match="R2|NC"):
        draw_schematic(save(tmp_path / "nc.json", spec), dest)
    assert not dest.exists()


@NODE
def test_cross_model_qa_geometry_lint_errors_signal_limit_and_pcb_diagnostics(tmp_path, seed):
    # 1. draw-sch --geometry returns world sheetBbox, sheetExtent, pin outwardDir (including rotated 270 deg)
    rot_spec = json.loads(DESIGN.read_text(encoding="utf-8"))
    rot_spec["sch"]["place"]["R2"] = [600, 300, 270]
    probe = draw_schematic(save(tmp_path / "rot.json", rot_spec))
    assert "1 sheet unit = 10 mil" in probe["units"]["schematic_detail"]
    r1 = next(p for p in probe["parts"] if p["ref"] == "R1")
    r2 = next(p for p in probe["parts"] if p["ref"] == "R2")
    assert r1["sheetBbox"] == [290, 296, 310, 304]
    assert r1["sheetExtent"] == [280, 296, 320, 304]
    assert {p["num"]: p["outwardDir"] for p in r1["pins"]} == {"1": [-1, 0], "2": [1, 0]}
    assert r2["sheetBbox"] == [596, 290, 604, 310]
    assert {p["num"]: p["outwardDir"] for p in r2["pins"]} == {"1": [0, 1], "2": [0, -1]}

    # 2. draw-sch surfaces Layout lint findings (e.g. L004 wire-through-body) instead of bare count
    lint_spec = json.loads(DESIGN.read_text(encoding="utf-8"))
    lint_spec["sch"]["wires"].append({"net": "LINK", "points": [[280, 300], [320, 300]]})
    with pytest.raises(ValueError, match=r"Layout lint failed|L004|touches R1"):
        draw_schematic(save(tmp_path / "lint_bad.json", lint_spec), tmp_path / "lint_out")
    assert not (tmp_path / "lint_out").exists()

    # 3. signal --limit and omitted_refs reveal hidden IC terminals on high-fanout rails + typo suggestions
    topo_parts = [
        {"designator": f"C{i:02d}", "assembly_state": "FITTED", "pad_connections": {"1": {"net": "VCC_1V8"}}}
        for i in range(1, 35)
    ] + [
        {"designator": "U9", "assembly_state": "FITTED", "pad_connections": {"A1": {"net": "VCC_1V8"}}}
    ]
    topo_pads = [{"designator": r["designator"], "pad_num": next(iter(r["pad_connections"]))} for r in topo_parts]
    save(
        tmp_path / "electrical_topology.json",
        {
            "source_sha256": "qa",
            "components": topo_parts,
            "nets": [{"net_name": "VCC_1V8", "net_role": "power", "pads": topo_pads}],
        },
    )
    default_trace = trace_signal(tmp_path, net="VCC_1V8")
    assert default_trace["nets"][0]["omitted"] == 3
    assert "U9" in default_trace["nets"][0]["omitted_refs"]
    full_trace = trace_signal(tmp_path, net="VCC_1V8", limit=64)
    assert full_trace["nets"][0]["omitted"] == 0
    assert "omitted_refs" not in full_trace["nets"][0]
    assert any(t["pin"] == "U9.A1" for t in full_trace["nets"][0]["terminals"])
    with pytest.raises(ValueError, match=r"Unknown net.*VCC_1V8"):
        trace_signal(tmp_path, net="VCC_1V88")

    # 4. draw-pcb returns added_tracks/added_vias/active_copper_layers/units & distinct actionable errors
    p1 = tmp_path / "p1_diag"
    res = draw_pcb(seed, json.loads((EXAMPLE / "actions.json").read_text(encoding="utf-8")), p1)
    assert res["units"] == {"coords": "mil", "angle": "ccw_deg"}
    assert res["active_copper_layers"] == [1, 2]
    assert len(res["added_tracks"]) == len(res["added_track_ids"]) == 2
    assert res["added_tracks"][0]["id"] == res["added_track_ids"][0]
    assert res["added_vias"][0]["pos_mil"] == [235.0, 175.0]
    with pytest.raises(ValueError, match=r"active copper layers.*\[1, 2\]"):
        draw_pcb(
            seed,
            {"tracks": [{"net": "LINK", "layer_id": 15, "width_mil": 8, "points_mil": [[100, 100], [200, 100]]}]},
            tmp_path / "bad_layer",
        )
    with pytest.raises(ValueError, match=r"2L board requires od_mil >= 24, drill_mil >= 12"):
        draw_pcb(
            seed,
            {"vias": [{"net": "LINK", "pos_mil": [150, 150], "od_mil": 14, "drill_mil": 8}]},
            tmp_path / "bad_via",
        )
    with pytest.raises(ValueError, match=r"Unknown pad net 'LINKK'.*LINK"):
        draw_pcb(seed, {"colors": {"LINKK": "#112233"}}, tmp_path / "bad_net")
    with pytest.raises(ValueError, match="Duplicate remove_track_ids"):
        draw_pcb(
            p1,
            {"remove_track_ids": [res["added_track_ids"][0], res["added_track_ids"][0]]},
            tmp_path / "dup_rm",
        )


def test_board_views_zero_dependency_without_numpy(monkeypatch):
    import agent_eda_flow.board_views as bv

    monkeypatch.setattr(bv, "np", None)
    with pytest.raises(RuntimeError, match="NumPy is required"):
        bv._require_numpy()


def test_c4_painpoints_publish_retry_inline_fp_hash_extend_base_and_json_flag(
    tmp_path: Path, monkeypatch, capsys
):
    from types import SimpleNamespace

    from agent_eda_flow import cli, manual_design

    # 1. _publish_stage recovers cleanly from transient Windows PermissionError (WinError 5)
    src_stage = tmp_path / "stage_win5"
    src_stage.mkdir()
    (src_stage / "probe.txt").write_text("ok", encoding="utf-8")
    dst_dir = tmp_path / "published_win5"

    def _always_locked(self, target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(Path, "rename", _always_locked)
    monkeypatch.setattr(manual_design.time, "sleep", lambda _s: None)
    manual_design._publish_stage(src_stage, dst_dir)
    assert (dst_dir / "probe.txt").read_text(encoding="utf-8") == "ok"
    monkeypatch.undo()

    # 2. _library_footprints ignores DOCHEAD/META UUID churn but catches PAD drift
    doc_a = SimpleNamespace(
        doc_type="FOOTPRINT",
        uuid="fp_uuid_1",
        records={
            "DOCHEAD": (1, "DOCHEAD", {"uuid": "aaa", "updateTime": 100}),
            "META": (2, "META", {"title": "INLINE_BGA", "source": "run1"}),
            "PAD1": (3, "PAD", {"num": "A1", "x": 0, "y": 0}),
        },
    )
    doc_b = SimpleNamespace(
        doc_type="FOOTPRINT",
        uuid="fp_uuid_2",
        records={
            "DOCHEAD": (1, "DOCHEAD", {"uuid": "bbb", "updateTime": 200}),
            "META": (2, "META", {"title": "INLINE_BGA", "source": "run2"}),
            "PAD1": (3, "PAD", {"num": "A1", "x": 0, "y": 0}),
        },
    )
    doc_c = SimpleNamespace(
        doc_type="FOOTPRINT",
        uuid="fp_uuid_3",
        records={
            "DOCHEAD": (1, "DOCHEAD", {"uuid": "ccc", "updateTime": 300}),
            "META": (2, "META", {"title": "INLINE_BGA", "source": "run3"}),
            "PAD1": (3, "PAD", {"num": "A1", "x": 10, "y": 0}),
        },
    )
    by_id_a, _ = manual_design._library_footprints([doc_a])
    by_id_b, _ = manual_design._library_footprints([doc_b])
    by_id_c, _ = manual_design._library_footprints([doc_c])
    assert by_id_a["fp_uuid_1"] == by_id_b["fp_uuid_2"]
    assert by_id_a["fp_uuid_1"] != by_id_c["fp_uuid_3"]

    # 3. draw-sch --extend-base preserves prior parts/pins while allowing additive extensions
    base_design = json.loads(DESIGN.read_text(encoding="utf-8"))
    s1 = tmp_path / "ext_s1"
    d1 = tmp_path / "d1.json"
    d1.write_text(json.dumps(base_design), encoding="utf-8")
    res1 = manual_design.draw_schematic(d1, s1)
    assert res1["parts"] == 2

    ext_design = json.loads(json.dumps(base_design))
    ext_design["blocks"][0]["parts"].append("R3")
    ext_design["parts"].append(
        {
            "id": "R3",
            "symbol": "RES",
            "footprint": "R0603",
            "mpn": "0603WAF1002T5E",
            "lcsc": "C25804",
            "pins": {"1": "LINK", "2": "RETURN"},
            "value": "4.7k",
            "displayValue": True,
        }
    )
    ext_design["sch"]["place"]["R3"] = [450, 360, 0]
    ext_design["sch"]["wires"].append(
        {"net": "LINK", "points": [[430, 360], [430, 300]], "label": False}
    )
    ext_design["sch"]["wires"].append(
        {"net": "RETURN", "points": [[470, 360], [660, 360], [660, 300]], "label": False}
    )
    ext_design["pcb"]["place"]["R3"] = [250, 250, 0]
    d2 = tmp_path / "d2.json"
    d2.write_text(json.dumps(ext_design), encoding="utf-8")
    s2 = tmp_path / "ext_s2"
    rc_ext = cli.main(["draw-sch", "--design", str(d2), "--extend-base", str(s1), "--out", str(s2), "--json"])
    assert rc_ext in (0, 1)
    out_ext = json.loads(capsys.readouterr().out)
    assert out_ext["extend_base_compared"] is True
    assert out_ext["parts"] == 3

    # Drift on prior part value must still be rejected by --extend-base
    bad_ext = json.loads(json.dumps(ext_design))
    bad_ext["parts"][0]["value"] = "99k"
    d3 = tmp_path / "d3.json"
    d3.write_text(json.dumps(bad_ext), encoding="utf-8")
    rc_bad = cli.main(["draw-sch", "--design", str(d3), "--extend-base", str(s1), "--out", str(tmp_path / "ext_bad")])
    assert rc_bad == 2
    assert "BOM changed" in capsys.readouterr().err

    # 4. signal --json flag accepted cleanly
    rc_sig = cli.main(["signal", "--path", str(s2), "--pin", "R1.1", "--json"])
    assert rc_sig == 0
    sig_out = json.loads(capsys.readouterr().out)
    assert sig_out["nets"][0]["net"] == "RETURN"


@NODE
def test_draw_pcb_explicit_pours_regions_cutouts_outline_and_silk_roundtrip(tmp_path: Path, seed: Path) -> None:
    """Task 1: full round-trip + zero collateral drift for pours, regions, cutouts, outline & explicit silk."""
    before_seed = snapshot(seed)

    def _designator_attrs(board_dir: Path) -> dict[str, dict]:
        docs = load_project_docs(board_dir)
        board = next(d for d in docs if d.doc_type == "PCB")
        comp_by_id = {
            cid: body
            for cid, (_, kind, body) in board.records.items()
            if kind == "COMPONENT"
        }
        out = {}
        for _rid, (_, kind, body) in board.records.items():
            if kind == "ATTR" and body.get("key") == "Designator" and body.get("parentId") in comp_by_id:
                out[str(body["value"])] = dict(body)
        return out

    seed_silks = _designator_attrs(seed)
    seed_pcb = parse_pcb_from_docs(load_project_docs(seed))

    # 1. Placement move WITHOUT silk leaves ALL silkscreens 100% untouched
    p_move_only = tmp_path / "p_move_only"
    r_move = draw_pcb(seed, {"placements": {"R2": {"pos_mil": [360, 190], "angle": 90}}}, p_move_only)
    assert r_move["updated_silkscreens"] == []
    assert r_move["outline_updated"] is False
    assert _designator_attrs(p_move_only) == seed_silks

    # 2. Add pours, regions, arc-vertex cutout, rounded outline, and explicit silk ONLY on R2
    p_full = tmp_path / "p_full"
    actions_full = {
        "placements": {
            "R2": {
                "pos_mil": [360, 190],
                "angle": 90,
                "silk": {
                    "x": 360.5,
                    "y": 245.25,
                    "angle": 90,
                    "mirror": False,
                    "visible": True,
                    "font_size": 36,
                },
            }
        },
        "pours": [
            {
                "net": "RETURN",
                "layer_id": 2,
                "name": "POUR_L2_RETURN",
                "polygon": [[20, 20], [480, 20], [480, 330], [20, 330]],
                "order": 1,
                "fineness": 4,
                "keep_island": False,
                "force_rect": False,
            }
        ],
        "regions": [
            {
                "layer_id": 1,
                "name": "KEEP_RF_TOP",
                "prohibit_types": ["TRACK", "COPPER"],
                "polygon": [[400, 240], [470, 240], [470, 310], [400, 310]],
                "locked": True,
            }
        ],
        "cutouts": [
            {
                "name": "HV_AIR_SLOT",
                "vertices": [[220, 40, 8], [270, 40, 8], [270, 90, 8], [220, 90, 8]],
                "locked": True,
            }
        ],
        "outline": {"size_mil": [540, 380], "corner_radius_mil": 25},
    }
    res_full = draw_pcb(seed, actions_full, p_full)
    assert len(res_full["added_pours"]) == 1
    assert res_full["added_pours"][0]["name"] == "POUR_L2_RETURN"
    assert res_full["added_pours"][0]["order"] == 1
    assert res_full["added_pours"][0]["fineness"] == 4
    assert res_full["removed_pours"] == []
    assert len(res_full["added_regions"]) == 1
    assert res_full["added_regions"][0]["prohibit_types"] == ["TRACK", "COPPER"]
    assert res_full["removed_regions"] == []
    assert len(res_full["added_cutouts"]) == 1
    assert res_full["added_cutouts"][0]["name"] == "HV_AIR_SLOT"
    assert res_full["outline_updated"] is True
    assert res_full["board_bbox_mil"] == [0.0, 0.0, 540.0, 380.0]
    assert len(res_full["updated_silkscreens"]) == 1
    assert res_full["updated_silkscreens"][0]["ref"] == "R2"
    assert res_full["updated_silkscreens"][0]["x_mil"] == 360.5
    assert res_full["updated_silkscreens"][0]["y_mil"] == 245.25
    assert res_full["updated_silkscreens"][0]["font_size"] == 36.0

    # Verify R1's silkscreen had ZERO collateral drift while R2's silkscreen updated precisely
    full_silks = _designator_attrs(p_full)
    assert full_silks["R1"] == seed_silks["R1"]
    assert full_silks["R2"]["x"] == 360.5
    assert full_silks["R2"]["y"] == 245.25
    assert full_silks["R2"]["angle"] == 90.0
    assert full_silks["R2"]["fontSize"] == 36.0

    # Reopen and verify parsed board geometry matches
    pcb_full = parse_pcb_from_docs(load_project_docs(p_full))
    assert len(pcb_full.pours) == 1 and pcb_full.pours[0].net == "RETURN"
    assert len(pcb_full.regions) == 1 and pcb_full.regions[0].name == "KEEP_RF_TOP"
    assert len(pcb_full.cutouts) == 1
    assert pcb_full.board_bbox == (0.0, 0.0, 540.0, 380.0)
    assert len(pcb_full.components) == len(seed_pcb.components)

    # 3. Default clear_existing_cutouts=False preserves prior cutouts when adding a second cutout (in mm units!)
    p_mm = tmp_path / "p_mm"
    res_mm = draw_pcb(
        p_full,
        {
            "units": "mm",
            "cutouts": [{"name": "SLOT_MM", "polygon": [[1, 1], [3, 1], [3, 2], [1, 2]]}],
            "outline": {"polygon": [[0, 0], [15, 0], [15, 10], [0, 10]]},
            "placements": {"R1": {"silk": {"x": 4.0, "y": 5.0, "visible": False}}},
        },
        p_mm,
    )
    assert res_mm["cleared_existing_cutouts"] is False
    assert len(parse_pcb_from_docs(load_project_docs(p_mm)).cutouts) == 2
    assert res_mm["outline_updated"] is True
    assert abs(res_mm["board_bbox_mil"][2] - round(15 / 0.0254, 3)) < 0.05
    mm_silks = _designator_attrs(p_mm)
    assert mm_silks["R2"] == full_silks["R2"]
    assert abs(mm_silks["R1"]["x"] - round(4.0 / 0.0254, 3)) < 0.01
    assert mm_silks["R1"]["valueVisible"] is False

    # 4. Explicit remove_pour_ids, remove_region_ids & clear_existing_cutouts=True
    p_rm = tmp_path / "p_rm"
    res_rm = draw_pcb(
        p_mm,
        {
            "remove_pour_ids": [res_full["added_pours"][0]["id"]],
            "remove_region_ids": [res_full["added_regions"][0]["id"]],
            "clear_existing_cutouts": True,
        },
        p_rm,
    )
    assert res_rm["removed_pours"] == [res_full["added_pours"][0]["id"]]
    assert res_rm["removed_regions"] == [res_full["added_regions"][0]["id"]]
    assert res_rm["cleared_existing_cutouts"] is True
    assert len(res_rm["cleared_cutout_ids"]) == 2
    pcb_rm = parse_pcb_from_docs(load_project_docs(p_rm))
    assert not pcb_rm.pours and not pcb_rm.regions and not pcb_rm.cutouts
    assert before_seed == snapshot(seed)


@NODE
@pytest.mark.parametrize(
    "action,match",
    [
        ({"units": "inch", "colors": {"LINK": "#112233"}}, "Invalid units"),
        (
            {"pours": [{"net": "MISSING", "layer_id": 2, "name": "P1", "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "Unknown pad net",
        ),
        (
            {"pours": [{"net": "RETURN", "layer_id": 15, "name": "P1", "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "active copper layers",
        ),
        (
            {"pours": [{"net": "RETURN", "layer_id": 2, "name": "P1", "polygon": [[0, 0], [10, 0], [20, 0]]}]},
            "degenerate",
        ),
        (
            {"pours": [{"net": "RETURN", "layer_id": 2, "name": "  ", "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "non-empty string",
        ),
        (
            {"pours": [{"net": "RETURN", "layer_id": 2, "name": "P1", "fineness": 0, "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "fineness",
        ),
        ({"remove_pour_ids": ["nonexistent_pour"]}, "Unknown remove_pour_ids"),
        (
            {"regions": [{"layer_id": 99, "prohibit_types": ["TRACK"], "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "Invalid region layer_id",
        ),
        (
            {"regions": [{"layer_id": 1, "prohibit_types": ["BOGUS"], "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "Unknown prohibit_type",
        ),
        (
            {"regions": [{"layer_id": 1, "prohibit_types": [], "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "non-empty list",
        ),
        (
            {"regions": [{"layer_id": 1, "prohibit_types": ["TRACK", "TRACK"], "polygon": [[0, 0], [50, 0], [50, 50]]}]},
            "Duplicate prohibit_type",
        ),
        ({"remove_region_ids": ["nonexistent_region"]}, "Unknown remove_region_ids"),
        ({"cutouts": [{"name": "EMPTY"}]}, "exactly one of 'polygon' or 'vertices'"),
        (
            {
                "cutouts": [
                    {
                        "polygon": [[0, 0], [50, 0], [50, 50]],
                        "vertices": [[0, 0, 5], [50, 0, 5], [50, 50, 5]],
                    }
                ]
            },
            "exactly one of 'polygon' or 'vertices'",
        ),
        (
            {"cutouts": [{"vertices": [[0, 0, -5], [50, 0, 0], [50, 50, 0]]}]},
            "must be >= 0",
        ),
        ({"clear_existing_cutouts": "yes"}, "Expected boolean"),
        ({"outline": {}}, "must specify either"),
        (
            {"outline": {"size_mil": [500, 300], "size": [500, 300]}},
            "cannot specify both",
        ),
        (
            {"outline": {"size_mil": [200, 100], "corner_radius_mil": 60}},
            "must be < half",
        ),
        (
            {"placements": {"R2": {"silk": {"x": 100}}}},
            "Expected fields",
        ),
        (
            {"placements": {"R2": {"silk": {"x": 100, "y": 100, "font_size": -5}}}},
            "font_size must be > 0",
        ),
    ],
)
def test_draw_pcb_new_primitives_fail_fast(seed: Path, tmp_path: Path, action: dict, match: str) -> None:
    dest = tmp_path / "bad_new_prim"
    before = snapshot(seed)
    with pytest.raises(ValueError, match=match):
        draw_pcb(seed, action, dest)
    assert not dest.exists() and before == snapshot(seed)


@NODE
def test_c4_p1_title_block_keepout_lint_and_sch_audit(tmp_path: Path) -> None:
    """Task 3.1: A4 (460..1170, 0..193) and A3 (970..1680, 0..193) title-block keepout in lint.js & sch-audit."""
    from agent_eda_flow.sch_engine import audit_schematic_canvas

    # 1. A4 sheet with titleBlock=True: block & component intruding into bottom-right title block [460,0,1170,193]
    bad_a4 = json.loads(DESIGN.read_text(encoding="utf-8"))
    bad_a4["frame"]["titleBlock"] = True
    bad_a4["sch"]["frames"]["1"] = [20, 20, 560, 470]
    bad_a4["sch"]["place"]["R1"] = [200, 300, 0]
    bad_a4["sch"]["place"]["R2"] = [500, 100, 0]
    bad_a4["sch"]["wires"] = [
        {"net": "LINK", "points": [[220, 300], [440, 300], [440, 100], [480, 100]], "label": False},
        {"net": "RETURN", "points": [[180, 300], [140, 300], [140, 60], [540, 60], [540, 100], [520, 100]], "label": False},
    ]
    bad_a4_dir = tmp_path / "bad_a4"
    res_build = run_eprj3_script("build", ["--design", str(save(tmp_path / "bad_a4.json", bad_a4)), "--dir", str(bad_a4_dir), "--schematic-only", "--allow-lint"])
    assert res_build["ok"], res_build
    lint_res = run_eprj3_script("lint-layout", ["--dir", str(bad_a4_dir), "--json"])
    assert any(f.get("code") == "L011" and f.get("level") == "error" for f in lint_res["data"]["findings"])
    audit_res = audit_schematic_canvas(bad_a4_dir, strict_opc=True, strict_visual=False)
    assert audit_res["passed"] is False
    assert audit_res["delivery_ready"] is False
    assert audit_res["summary"]["total_title_block_overlaps"] >= 2
    assert any(e["gate"] == "G_SCH13_TITLE_BLOCK_OVERLAP" for e in audit_res["errors"])

    # 2. Clean A4 sheet with titleBlock=True (all content above y=210, never flags frame's own attrs/table)
    good_a4 = json.loads(DESIGN.read_text(encoding="utf-8"))
    good_a4["frame"]["titleBlock"] = True
    good_a4["sch"]["frames"]["1"] = [190, 210, 710, 410]
    good_a4_dir = tmp_path / "good_a4"
    rep_good = draw_schematic(save(tmp_path / "good_a4.json", good_a4), good_a4_dir)
    assert rep_good["canvas"]["passed"] is True
    assert rep_good["canvas"]["delivery_ready"] is True
    assert rep_good["canvas"]["summary"]["total_title_block_overlaps"] == 0

    # 3. A3 sheet (1680x1170) with titleBlock=True: x=500..700, y=50..180 is CLEAN (left of A3 title block x1=970)
    good_a3 = json.loads(DESIGN.read_text(encoding="utf-8"))
    good_a3["frame"].update({"paper": "A3", "titleBlock": True})
    good_a3["sch"]["frames"]["1"] = [420, 40, 920, 350]
    good_a3["sch"]["place"]["R1"] = [500, 120, 0]
    good_a3["sch"]["place"]["R2"] = [700, 120, 0]
    good_a3["sch"]["wires"] = [
        {"net": "LINK", "points": [[520, 120], [680, 120]], "label": False},
        {"net": "RETURN", "points": [[480, 120], [450, 120], [450, 60], [750, 60], [750, 120], [720, 120]], "label": False},
    ]
    good_a3_dir = tmp_path / "good_a3"
    rep_a3 = draw_schematic(save(tmp_path / "good_a3.json", good_a3), good_a3_dir)
    assert rep_a3["canvas"]["delivery_ready"] is True
    assert rep_a3["canvas"]["summary"]["total_title_block_overlaps"] == 0

    # 4. A3 sheet intruding into [970, 0, 1680, 193] fails both L011 and G_SCH13_TITLE_BLOCK_OVERLAP
    bad_a3 = json.loads(json.dumps(good_a3))
    bad_a3["sch"]["frames"]["1"] = [900, 40, 1400, 350]
    bad_a3["sch"]["place"]["R1"] = [1020, 120, 0]
    bad_a3["sch"]["place"]["R2"] = [1220, 120, 0]
    bad_a3["sch"]["wires"] = [
        {"net": "LINK", "points": [[1040, 120], [1200, 120]], "label": False},
        {"net": "RETURN", "points": [[1000, 120], [960, 120], [960, 60], [1260, 60], [1260, 120], [1240, 120]], "label": False},
    ]
    bad_a3_dir = tmp_path / "bad_a3"
    r_ba3 = run_eprj3_script("build", ["--design", str(save(tmp_path / "bad_a3.json", bad_a3)), "--dir", str(bad_a3_dir), "--schematic-only", "--allow-lint"])
    assert r_ba3["ok"], r_ba3
    lint_a3 = run_eprj3_script("lint-layout", ["--dir", str(bad_a3_dir), "--json"])
    assert any(f.get("code") == "L011" for f in lint_a3["data"]["findings"])
    aud_a3 = audit_schematic_canvas(bad_a3_dir, strict_opc=True, strict_visual=True)
    assert aud_a3["delivery_ready"] is False
    assert aud_a3["summary"]["total_title_block_overlaps"] >= 1


def test_c4_p1_sch_audit_visible_short_value_width_no_false_positive_or_negative(tmp_path: Path) -> None:
    """Task 3.2: G_SCH2/G_SCH12 measures true visible short Value (47uF) instead of 19-char MPN Name."""
    from agent_eda_flow.eprj3_parser import RawDoc
    from agent_eda_flow.sch_engine import (
        _resolve_attr_display_text,
        audit_schematic_canvas,
        parse_schematics_from_docs,
    )

    # Direct unit verification of _resolve_attr_display_text across all visibility/formula modes
    dm_formula = {"_title": "GRM21BR61A476ME15L", "Manufacturer Part": "GRM21BR61A476ME15L", "Name": "={Value}", "Value": "47uF"}
    assert _resolve_attr_display_text("Name", {"value": None, "valueVisible": True}, {}, dm_formula, "C1") == "47uF"
    assert _resolve_attr_display_text("Name", {"value": "GRM21BR61A476ME15L", "valueVisible": True}, {}, dm_formula, "C1") == "47uF"
    assert _resolve_attr_display_text("Name", {"value": "GRM21BR61A476ME15L", "valueVisible": False}, {}, dm_formula, "C1") == ""
    assert _resolve_attr_display_text("Name", {"value": "GRM21BR61A476ME15L", "valueVisible": True, "visible": False}, {}, dm_formula, "C1") == ""
    # Non-passive IC displaying its real MPN must NOT be truncated
    dm_ic = {"_title": "STM32F407VET6", "Manufacturer Part": "STM32F407VET6", "Name": "={Manufacturer Part}", "Value": ""}
    assert _resolve_attr_display_text("Name", {"value": "STM32F407VET6", "valueVisible": True}, {}, dm_ic, "U1") == "STM32F407VET6"

    # Full audit_schematic_canvas check on synthetic .esch2 docs:
    # C1 at x=100 has long MPN Name="GRM21BR61A476ME15L" with formula Value="47uF"; C2 sits 45 units right at x=145.
    # 19-char MPN (~85 units wide) would falsely collide with C2 AND clip Bento right border x=190;
    # true 4-char "47uF" (~19 units wide) sits cleanly with zero G_SCH2 / G_SCH12!
    def _make_doc(c2_x: float) -> list[RawDoc]:
        dev_doc = RawDoc(
            doc_type="DEVICE",
            uuid="dev_cap",
            client="test",
            records={
                "META": (1, "META", {
                    "title": "GRM21BR61A476ME15L",
                    "attributes": {
                        "Manufacturer Part": "GRM21BR61A476ME15L",
                        "Name": "={Value}",
                        "Value": "47uF",
                    },
                })
            },
        )
        sch_doc = RawDoc(
            doc_type="SCH_PAGE",
            uuid="sch_1",
            client="test",
            records={
                "META": (1, "META", {"title": "P1"}),
                "rect_bento": (2, "RECT", {"dotX1": 50, "dotY1": 250, "dotX2": 195, "dotY2": 400, "strokeColor": "#000000", "strokeStyle": "SHORT_DASH", "strokeWidth": 1}),
                "c1": (3, "COMPONENT", {"x": 100, "y": 320, "rotation": 0}),
                "c1_dev": (4, "ATTR", {"parentId": "c1", "key": "Device", "value": "dev_cap", "valueVisible": False}),
                "c1_des": (5, "ATTR", {"parentId": "c1", "key": "Designator", "value": "C1", "x": 100, "y": 345, "fontSize": 8.5, "align": "LEFT_BOTTOM", "valueVisible": True}),
                "c1_nm": (6, "ATTR", {"parentId": "c1", "key": "Name", "value": "GRM21BR61A476ME15L", "x": 100, "y": 300, "fontSize": 8.5, "align": "LEFT_BOTTOM", "valueVisible": True}),
                "c2": (7, "COMPONENT", {"x": c2_x, "y": 320, "rotation": 0}),
                "c2_dev": (8, "ATTR", {"parentId": "c2", "key": "Device", "value": "dev_cap", "valueVisible": False}),
                "c2_des": (9, "ATTR", {"parentId": "c2", "key": "Designator", "value": "C2", "x": c2_x, "y": 345, "fontSize": 8.5, "align": "LEFT_BOTTOM", "valueVisible": True}),
                "c2_nm": (10, "ATTR", {"parentId": "c2", "key": "Name", "value": None, "x": c2_x, "y": 300, "fontSize": 8.5, "align": "LEFT_BOTTOM", "valueVisible": True}),
            },
        )
        return [dev_doc, sch_doc]

    sheets_clean = parse_schematics_from_docs(_make_doc(145.0))
    lbls = {lb.owner_desc: lb.text for lb in sheets_clean[0].attr_labels}
    assert lbls["C1.Name"] == "47uF"
    assert lbls["C2.Name"] == "47uF"

    import agent_eda_flow.sch_engine as se

    orig_load = se.load_project_docs
    try:
        se.load_project_docs = lambda _p: _make_doc(145.0)
        rep_clean = audit_schematic_canvas(tmp_path, strict_opc=True, strict_visual=True)
        assert rep_clean["summary"]["total_text_collisions"] == 0
        assert rep_clean["summary"]["total_box_border_clips"] == 0

        # Real collision: move C2 to x=110 so "47uF" genuinely overlaps "47uF" -> MUST still be caught!
        se.load_project_docs = lambda _p: _make_doc(110.0)
        rep_hit = audit_schematic_canvas(tmp_path, strict_opc=True, strict_visual=True)
        assert rep_hit["summary"]["total_text_collisions"] >= 1
        assert rep_hit["delivery_ready"] is False
    finally:
        se.load_project_docs = orig_load


def test_c4_p1_client_verify_blank_png_retry_and_sch_drc_rule_counts(tmp_path: Path, monkeypatch) -> None:
    """Task 3.3: pure-Python PNG blank detector + auto-retry (<=2) + full sch_drc.rule_counts."""
    import struct
    import zlib

    from agent_eda_flow import eda_client_bridge as ecb

    def _make_png(w: int, h: int, *, draw_lines: bool) -> bytes:
        rows = bytearray()
        for y in range(h):
            rows.append(0)  # filter None
            for x in range(w):
                if draw_lines and (x in (10, 20, 30, 40) or y in (10, 20, 30, 40)):
                    rows.extend((0, 160, 0))
                else:
                    rows.extend((255, 255, 255))

        def _chunk(ctype: bytes, payload: bytes) -> bytes:
            crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
            return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(rows)))
            + _chunk(b"IEND", b"")
        )

    blank_png = _make_png(160, 120, draw_lines=False)
    valid_png = _make_png(160, 120, draw_lines=True)

    st_blank = ecb.inspect_screenshot_blank_status(blank_png)
    assert st_blank["is_blank"] is True
    assert st_blank["reason"] == "near_uniform_background"
    assert st_blank["dominant_ratio"] >= 0.992

    st_valid = ecb.inspect_screenshot_blank_status(valid_png)
    assert st_valid["is_blank"] is False
    assert st_valid["non_background_ratio"] > 0.05

    st_corrupt = ecb.inspect_screenshot_blank_status(b"not a png")
    assert st_corrupt["is_blank"] is True
    assert st_corrupt["reason"] == "invalid_or_empty_png"

    # Mock client_verify end-to-end:
    # 1) sch_drc returns truncated 200 violations + full 299 rule_counts -> preserved verbatim
    # 2) legacy screenshot emits blank PNG on attempt 1, valid PNG on retry 1 -> recovered automatically!
    proj_dir = tmp_path / "mock_proj"
    (proj_dir / "sch").mkdir(parents=True)
    (proj_dir / "sch" / "P1.esch2").write_text("", encoding="utf-8")
    shot_dir = tmp_path / "shots"

    monkeypatch.setattr(ecb, "client_doctor", lambda: {"ok": True, "bin": ""})
    monkeypatch.setattr(ecb.time, "sleep", lambda _s: None)
    shot_calls = {"n": 0}

    def _fake_eprj3(script: str, args: list[str]):
        assert script == "eda"
        if args[0] == "sch-drc":
            return {
                "ok": True,
                "data": {
                    "ok": True,
                    "value": {
                        "passed": True,
                        "counts": {"fatalError": 0, "error": 0, "warn": 299},
                        "total": 299,
                        "rule_counts": {"SHOWDANDLING": 295, "ATTRMATCHCODE": 4},
                        "violations": [{"type": "warn", "rule": "SHOWDANDLING"}] * 200,
                    },
                },
            }
        if args[0] == "screenshot":
            shot_calls["n"] += 1
            out_p = shot_dir / "P1.png"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(blank_png if shot_calls["n"] == 1 else valid_png)
            return {
                "ok": True,
                "data": {"ok": True, "value": {"written": [{"file": str(out_p), "name": "P1", "size": out_p.stat().st_size}]}},
            }
        raise AssertionError(f"Unexpected eprj3 script call: {script} {args}")

    monkeypatch.setattr(ecb, "run_eprj3_script", _fake_eprj3)
    res = ecb.run_client_verification(
        proj_dir,
        run_sch_drc=True,
        run_pcb_drc=False,
        rebuild_pours=False,
        screenshot_dir=shot_dir,
        screenshot_doc="sch",
    )
    assert res["ok"] is True
    assert res["sch_drc"]["rule_counts"] == {"SHOWDANDLING": 295, "ATTRMATCHCODE": 4}
    assert sum(res["sch_drc"]["rule_counts"].values()) == 299
    assert res["sch_drc"]["rule_counts"].get("NETOBJECTONGRID", 0) == 0
    assert res["sch_drc"]["rule_counts"].get("SHOWFLOATING", 0) == 0

    bd = res["screenshots"]["schematic"]["blank_detection"]
    assert bd["blank_detected_initial"] == ["P1"]
    assert bd["retries_attempted"] == 1
    assert bd["recovered_pages"] == ["P1"]
    assert bd["remaining_blank_pages"] == []
    assert "blank_warning" not in res["screenshots"]["schematic"]
    assert shot_calls["n"] == 2

    # Also test fallback rule_counts tally when eda.js omits rule_counts
    assert ecb._summarize_sch_drc_rule_counts(
        {"violations": [{"rule": "R1"}, {"rule": "R1"}, {"code": "R2"}]}
    ) == {"R1": 2, "R2": 1}

    # Also test max_retries=2 cap when blank persists across all retries
    shot_dir_stuck = tmp_path / "shots_stuck"
    stuck_calls = {"n": 0}

    def _fake_stuck(script: str, args: list[str]):
        if args[0] == "screenshot":
            stuck_calls["n"] += 1
            out_p = shot_dir_stuck / "P1.png"
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(blank_png)
            return {
                "ok": True,
                "data": {"ok": True, "value": {"written": [{"file": str(out_p), "name": "P1", "size": out_p.stat().st_size}]}},
            }
        return _fake_eprj3(script, args)

    monkeypatch.setattr(ecb, "run_eprj3_script", _fake_stuck)
    res_stuck = ecb.run_client_verification(
        proj_dir,
        run_sch_drc=False,
        run_pcb_drc=False,
        rebuild_pours=False,
        screenshot_dir=shot_dir_stuck,
        screenshot_doc="sch",
    )
    bd_stuck = res_stuck["screenshots"]["schematic"]["blank_detection"]
    assert bd_stuck["retries_attempted"] == 2
    assert bd_stuck["remaining_blank_pages"] == ["P1"]
    assert "blank_warning" in res_stuck["screenshots"]["schematic"]
    assert stuck_calls["n"] == 3  # 1 initial + 2 retries


def test_sch_audit_blocks_intra_sheet_opc_soup_gnd_opc_and_generic_values(tmp_path: Path) -> None:
    """G_SCH14/G_SCH15/G_SCH16 reject net-label OPC soup, GND OPCs, micro-stub wires & generic RES/CAP labels."""
    from agent_eda_flow.eprj3_bridge import run_eprj3_script
    from agent_eda_flow.sch_engine import audit_schematic_canvas

    # 1) Bad schematic: 4 passives in one frame with 1-unit micro-stub wires, GND as OPC, generic RES/CAP values, 0 direct links
    soup_design = {
        "name": "OpcSoupTrap",
        "sheetNames": ["01_断线汤反例"],
        "frame": {"paper": "A4", "tightGrid": True, "cleanSchematic": True, "zoneStroke": "SHORT_DASH", "titleBlock": False},
        "blocks": [{"title": "ALL", "sheet": 1, "parts": ["R1", "R2", "C1", "C2"]}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0603", "mpn": "RES", "value": "RES", "displayValue": True, "pins": {"1": "N1", "2": "GND"}},
            {"id": "R2", "symbol": "RES", "footprint": "R0603", "mpn": "RES", "value": "RES", "displayValue": True, "pins": {"1": "N1", "2": "N2"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0603", "mpn": "CAP", "value": "CAP", "displayValue": True, "pins": {"1": "N2", "2": "GND"}},
            {"id": "C2", "symbol": "CAP", "footprint": "C0603", "mpn": "CAP", "value": "CAP", "displayValue": True, "pins": {"1": "N2", "2": "GND"}},
        ],
        "sch": {
            "frames": {"1": [60, 120, 1080, 760]},
            "place": {
                "R1": [220, 560, 0],
                "R2": [480, 560, 0],
                "C1": [740, 560, 0],
                "C2": [220, 340, 0],
            },
            "wires": [
                {"net": "N1", "sheet": 1, "points": [[200, 560], [199, 560]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[240, 560], [241, 560]], "label": False},
                {"net": "N1", "sheet": 1, "points": [[460, 560], [459, 560]], "label": False},
                {"net": "N2", "sheet": 1, "points": [[500, 560], [501, 560]], "label": False},
                {"net": "N2", "sheet": 1, "points": [[720, 560], [719, 560]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[760, 560], [761, 560]], "label": False},
                {"net": "N2", "sheet": 1, "points": [[200, 340], [199, 340]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[240, 340], [241, 340]], "label": False},
            ],
            "ports": [
                {"net": "N1", "sheet": 1, "at": [199, 560], "kind": "BI", "direction": [-1, 0]},
                {"net": "GND", "sheet": 1, "at": [241, 560], "kind": "BI", "direction": [1, 0]},
                {"net": "N1", "sheet": 1, "at": [459, 560], "kind": "BI", "direction": [-1, 0]},
                {"net": "N2", "sheet": 1, "at": [501, 560], "kind": "BI", "direction": [1, 0]},
                {"net": "N2", "sheet": 1, "at": [719, 560], "kind": "BI", "direction": [-1, 0]},
                {"net": "GND", "sheet": 1, "at": [761, 560], "kind": "BI", "direction": [1, 0]},
                {"net": "N2", "sheet": 1, "at": [199, 340], "kind": "BI", "direction": [-1, 0]},
                {"net": "GND", "sheet": 1, "at": [241, 340], "kind": "BI", "direction": [1, 0]},
            ],
            "flags": [],
        },
        "board": {"width": 600, "height": 400, "layers": 2},
        "pcb": {"mode": "placed-only", "place": {"R1": [100, 100, 0], "R2": [260, 100, 0], "C1": [420, 100, 0], "C2": [100, 260, 0]}},
    }
    soup_file = tmp_path / "soup.json"
    soup_file.write_text(json.dumps(soup_design, ensure_ascii=False), encoding="utf-8")
    soup_dir = tmp_path / "soup_out"
    res_build = run_eprj3_script("build", ["--design", str(soup_file), "--dir", str(soup_dir), "--allow-lint", "--allow-erc"])
    assert res_build["ok"] is True, res_build
    rep_soup = audit_schematic_canvas(soup_dir, strict_opc=True, strict_visual=True)
    gates = {e["gate"] for e in rep_soup["errors"]}
    assert rep_soup["passed"] is False
    assert rep_soup["delivery_ready"] is False
    assert "G_SCH14_INTRA_SHEET_OPC_SOUP" in gates
    assert "G_SCH15_POWER_RAIL_OPC_ABUSE" in gates
    assert "G_SCH16_GENERIC_PLACEHOLDER_VALUES" in gates
    assert rep_soup["summary"]["total_intra_sheet_opc_soup_hits"] >= 2
    assert rep_soup["summary"]["total_power_rail_opc_abuse_hits"] >= 3
    assert rep_soup["summary"]["total_generic_placeholder_values"] == 4

    # 2) Clean schematic: direct orthogonal wires, native GND flag symbols, real values -> 0 G_SCH14/15/16 errors
    clean_design = {
        "name": "CleanWired",
        "sheetNames": ["01_实线规范正例"],
        "frame": {"paper": "A4", "tightGrid": True, "cleanSchematic": True, "zoneStroke": "SHORT_DASH", "titleBlock": False},
        "blocks": [{"title": "DIVIDER", "sheet": 1, "parts": ["R1", "R2", "C1", "C2"]}],
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0603", "mpn": "RC0603FR-0710KL", "value": "10k", "displayValue": True, "pins": {"1": "VIN", "2": "MID"}},
            {"id": "R2", "symbol": "RES", "footprint": "R0603", "mpn": "RC0603FR-0710KL", "value": "10k", "displayValue": True, "pins": {"1": "MID", "2": "GND"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0603", "mpn": "CL10B104KB8NNNC", "value": "100nF", "displayValue": True, "pins": {"1": "MID", "2": "GND"}},
            {"id": "C2", "symbol": "CAP", "footprint": "C0603", "mpn": "CL10A106KP8NNNC", "value": "10uF", "displayValue": True, "pins": {"1": "VIN", "2": "GND"}},
        ],
        "sch": {
            "frames": {"1": [80, 200, 900, 720]},
            "place": {
                "R1": [320, 520, 0],
                "R2": [520, 520, 0],
                "C1": [520, 380, 0],
                "C2": [320, 380, 0],
            },
            "wires": [
                {"net": "VIN", "sheet": 1, "points": [[240, 520], [300, 520]], "label": False},
                {"net": "VIN", "sheet": 1, "points": [[240, 520], [240, 380], [300, 380]], "label": False},
                {"net": "MID", "sheet": 1, "points": [[340, 520], [420, 520], [500, 520]], "label": False},
                {"net": "MID", "sheet": 1, "points": [[420, 520], [420, 380], [500, 380]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[540, 520], [600, 520], [600, 480]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[540, 380], [600, 380], [600, 340]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[340, 380], [380, 380], [380, 340]], "label": False},
            ],
            "ports": [],
            "flags": [
                {"net": "VIN", "sheet": 1, "at": [240, 520], "kind": "up"},
                {"net": "GND", "sheet": 1, "at": [600, 480], "kind": "down"},
                {"net": "GND", "sheet": 1, "at": [600, 340], "kind": "down"},
                {"net": "GND", "sheet": 1, "at": [380, 340], "kind": "down"},
            ],
        },
        "board": {"width": 600, "height": 400, "layers": 2},
        "pcb": {"mode": "placed-only", "place": {"R1": [100, 100, 0], "R2": [260, 100, 0], "C1": [420, 100, 0], "C2": [100, 260, 0]}},
    }
    clean_file = tmp_path / "clean.json"
    clean_file.write_text(json.dumps(clean_design, ensure_ascii=False), encoding="utf-8")
    clean_dir = tmp_path / "clean_out"
    res_clean = run_eprj3_script("build", ["--design", str(clean_file), "--dir", str(clean_dir), "--allow-lint", "--allow-erc"])
    assert res_clean["ok"] is True, res_clean
    rep_clean = audit_schematic_canvas(clean_dir, strict_opc=True, strict_visual=True)
    clean_gates = {e["gate"] for e in rep_clean["errors"]}
    assert "G_SCH14_INTRA_SHEET_OPC_SOUP" not in clean_gates
    assert "G_SCH15_POWER_RAIL_OPC_ABUSE" not in clean_gates
    assert "G_SCH16_GENERIC_PLACEHOLDER_VALUES" not in clean_gates
    assert rep_clean["summary"]["total_intra_sheet_opc_soup_hits"] == 0
    assert rep_clean["summary"]["total_power_rail_opc_abuse_hits"] == 0
    assert rep_clean["summary"]["total_generic_placeholder_values"] == 0
    assert rep_clean["summary"]["total_blank_or_unstandardized_symbols"] == 0
    assert rep_clean["sheets"][0]["direct_part_links"] >= 2


@NODE
def test_sch_audit_g_sch17_blocks_blank_rects_and_bare_rect_discretes(tmp_path: Path) -> None:
    """G_SCH17 blocks (A) blank unlabeled bare-RECT boxes and (B) 2-pin discretes faked by bare RECT."""
    from agent_eda_flow.sch_engine import audit_schematic_canvas

    # 1) Build a schematic with a 2-pin discrete F1 faked as an inline bare-RECT box (even with visible pin labels!)
    #    and a 4-pin U2 whose SYMBOL pin labels we then forcibly hide to simulate legacy blank-box regression.
    bad_design = {
        "name": "G17BlankTrap",
        "sheetNames": ["01_空框反例"],
        "frame": {"paper": "A4", "tightGrid": True, "cleanSchematic": True, "zoneStroke": "SHORT_DASH", "titleBlock": False},
        "blocks": [{"title": "BAD_BOXES", "sheet": 1, "parts": ["F1", "U2"]}],
        "parts": [
            {
                "id": "F1",
                "symbol": {"name": "PPTC_FAKE", "designator": "F", "pins": ["1:IN", "2:OUT"]},
                "footprint": "R0603",
                "mpn": "BSMD2920",
                "value": "3A",
                "displayValue": True,
                "pins": {"1": "VIN", "2": "VMID"},
            },
            {
                "id": "U2",
                "symbol": {
                    "name": "LDO_FAKE",
                    "designator": "U",
                    "pins": ["1:GND", "2:OUT", "3:IN", "4:TAB"],
                },
                "footprint": {
                    "name": "FP_U2",
                    "designator": "U",
                    "pads": [[1, -20, -10, 12, 12], [2, 20, -10, 12, 12], [3, -20, 10, 12, 12], [4, 20, 10, 12, 12]],
                    "outline": [-30, -25, 30, 25],
                },
                "mpn": "TLV1117",
                "value": "TLV1117",
                "pins": {"1": "GND", "2": "V33", "3": "VMID", "4": "V33"},
            },
        ],
        "sch": {
            "frames": {"1": [80, 180, 900, 620]},
            "place": {"F1": [260, 420, 0], "U2": [520, 420, 0]},
            "wires": [
                {"net": "VIN", "sheet": 1, "points": [[160, 420], [215, 420]], "label": False},
                {"net": "VMID", "sheet": 1, "points": [[305, 420], [420, 420], [420, 430], [475, 430]], "label": False},
                {"net": "GND", "sheet": 1, "points": [[475, 410], [440, 410], [440, 360]], "label": False},
                {"net": "V33", "sheet": 1, "points": [[565, 410], [600, 410], [600, 430], [565, 430]], "label": False},
                {"net": "V33", "sheet": 1, "points": [[600, 430], [600, 470]], "label": False},
            ],
            "flags": [
                {"net": "VIN", "sheet": 1, "at": [160, 420], "kind": "up"},
                {"net": "GND", "sheet": 1, "at": [440, 360], "kind": "down"},
                {"net": "V33", "sheet": 1, "at": [600, 470], "kind": "up"},
            ],
            "ports": [],
        },
        "board": {"width": 600, "height": 400, "layers": 2},
        "pcb": {"mode": "placed-only", "place": {"F1": [150, 150, 0], "U2": [350, 150, 0]}},
    }
    bad_file = save(tmp_path / "g17_bad.json", bad_design)
    # Probe real pin coordinates first so wires attach cleanly
    geo = draw_schematic(bad_file)
    f1_p = {p["num"]: p["sheetAt"] for p in geo["parts"] if p["ref"] == "F1" for p in p["pins"]}
    u2_p = {p["num"]: p["sheetAt"] for p in geo["parts"] if p["ref"] == "U2" for p in p["pins"]}
    bad_design["sch"]["wires"] = [
        {"net": "VIN", "sheet": 1, "points": [[f1_p["1"][0] - 40, f1_p["1"][1]], f1_p["1"]], "label": False},
        {"net": "VMID", "sheet": 1, "points": [f1_p["2"], [u2_p["3"][0] - 40, f1_p["2"][1]], [u2_p["3"][0] - 40, u2_p["3"][1]], u2_p["3"]], "label": False},
        {"net": "GND", "sheet": 1, "points": [u2_p["1"], [u2_p["1"][0] - 20, u2_p["1"][1]], [u2_p["1"][0] - 20, u2_p["1"][1] - 40]], "label": False},
        {"net": "V33", "sheet": 1, "points": [u2_p["2"], [u2_p["2"][0] + 20, u2_p["2"][1]], [u2_p["4"][0] + 20, u2_p["4"][1]], u2_p["4"]], "label": False},
        {"net": "V33", "sheet": 1, "points": [[u2_p["4"][0] + 20, u2_p["4"][1]], [u2_p["4"][0] + 20, u2_p["4"][1] + 40]], "label": False},
    ]
    bad_design["sch"]["flags"] = [
        {"net": "VIN", "sheet": 1, "at": [f1_p["1"][0] - 40, f1_p["1"][1]], "kind": "up"},
        {"net": "GND", "sheet": 1, "at": [u2_p["1"][0] - 20, u2_p["1"][1] - 40], "kind": "down"},
        {"net": "V33", "sheet": 1, "at": [u2_p["4"][0] + 20, u2_p["4"][1] + 40], "kind": "up"},
    ]
    bad_dir = tmp_path / "g17_out"
    res_b = run_eprj3_script("build", ["--design", str(save(bad_file, bad_design)), "--dir", str(bad_dir), "--schematic-only", "--allow-lint"])
    assert res_b["ok"] is True, res_b

    # Before hiding U2 labels: F1 alone is caught by Rule B (2-pin discrete faked by bare RECT), while U2 passes!
    aud1 = audit_schematic_canvas(bad_dir, strict_opc=True, strict_visual=True)
    g17_1 = [e for e in aud1["errors"] if e["gate"] == "G_SCH17_BLANK_OR_UNSTANDARDIZED_SYMBOL"]
    assert aud1["passed"] is False and aud1["delivery_ready"] is False
    assert [e["designator"] for e in g17_1] == ["F1"]
    assert "discrete_2pin_faked_with_bare_rect" in g17_1[0]["reason"]

    # Now hide all Pin Name / Pin Number on U2's SYMBOL doc to simulate legacy blank-box bug -> Rule A catches U2 too!
    esch = next((bad_dir / "sch").rglob("*.esch2"))
    txt = esch.read_text(encoding="utf-8")
    esch.write_text(txt.replace('"valueVisible":true', '"valueVisible":false'), encoding="utf-8")
    aud2 = audit_schematic_canvas(bad_dir, strict_opc=True, strict_visual=True)
    g17_2 = [e for e in aud2["errors"] if e["gate"] == "G_SCH17_BLANK_OR_UNSTANDARDIZED_SYMBOL"]
    assert sorted(e["designator"] for e in g17_2) == ["F1", "U2"]
    assert aud2["summary"]["total_blank_or_unstandardized_symbols"] == 2
    assert any("blank_or_unstandardized_symbols=2" in b for b in aud2["delivery_blockers"])
