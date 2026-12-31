"""Wave 7.7 regressions: 100% passive 3D standardization, P26, standalone STRING S4 & P21 white-box anti-sticking."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_bridge import get_vendor_eprj3_root
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbSilkText,
    PcbTrack,
    PcbVia,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.manual_design import _hydrate_passives_for_live
from agent_eda_flow.pcb_audit import (
    audit_part_standardization_p26,
    audit_pcb_file,
    audit_pcb_geometry,
    audit_placement_dfm_p21,
)
from agent_eda_flow.signoff_engine import audit_silkscreen_quality, run_production_signoff


def _comp(
    ref: str,
    fp: str,
    x: float,
    y: float,
    *,
    layer_id: int = 1,
    value: str = "",
    lcsc: str = "",
    mpn: str = "",
    model_3d: str = "36a51122f27c49738f86b3bfa98863e0|0819f05c4eef4c71ace90d822a990e87",
    add_into_bom: bool = True,
    pads: list[PcbPad] | None = None,
    body_hw: float = 20.0,
    body_hh: float = 12.0,
    silk_hw: float = 26.0,
    silk_hh: float = 16.0,
) -> PcbComponent:
    plist = pads if pads is not None else [
        PcbPad("1", "e1", "VCC", layer_id, x - 18.0, y, 20.0, 20.0),
        PcbPad("2", "e2", "GND", layer_id, x + 18.0, y, 20.0, 20.0),
    ]
    return PcbComponent(
        comp_id=f"cid_{ref}",
        designator=ref,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=fp,
        mpn=mpn,
        lcsc=lcsc,
        value=value,
        add_into_bom=add_into_bom,
        model_3d=model_3d,
        pads=plist,
        bbox=(x - silk_hw, y - silk_hh, x + silk_hw, y + silk_hh),
        pad_bbox=(x - 28.0, y - 10.0, x + 28.0, y + 10.0),
        body_bbox=(x - body_hw, y - body_hh, x + body_hw, y + body_hh),
        silk_bbox=(x - silk_hw, y - silk_hh, x + silk_hw, y + silk_hh),
        body_source="L48",
        silk_source="L3_L4",
    )


def _pcb(
    comps: dict[str, PcbComponent],
    *,
    silks: list[PcbSilkText] | None = None,
    tracks: list[PcbTrack] | None = None,
    vias: list[PcbVia] | None = None,
    nets: set[str] | None = None,
) -> ParsedPcb:
    ns = set(nets or {"VCC", "GND"})
    for c in comps.values():
        for p in c.pads:
            if p.net:
                ns.add(p.net)
    return ParsedPcb(
        title="Wave77Test",
        uuid="u_w77",
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 800.0), (0.0, 800.0)],
        board_bbox=(0.0, 0.0, 1000.0, 800.0),
        cutouts=[],
        layers={1: {"layerId": 1}, 2: {"layerId": 2}},
        nets=ns,
        components=comps,
        tracks=tracks or [],
        vias=vias or [],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=silks or [],
    )


def test_passive_3d_js_table_and_offline_build_binding(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node is not None
    vroot = get_vendor_eprj3_root()
    js_probe = (
        f"const P = require({json.dumps(str(vroot / 'scripts' / 'lib' / 'passive-3d.js'))});"
        f"const EN = require({json.dumps(str(vroot / 'scripts' / 'lib' / 'entries.js'))});"
        "const keys = ['C0201','C0402','C0603','C0805','C1206','L0201','L0402','L0603','R0201','R0402','R0603','R0805','R1206'];"
        "const out = {};"
        "for (const k of keys) { out[k] = P.resolvePassive3dModel(k); }"
        "out.alias_fp = P.resolvePassive3dModel('FP_C0402');"
        "out.alias_cap = P.resolvePassive3dModel('CAP-SMD_0603');"
        "out.alias_bare = P.resolvePassive3dModel('0402', { id: 'R12' });"
        "out.led_skip = P.resolvePassive3dModel('LED0603');"
        "out.net_empty = EN.NET_ATTRS('GND')['3D Model'];"
        "console.log(JSON.stringify(out));"
    )
    proc = subprocess.run([node, "-e", js_probe], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    for k in ("C0201", "C0402", "C0603", "C0805", "C1206", "L0201", "L0402", "L0603", "R0201", "R0402", "R0603", "R0805", "R1206"):
        assert data[k] and data[k]["model"] and data[k]["title"] and data[k]["transform"], k
    assert data["alias_fp"]["title"] == "C0402_L1.0-W0.5-H0.5"
    assert data["alias_cap"]["title"] == "C0603_L1.6-W0.8-H0.8"
    assert data["alias_bare"]["title"] == "R0402_L1.0-W0.5-H0.4"
    assert data["led_skip"] is None
    assert data["net_empty"] == ""

    # End-to-end offline build via build.js emits 100% passive 3D models parsed back by eprj3_parser
    design = {
        "name": "w77_offline_3d",
        "board": {"width": 1000, "height": 600},
        "powers": {"VCC": "up", "GND": "down"},
        "parts": [
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "lcsc": "C25744", "value": "10k", "pins": {"1": "VCC", "2": "N1"}},
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "lcsc": "C1525", "value": "100nF", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "C2", "symbol": "CAP", "footprint": "C0603", "lcsc": "C19702", "value": "10uF", "pins": {"1": "N1", "2": "GND"}},
            {"id": "L1", "symbol": "IND", "footprint": "L0402", "value": "100nH", "pins": {"1": "VCC", "2": "N1"}},
            {"id": "L2", "symbol": "IND", "footprint": "L0603", "value": "600R", "pins": {"1": "N1", "2": "GND"}},
            {"id": "R2", "symbol": "RES", "footprint": "R0603", "value": "1k", "pins": {"1": "VCC", "2": "GND"}},
        ],
        "sch": {
            "place": {
                "R1": [200, 300, 0],
                "C1": [320, 300, 0],
                "C2": [440, 300, 0],
                "L1": [560, 300, 0],
                "L2": [680, 300, 0],
                "R2": [800, 300, 0],
            },
            "wires": [
                {"net": "VCC", "sheet": 1, "label": True, "points": [[160, 300], [180, 300]]},
                {"net": "N1", "sheet": 1, "label": True, "points": [[220, 300], [240, 300]]},
                {"net": "VCC", "sheet": 1, "label": True, "points": [[280, 300], [300, 300]]},
                {"net": "GND", "sheet": 1, "label": True, "points": [[340, 300], [360, 300]]},
                {"net": "N1", "sheet": 1, "label": True, "points": [[400, 300], [420, 300]]},
                {"net": "GND", "sheet": 1, "label": True, "points": [[460, 300], [480, 300]]},
                {"net": "VCC", "sheet": 1, "label": True, "points": [[520, 300], [540, 300]]},
                {"net": "N1", "sheet": 1, "label": True, "points": [[580, 300], [600, 300]]},
                {"net": "N1", "sheet": 1, "label": True, "points": [[640, 300], [660, 300]]},
                {"net": "GND", "sheet": 1, "label": True, "points": [[700, 300], [720, 300]]},
                {"net": "VCC", "sheet": 1, "label": True, "points": [[760, 300], [780, 300]]},
                {"net": "GND", "sheet": 1, "label": True, "points": [[820, 300], [840, 300]]},
            ],
        },
        "pcb": {
            "place": {
                "R1": [150, 300, 0],
                "C1": [300, 300, 0],
                "C2": [450, 300, 0],
                "L1": [600, 300, 0],
                "L2": [750, 300, 0],
                "R2": [900, 300, 0],
            },
            "tracks": [],
            "vias": [],
        },
    }
    dfile = tmp_path / "design.json"
    proj = tmp_path / "proj_w77"
    dfile.write_text(json.dumps(design), encoding="utf-8")
    proc_b = subprocess.run(
        [node, str(vroot / "scripts" / "build.js"), "--design", str(dfile), "--dir", str(proj), "--allow-erc", "--allow-lint", "--allow-drc"],
        capture_output=True,
        text=True,
    )
    assert proc_b.returncode == 0, proc_b.stdout + proc_b.stderr
    pcb = parse_pcb_from_docs(load_project_docs(proj))
    assert len(pcb.components) == 6
    for ref in ("R1", "C1", "C2", "L1", "L2", "R2"):
        assert pcb.components[ref].model_3d, f"{ref} missing 3D model!"
    p26 = audit_part_standardization_p26(pcb, strict_3d=True)
    assert p26["summary"]["missing_3d_count"] == 0
    assert p26["summary"]["3d_coverage_pct"] == 100.0
    assert p26["summary"]["error_count"] == 0


def test_hydrate_passives_for_live_upgrades_only_eligible_lcsc_passives() -> None:
    raw = {
        "parts": [
            {"id": "C1", "symbol": "CAP", "footprint": "C0402", "lcsc": "C1525", "value": "100nF", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "R1", "symbol": "RES", "footprint": "R0402", "lcsc": "C99000123", "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "R2", "symbol": "RES", "footprint": "R0402", "lcsc": "C25744", "hydrate": False, "value": "10k", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "L1", "symbol": "IND", "footprint": "L0603", "value": "10uH", "pins": {"1": "VCC", "2": "GND"}},
            {"id": "U1", "ic": "STM32F103C8T6", "lcsc": "C8734", "pins": {"1": "VCC"}},
        ]
    }
    upgraded = _hydrate_passives_for_live(raw)
    assert upgraded == 1
    p_by_id = {p["id"]: p for p in raw["parts"]}
    assert p_by_id["C1"]["ic"] == "100nF" and p_by_id["C1"]["lcsc"] == "C1525"
    assert "symbol" not in p_by_id["C1"] and "footprint" not in p_by_id["C1"]
    assert p_by_id["R1"]["symbol"] == "RES"
    assert p_by_id["R2"]["symbol"] == "RES"
    assert p_by_id["L1"]["symbol"] == "IND"
    assert p_by_id["U1"]["ic"] == "STM32F103C8T6"


def test_p26_strict_3d_bom_fragmentation_and_anon_power_nets(tmp_path: Path, capsys) -> None:
    comps = {
        "C1": _comp("C1", "C0201", 100, 100, value="100nF", model_3d=""),
        "C2": _comp("C2", "C0402", 250, 100, value="0.1uF", model_3d="m1"),
        "C3": _comp("C3", "C0603", 400, 100, value="1uF", model_3d="m1"),
        "C4": _comp("C4", "C0805", 550, 100, value="10uF", model_3d="m1"),
        "L1": _comp(
            "L1",
            "IND-SMD_L2.5-W2.0",
            700,
            100,
            value="2.2uH",
            model_3d="m1",
            pads=[PcbPad("1", "e1", "$1N12", 1, 682, 100, 20, 20), PcbPad("2", "e2", "VOUT", 1, 718, 100, 20, 20)],
        ),
        "TP1": _comp("TP1", "Test-Point-0.5mm", 850, 100, model_3d="", pads=[PcbPad("1", "e1", "GND", 1, 850, 100, 20, 20)]),
        "H1": _comp("H1", "MH-M3", 900, 700, model_3d="", pads=[PcbPad("1", "e1", "GND", 12, 900, 700, 200, 200, hole_d=126)]),
    }
    tracks = [
        PcbTrack("t1", "$2N77", 1, 100, 300, 300, 300, 20.0),  # wide power anon net
        PcbTrack("t2", "$1N99", 1, 100, 400, 200, 400, 5.0),   # narrow signal anon net (should NOT warn)
    ]
    pcb = _pcb(comps, tracks=tracks, nets={"VCC", "GND", "$1N12", "$2N77", "$1N99", "VOUT"})

    warn_rep = audit_pcb_geometry(pcb, strict_3d=False)
    p26_w = warn_rep["summary"]["part_standardization_p26"]
    assert p26_w["total_fitted"] == 5 and p26_w["missing_3d_count"] == 1
    assert p26_w["missing_3d_items"][0]["ref"] == "C1"
    assert "C" in p26_w["fragmented_categories"]
    assert any(it["category"] == "C" and it["value"] == "100nF" for it in p26_w["split_common_values"])
    anon_names = {r["net"] for r in p26_w["anonymous_power_or_switch_nets"]}
    assert "$1N12" in anon_names and "$2N77" in anon_names and "$1N99" not in anon_names
    assert not any(f["gate"] == "P26_PART_STANDARDIZATION_AND_3D" and f["severity"] == "error" for f in warn_rep["findings"])

    err_rep = audit_pcb_geometry(pcb, strict_3d=True)
    assert any(f["gate"] == "P26_PART_STANDARDIZATION_AND_3D" and f["severity"] == "error" for f in err_rep["findings"])
    assert err_rep["passed"] is False

    # Verify CLI `--strict-3d` on a real built .eprj3 with stripped 3D model
    design = {
        "name": "w77_cli_3d",
        "board": {"width": 1000, "height": 600},
        "powers": {"VCC": "up", "GND": "down"},
        "parts": [
            {"id": "U1", "symbol": {"name": "MY_MOD", "designator": "U", "pitch": 10, "pins": ["1:VCC", "2:GND"]}, "footprint": {"name": "CUSTOM_MOD", "pads": [[1, -40, 0, 20, 20], [2, 40, 0, 20, 20]]}, "pins": {"1": "VCC", "2": "GND"}}
        ],
        "sch": {
            "place": {"U1": [300, 300, 0]},
            "wires": [
                {"net": "VCC", "sheet": 1, "label": True, "points": [[260, 300], [280, 300]]},
                {"net": "GND", "sheet": 1, "label": True, "points": [[320, 300], [340, 300]]},
            ],
        },
        "pcb": {"place": {"U1": [400, 300, 0]}, "tracks": [], "vias": []},
    }
    dfile = tmp_path / "d_cli.json"
    proj = tmp_path / "proj_cli"
    dfile.write_text(json.dumps(design), encoding="utf-8")
    subprocess.run(
        [shutil.which("node"), str(get_vendor_eprj3_root() / "scripts" / "build.js"), "--design", str(dfile), "--dir", str(proj), "--allow-erc", "--allow-lint", "--allow-drc"],
        check=True,
        capture_output=True,
    )
    assert audit_pcb_file(proj, strict_3d=True)["passed"] is False
    rc = cli_main(["pcb-audit", "--path", str(proj), "--strict-3d", "--json"])
    assert rc == 1
    out_j = json.loads(capsys.readouterr().out)
    assert out_j["summary"]["part_standardization_p26"]["missing_3d_count"] == 1


def test_s4_standalone_string_collisions_and_legend_exemption() -> None:
    comps = {
        "U1": _comp("U1", "QFN-16", 300, 300, body_hw=60, body_hh=60, silk_hw=70, silk_hh=70, pads=[
            PcbPad("1", "e1", "VCC", 1, 240, 300, 20, 20),
            PcbPad("2", "e2", "GND", 1, 360, 300, 20, 20),
        ]),
        "R1": _comp("R1", "R0402", 700, 300),
    }
    silks = [
        # Functional label directly on U1.1 pad!
        PcbSilkText("s1", 3, 240, 300, "24V IN", 40.0, 0.0, False),
        # Functional label hitting via ring at (500, 500)
        PcbSilkText("s2", 3, 500, 500, "USB-C1 PD", 40.0, 0.0, False),
        # Overlapping pair of standalone strings at (700, 500)
        PcbSilkText("s3", 3, 700, 500, "4V 4G", 40.0, 0.0, False),
        PcbSilkText("s4", 3, 705, 500, "NFC 13.56M", 40.0, 0.0, False),
        # Functional label colliding with R1 designator at (700, 350)
        PcbSilkText("s5", 3, 700, 350, "R1", 30.0, 0.0, False),
        PcbSilkText("s6", 3, 702, 350, "5V BUCK", 35.0, 0.0, False),
        # Board-outside legend and JLC placeholder MUST be exempted!
        PcbSilkText("s7", 3, -200, 300, "BOARD LEGEND NOTE", 50.0, 0.0, False),
        PcbSilkText("s8", 3, 240, 300, "JLCJLCJLCJLC", 40.0, 0.0, False),
    ]
    vias = [PcbVia("v1", "GND", 500, 500, 12.0, 24.0)]
    pcb = _pcb(comps, silks=silks, vias=vias)

    p21 = audit_placement_dfm_p21(pcb)
    sc = p21["summary"]["silk_collision"]
    assert sc["silk_text_overlap_count"] == 0  # designator-only field preserved!
    assert sc["silk_text_over_other_body_count"] == 0
    assert sc["outside_board_legends"] == 1
    assert sc["string_over_pad_count"] == 1
    assert sc["string_over_pad"][0]["text"] == "24V IN"
    assert sc["string_over_via_count"] >= 1
    assert sc["string_over_silk_count"] >= 2
    assert sc["string_over_body_count"] >= 1
    assert any(item == "P21:silk_string_over_pad(1)" and sev == "error" for sev, item, *_ in p21["findings"])

    sq = audit_silkscreen_quality(pcb)
    assert sq["checked_designators"] == 1
    assert sq["checked_strings"] == 5
    assert sq["outside_board_legends"] == 1
    assert len(sq["string_over_pad"]) == 1 and sq["string_over_pad"][0]["text"] == "24V IN"
    assert len(sq["string_over_via"]) >= 1
    assert len(sq["string_over_silk"]) >= 2
    assert len(sq["string_over_body"]) >= 1

    so = run_production_signoff(pcb)
    assert any(f["gate"] == "S4_SILK_STRING_OVER_PAD" and f["severity"] == "error" for f in so["findings"])
    assert so["silkscreen_metrics"]["checked"] == 1
    assert so["silkscreen_metrics"]["checked_strings"] == 5
    assert so["silkscreen_metrics"]["string_over_pad"] == 1


def test_p21_whitebox_anti_sticking_tiers() -> None:
    # Touch overlap (0.5 mil inside silk_bbox) & sticking (1.0 mil gap) vs clean (3.0 mil gap)
    r_a = _comp("R1", "R0402", 100.0, 200.0, body_hw=20, body_hh=12, silk_hw=26, silk_hh=16)
    r_touch = _comp("R2", "R0402", 151.0, 200.0, body_hw=20, body_hh=12, silk_hw=26, silk_hh=16)  # gap = -1.0 mil
    r_stick = _comp("R3", "R0402", 204.0, 200.0, body_hw=20, body_hh=12, silk_hw=26, silk_hh=16)  # R2..R3 gap = 1.0 mil
    r_clean = _comp("R4", "R0402", 259.0, 200.0, body_hw=20, body_hh=12, silk_hw=26, silk_hh=16)  # R3..R4 gap = 3.0 mil
    p21 = audit_placement_dfm_p21(_pcb({"R1": r_a, "R2": r_touch, "R3": r_stick, "R4": r_clean}))
    sco = p21["summary"]["silk_courtyard_overlap"]
    assert sco["error_count"] == 0
    assert sco["warning_count"] == 0
    assert sco["touch_overlap_count"] == 1
    assert sco["touch_overlaps"][0]["refs"] == ["R1", "R2"]
    assert sco["sticking_count"] == 1
    assert sco["sticking_pairs"][0]["refs"] == ["R2", "R3"]
    gates = {item.split("(")[0] for _sev, item, *_ in p21["findings"]}
    assert "P21:silk_whitebox_overlap" in gates
    assert "P21:silk_whitebox_sticking" in gates
