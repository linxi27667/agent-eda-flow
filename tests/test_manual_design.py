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
