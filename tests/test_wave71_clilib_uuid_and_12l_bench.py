"""Wave 7.1 regression tests:

1. P0 root fix for same-MPN multi-vendor silent wrong-package hijacking in
   `vendor/easyeda-eprj3/scripts/lib/cli-lib.js`, `build.js`, and
   `src/agent_eda_flow/eda_client_bridge.py`.
2. 12-layer high-density BGA / LPDDR5 / PCIe3 base fixes discovered during
   real EasyEDA Pro V4.1.128 stress testing:
   - `ELLIPSE` / `OVAL` round BGA pad parsing (`eprj3_parser.py`) & circular
     pad clearance math (`pcb_ruler.py` + `vendor/easyeda-eprj3/scripts/lib/drc.js`);
   - Anisotropic rectangular BGA pitch estimation (e.g. LPDDR5 0.80 x 0.50 mm);
   - Coupled-serpentine GND return via anchoring to original centerline +
     `generated_via_track` self-collision verification;
   - Differential pair phase-compensation fallback to longest straight trunk.
"""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

from agent_eda_flow.eda_client_bridge import (
    _build_syslib_geo_cache_entry,
    convert_resolved_syslib_to_verified_device,
    load_syslib_geo_cache,
    save_syslib_geo_cache_entry,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_ruler import (
    _estimate_axis_pitches,
    compute_bga_fanout,
    compute_diff_pair,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "easyeda-eprj3"


def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _make_bga_pcb(
    ref: str,
    *,
    rows: int,
    cols: int,
    pitch_x_mil: float,
    pitch_y_mil: float,
    pad_d_mil: float,
    pad_shape: str = "ELLIPSE",
    cx: float = 1000.0,
    cy: float = 1000.0,
) -> ParsedPcb:
    pads: list[PcbPad] = []
    half_x = (cols - 1) * pitch_x_mil * 0.5
    half_y = (rows - 1) * pitch_y_mil * 0.5
    idx = 0
    for r in range(rows):
        for c in range(cols):
            idx += 1
            px = round(cx - half_x + c * pitch_x_mil, 3)
            py = round(cy + half_y - r * pitch_y_mil, 3)
            net = "GND" if (r + c) % 3 == 0 else f"SIG_{r}_{c}"
            pads.append(
                PcbPad(
                    num=f"{chr(65 + r)}{c + 1}",
                    elem_id=f"p{idx}",
                    net=net,
                    layer_id=1,
                    x=px,
                    y=py,
                    width=pad_d_mil,
                    height=pad_d_mil,
                    pad_local_w=pad_d_mil,
                    pad_local_h=pad_d_mil,
                    pad_shape=pad_shape,
                )
            )
    comp = PcbComponent(
        comp_id="c1",
        designator=ref,
        layer_id=1,
        x=cx,
        y=cy,
        angle=0.0,
        footprint_name=f"BGA_{rows}X{cols}",
        pads=pads,
        bbox=(
            cx - half_x - pad_d_mil,
            cy - half_y - pad_d_mil,
            cx + half_x + pad_d_mil,
            cy + half_y + pad_d_mil,
        ),
    )
    layers = {lid: {"layerName": f"L{lid}"} for lid in (1, 2, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24)}
    return ParsedPcb(
        title="PCB1",
        uuid="u1",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers=layers,
        nets={p.net for p in pads},
        components={ref: comp},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


# ---------------------------------------------------------------------------
# 1. Task 1: Same-MPN multi-vendor UUID & LCSC identity guard
# ---------------------------------------------------------------------------


def test_convert_resolved_syslib_preserves_canonical_device_name() -> None:
    """Canonical EasyEDA deviceName (e.g. '2SK3018_C194460') must not be collapsed to generic MPN."""
    raw_device = {
        "name": "2SK3018_C194460",
        "uuid": "ff8d88baef56442c8ae35641ac727d1f",
        "libraryUuid": "0819f05c4eef4c71ace90d822a990e87",
        "supplierId": "C194460",
        "otherProperty": {
            "Manufacturer Part": "2SK3018",
            "Supplier Part": "C194460",
            "Supplier Footprint": "SOT-323-3_L2.0-W1.3-P1.30-LS2.1-BR",
        },
        "symbol": {
            "uuid": "11111111111111111111111111111111",
            "pins": [
                {"num": "1", "name": "G", "x": -20, "y": 0, "rot": 180},
                {"num": "2", "name": "S", "x": 20, "y": -10, "rot": 0},
                {"num": "3", "name": "D", "x": 20, "y": 10, "rot": 0},
            ],
            "bodyBBox": {"minX": -20, "minY": -10, "maxX": 20, "maxY": 10},
        },
        "footprint": {
            "title": "SOT-323-3_L2.0-W1.3-P1.30-LS2.1-BR",
            "pads": [
                {"num": "1", "x": -25.6, "y": -35.4, "w": 23.6, "h": 31.5, "layer": 1, "shape": "RECT"},
                {"num": "2", "x": 25.6, "y": -35.4, "w": 23.6, "h": 31.5, "layer": 1, "shape": "RECT"},
                {"num": "3", "x": 0.0, "y": 35.4, "w": 23.6, "h": 31.5, "layer": 1, "shape": "RECT"},
            ],
            "bbox": {"x1": -40, "y1": -52, "x2": 40, "y2": 52},
        },
    }
    dev = convert_resolved_syslib_to_verified_device(raw_device)
    assert dev is not None
    assert dev["mpn"] == "2SK3018"
    assert dev["deviceName"] == "2SK3018_C194460"
    assert dev["lcsc"] == "C194460"
    assert dev["uuid"] == "ff8d88baef56442c8ae35641ac727d1f"
    assert "2SK3018" in dev["aliases"]
    assert "2SK3018_C194460" in dev["aliases"]


def test_save_syslib_geo_cache_entry_writes_canonical_name_and_dual_keys(tmp_path: Path) -> None:
    """Geo-cache must record canonical `deviceName` as `name` and index both canonical & MPN keys."""
    dev = {
        "mpn": "1N5819WS",
        "deviceName": "1N5819WS_C191023",
        "lcsc": "C191023",
        "uuid": "f6ddb4d1896c48fb93741cc428d25950",
        "libraryUuid": "0819f05c4eef4c71ace90d822a990e87",
        "footprintName": "SOD-323_L1.8-W1.3-LS2.5-RD",
        "symbol": {
            "uuid": "22222222222222222222222222222222",
            "pins": [
                {"num": "1", "name": "K", "x": -20, "y": 0, "rot": 180},
                {"num": "2", "name": "A", "x": 20, "y": 0, "rot": 0},
            ],
            "bodyBBox": {"minX": -20, "minY": -10, "maxX": 20, "maxY": 10},
        },
        "footprint": {
            "title": "SOD-323_L1.8-W1.3-LS2.5-RD",
            "pads": [
                {"num": "1", "x": -45.0, "y": 0.0, "w": 32.0, "h": 30.0, "layer": 1, "shape": "RECT"},
                {"num": "2", "x": 45.0, "y": 0.0, "w": 32.0, "h": 30.0, "layer": 1, "shape": "RECT"},
            ],
            "bbox": {"x1": -62, "y1": -16, "x2": 62, "y2": 16},
        },
    }
    entry = _build_syslib_geo_cache_entry(dev)
    assert entry["name"] == "1N5819WS_C191023"
    assert entry["deviceName"] == "1N5819WS_C191023"
    assert entry["mpn"] == "1N5819WS"
    assert entry["supplierId"] == "C191023"

    cache_file = tmp_path / "syslib-geo-cache.json"
    written = save_syslib_geo_cache_entry(dev, geo_cache_path=cache_file)
    assert written == cache_file
    loaded = load_syslib_geo_cache(cache_file)
    k_canon = json.dumps(["C191023", "1N5819WS_C191023", ""], separators=(",", ":"))
    k_mpn = json.dumps(["C191023", "1N5819WS", ""], separators=(",", ":"))
    assert k_canon in loaded
    assert k_mpn in loaded
    assert loaded[k_mpn]["name"] == "1N5819WS_C191023"
    assert loaded[k_mpn]["uuid"] == "f6ddb4d1896c48fb93741cc428d25950"


def test_cli_lib_identity_and_cache_guards_via_node() -> None:
    """Exercise `cli-lib.js` exported UUID/LCSC identity guards and cache validation directly in Node."""
    cli_lib_js = (VENDOR_ROOT / "scripts" / "lib" / "cli-lib.js").as_posix()
    script = f"""
const assert = require('assert');
const cli = require({json.dumps(cli_lib_js)});

const pl = {{
  part: {{
    id: 'Q31',
    lcsc: 'C194460',
    libraryRef: {{ name: '2SK3018', lcsc: 'C194460', deviceUuid: 'ff8d88baef56442c8ae35641ac727d1f' }},
    libraryEntry: {{
      name: '2SK3018_C194460',
      uuid: 'ff8d88baef56442c8ae35641ac727d1f',
      libraryUuid: '0819f05c4eef4c71ace90d822a990e87',
      supplierId: 'C194460',
      footprintName: 'SOT-323-3_L2.0-W1.3-P1.30-LS2.1-BR',
    }},
  }},
  x: 100,
  y: 200,
  rotation: 0,
}};
const e1 = cli.buildLibrarySchEntry(pl, 'P1', 'Schematic1');
assert.strictEqual(e1.deviceUuid, 'ff8d88baef56442c8ae35641ac727d1f');
assert.strictEqual(e1.lcsc, 'C194460');
assert.strictEqual(e1.deviceName, '2SK3018_C194460');
assert.strictEqual(e1.footprintName, 'SOT-323-3_L2.0-W1.3-P1.30-LS2.1-BR');

const okCheck = cli.checkPlacedDeviceIdentity({{
  wantLcsc: 'C194460',
  gotProperties: {{ 'Supplier Part': 'C194460' }},
}});
assert.strictEqual(okCheck.ok, true);

const hijackCheck = cli.checkPlacedDeviceIdentity({{
  wantLcsc: 'C194460',
  gotProperties: {{ 'Supplier Part': 'C727148' }},
}});
assert.strictEqual(hijackCheck.ok, false);
assert.ok(hijackCheck.reason.includes('C194460') && hijackCheck.reason.includes('C727148'));

const missingLcscCheck = cli.checkPlacedDeviceIdentity({{
  wantLcsc: 'C191023',
  gotProperties: {{}},
}});
assert.strictEqual(missingLcscCheck.ok, false);

const sampleEntry = {{
  uuid: 'ff8d88baef56442c8ae35641ac727d1f',
  supplierId: 'C194460',
  symbol: {{
    bodyBBox: {{ minX: -20, minY: -10, maxX: 20, maxY: 10 }},
    pins: [{{ num: '1', x: -20, y: 0 }}],
  }},
  footprint: {{ pads: [{{ num: '1', x: 0, y: 0 }}] }},
}};
assert.strictEqual(cli.isValidGeoCacheEntry(sampleEntry, {{ lcsc: 'C194460', deviceUuid: 'ff8d88baef56442c8ae35641ac727d1f' }}), true);
assert.strictEqual(cli.isValidGeoCacheEntry(sampleEntry, {{ lcsc: 'C727148' }}), false);
assert.strictEqual(cli.isValidGeoCacheEntry(sampleEntry, {{ deviceUuid: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' }}), false);
console.log('NODE_CLI_LIB_GUARDS_OK');
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "NODE_CLI_LIB_GUARDS_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 2. Task 2: 12-layer BGA / LPDDR5 / PCIe3 base fixes
# ---------------------------------------------------------------------------


def test_bga_fanout_065mm_round_ellipse_pads_zero_collisions() -> None:
    """0.65 mm round-pad BGA (11.81 mil ELLIPSE pads) with 14/8 mil vias must fan out cleanly with 0 collisions."""
    pcb = _make_bga_pcb(
        "U1",
        rows=6,
        cols=6,
        pitch_x_mil=25.59,
        pitch_y_mil=25.59,
        pad_d_mil=11.81,
        pad_shape="ELLIPSE",
    )
    res = compute_bga_fanout(
        {
            "ref": "U1",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "dogbone_width_mil": 4.0,
            "clearance_mil": 4.0,
            "strategy": "4quad",
        },
        pcb=pcb,
    )
    assert len(res["vias"]) == 36
    assert len(res["tracks"]) == 36
    assert res["collisions"] == []


def test_bga_fanout_anisotropic_lpddr5_080x050mm_pitch_zero_collisions() -> None:
    """Anisotropic rectangular LPDDR5 FBGA (0.80 x 0.50 mm) must detect pitch_x != pitch_y and fan out with 0 collisions."""
    pcb = _make_bga_pcb(
        "U2",
        rows=6,
        cols=4,
        pitch_x_mil=31.50,
        pitch_y_mil=19.685,
        pad_d_mil=11.02,
        pad_shape="ELLIPSE",
        cx=2200.0,
        cy=1500.0,
    )
    px, py = _estimate_axis_pitches([(p.x, p.y) for p in pcb.components["U2"].pads], 25.59)
    assert abs(px - 31.50) < 0.05
    assert abs(py - 19.685) < 0.05

    res = compute_bga_fanout(
        {
            "ref": "U2",
            "via_od_mil": 14.0,
            "via_drill_mil": 8.0,
            "dogbone_width_mil": 4.0,
            "clearance_mil": 4.0,
            "strategy": "4quad",
        },
        pcb=pcb,
    )
    assert len(res["vias"]) == 24
    assert len(res["tracks"]) == 24
    assert res["collisions"] == []


def test_diff_pair_return_vias_anchor_to_centerline_not_serpentine() -> None:
    """Return vias at bends must anchor to original centerline and clear all generated coupled-serpentine tracks."""
    pcb = _make_bga_pcb("U1", rows=2, cols=2, pitch_x_mil=40.0, pitch_y_mil=40.0, pad_d_mil=12.0, cx=200.0, cy=200.0)
    res = compute_diff_pair(
        {
            "p_net": "LPDDR5_CK_P",
            "n_net": "LPDDR5_CK_N",
            "layer_id": 16,
            "centerline": [[400.0, 1000.0], [1800.0, 1000.0], [2000.0, 1200.0]],
            "width_mil": 4.0,
            "gap_mil": 4.6,
            "target_length_mil": 1920.0,
            "clearance_mil": 4.0,
            "return_vias": {
                "net": "GND",
                "at": ["start", 1, "end"],
                "offset_mil": 30.0,
                "od_mil": 14.0,
                "drill_mil": 8.0,
            },
        },
        pcb=pcb,
    )
    assert res["collisions"] == []
    assert len(res["vias"]) >= 4
    assert res["skew_mil"] <= 3.0
    avg_len = 0.5 * (res["p_len_mil"] + res["n_len_mil"])
    assert abs(avg_len - 1920.0) <= 5.0

    # Also verify dead-band immunity when `extra_mil / n_waves` would previously fall between
    # trapezoid max and trombone min under default meander_amplitude_mil
    res_hi = compute_diff_pair(
        {
            "p_net": "LPDDR5_CK_P",
            "n_net": "LPDDR5_CK_N",
            "layer_id": 16,
            "centerline": [[400.0, 1000.0], [1800.0, 1000.0], [2000.0, 1200.0]],
            "width_mil": 4.0,
            "gap_mil": 4.6,
            "target_length_mil": 2100.0,
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res_hi["collisions"] == []
    assert res_hi["skew_mil"] <= 3.0
    assert abs(0.5 * (res_hi["p_len_mil"] + res_hi["n_len_mil"]) - 2100.0) <= 5.0

    for via in res["vias"]:
        vx, vy = float(via["pos_mil"][0]), float(via["pos_mil"][1])
        vr = float(via["od_mil"]) * 0.5
        for tr in res["tracks"]:
            pts = tr["points_mil"]
            tw = float(tr["width_mil"]) * 0.5
            for i in range(len(pts) - 1):
                d = _pt_seg_dist(vx, vy, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1])
                edge_gap = d - vr - tw
                assert edge_gap >= 4.0 - 1e-3, f"Return via at ({vx},{vy}) too close to {tr['net']}: gap={edge_gap:.2f} mil"


def test_diff_pair_phase_comp_falls_back_to_longest_trunk_segment() -> None:
    """When `meander_segment_idx` hits a short stub after serpentine, phase compensation must use the longest straight trunk."""
    pcb = _make_bga_pcb("U1", rows=2, cols=2, pitch_x_mil=40.0, pitch_y_mil=40.0, pad_d_mil=12.0, cx=200.0, cy=200.0)
    res = compute_diff_pair(
        {
            "p_net": "PCIE3_TX0_P",
            "n_net": "PCIE3_TX0_N",
            "layer_id": 21,
            "centerline": [[500.0, 800.0], [1800.0, 800.0], [1840.0, 840.0]],
            "start_p": [500.0, 816.0],
            "start_n": [500.0, 794.0],
            "end_p": [1840.0, 848.0],
            "end_n": [1840.0, 832.0],
            "width_mil": 4.3,
            "gap_mil": 7.0,
            "target_length_mil": 1550.0,
            "meander_segment_idx": 1,
            "clearance_mil": 4.0,
        },
        pcb=pcb,
    )
    assert res["skew_mil"] <= 3.0
    assert res["collisions"] == []


def test_eprj3_ellipse_pad_roundtrip_and_drc_round_bga_clearance(tmp_path: Path) -> None:
    """`eprj3.js` ELLIPSE SMD pads must round-trip into `PcbPad.pad_shape == 'ELLIPSE'` and pass `drc.js` exact circle clearance."""
    build_js = VENDOR_ROOT / "scripts" / "build.js"
    drc_js = (VENDOR_ROOT / "scripts" / "lib" / "drc.js").as_posix()
    proj_dir = tmp_path / "ellipse_bga_proj"
    design_path = tmp_path / "ellipse_bga_design.json"

    pitch = 25.59  # 0.65 mm
    half = round(pitch / 2.0, 3)
    design = {
        "name": "ellipse_bga_test",
        "board": {"width": 1000, "height": 1000},
        "parts": [
            {
                "id": "U1",
                "name": "BGA4_TEST",
                "value": "BGA4",
                "symbol": {
                    "name": "BGA4_SYM",
                    "designator": "U",
                    "pins": ["A1:N1", "A2:N2", "B1:N3", "B2:N4"],
                },
                "footprint": {
                    "name": "BGA_065_ELLIPSE",
                    "designator": "U",
                    "pads": [
                        {"num": "A1", "x": -half, "y": half, "w": 11.81, "h": 11.81, "shape": "ELLIPSE"},
                        {"num": "A2", "x": half, "y": half, "w": 11.81, "h": 11.81, "shape": "ELLIPSE"},
                        {"num": "B1", "x": -half, "y": -half, "w": 11.81, "h": 11.81, "shape": "ELLIPSE"},
                        {"num": "B2", "x": half, "y": -half, "w": 11.81, "h": 11.81, "shape": "ELLIPSE"},
                    ],
                    "outline": [-30, -30, 30, 30],
                },
                "pins": {"A1": "N1", "A2": "N2", "B1": "N3", "B2": "N4"},
            }
        ],
        "sch": {
            "sheet": "A4",
            "place": {"U1": [400, 400, 0]},
            "wires": [
                {"net": "N1", "points": [[370, 395], [330, 395]]},
                {"net": "N3", "points": [[370, 405], [330, 405]]},
                {"net": "N2", "points": [[430, 395], [470, 395]]},
                {"net": "N4", "points": [[430, 405], [470, 405]]},
            ],
        },
        "pcb": {
            "place": {"U1": [500, 500, 0]},
            "rules": {
                "clearance": 4.0,
                "minTrack": 3.5,
                "minViaOd": 14.0,
                "minViaDrill": 8.0,
                "minAnnular": 3.0,
            },
            "vias": [{"at": [500, 500], "diameter": 14, "drill": 8, "net": "N1"}],
            "tracks": [{"net": "N1", "layer": 1, "width": 4.0, "points": [[500 - half, 500 + half], [500, 500]]}],
        },
    }
    design_path.write_text(json.dumps(design), encoding="utf-8")

    proc_b = subprocess.run(
        ["node", str(build_js), "--design", str(design_path), "--dir", str(proj_dir), "--allow-erc", "--allow-drc"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_b.returncode == 0, f"build.js failed:\nSTDOUT:\n{proc_b.stdout}\nSTDERR:\n{proc_b.stderr}"

    pcb_file = (proj_dir / "pcb" / "PCB1.epcb2").as_posix()
    drc_script = f"""
const drc = require({json.dumps(drc_js)});
const res4 = drc.runDrc({json.dumps(pcb_file)}, {{
  rules: {{
    clearance: 4.0,
    minTrack: 3.5,
    minViaOd: 14.0,
    minViaDrill: 8.0,
    minAnnular: 3.0,
  }},
}});
const res10 = drc.runDrc({json.dumps(pcb_file)}, {{ rules: {{ clearance: 10.0 }} }});
console.log(JSON.stringify({{ res4: res4.findings, res10: res10.findings }}));
"""
    proc_d = subprocess.run(["node", "-e", drc_script], capture_output=True, text=True, check=False)
    assert proc_d.returncode == 0, f"drc.js failed:\nSTDOUT:\n{proc_d.stdout}\nSTDERR:\n{proc_d.stderr}"
    drc_out = json.loads(proc_d.stdout.strip().splitlines()[-1])
    d001_errors = [f for f in drc_out["res4"] if f.get("code") == "D001" and f.get("level") == "error"]
    assert d001_errors == [], f"Unexpected D001 clearance errors on 0.65mm round BGA: {d001_errors}"
    d001_10 = [f for f in drc_out["res10"] if f.get("code") == "D001"]
    assert len(d001_10) == 3
    assert all(abs(float(f["gapMil"]) - 5.19) < 0.05 for f in d001_10)

    docs = load_project_docs(proj_dir)
    pcb = parse_pcb_from_docs(docs)
    assert "U1" in pcb.components
    assert len(pcb.components["U1"].pads) == 4
    assert all(p.pad_shape == "ELLIPSE" for p in pcb.components["U1"].pads)
    gap_mil = math.hypot(25.59 / 2.0, 25.59 / 2.0) - 11.81 / 2.0 - 7.0
    assert gap_mil > 5.0
