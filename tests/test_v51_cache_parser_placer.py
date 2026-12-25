"""v5.1 Track 2 regression tests: SYS_LIB geo-cache poisoning guard & Windows atomic retry,
POURED left-quadrant unit scaling, 10L/12L BoardPlan symbolic layers & fiducial validation,
keepout exclusions & deduplication, 0.50mm crystal pre-route width, layout grade normalization,
and LCSC standard_parts.json catalog parity.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_eda_flow import eda_client_bridge
from agent_eda_flow.board_plan import (
    Fabrication,
    Source,
    load_board_plan,
)
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_container_text,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_placer import (
    normalize_layout_score_grade,
    run_keepout_gen_file,
    synthesize_an2867_crystal_tracks,
    synthesize_emc_keepouts_and_slots,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _mk_comp(
    des: str,
    mpn: str,
    x: float,
    y: float,
    pads_spec: list[tuple[str, float, float, str, float, float, float]],
    *,
    footprint_name: str = "",
    value: str = "",
    layer_id: int = 1,
    half_box: tuple[float, float] = (30.0, 30.0),
) -> PcbComponent:
    pads = [
        PcbPad(pn, f"{des}_{pn}", net, 12 if hd > 0.1 else layer_id, x + dx, y + dy, pw, ph, hole_d=hd)
        for pn, dx, dy, net, pw, ph, hd in pads_spec
    ]
    if pads:
        xs = [p.x - p.width / 2.0 for p in pads] + [p.x + p.width / 2.0 for p in pads]
        ys = [p.y - p.height / 2.0 for p in pads] + [p.y + p.height / 2.0 for p in pads]
        bbox = (min(xs), min(ys), max(xs), max(ys))
    else:
        bbox = (x - half_box[0], y - half_box[1], x + half_box[0], y + half_box[1])
    return PcbComponent(
        comp_id=f"c_{des}",
        designator=des,
        layer_id=layer_id,
        x=x,
        y=y,
        angle=0.0,
        footprint_name=footprint_name or mpn,
        mpn=mpn,
        lcsc="",
        value=value or mpn,
        add_into_bom=True,
        pads=pads,
        bbox=bbox,
    )


# ---------------------------------------------------------------------------
# A. P0-1: SYS_LIB Geo-Cache Poisoning Guard & Windows Atomic Retry
# ---------------------------------------------------------------------------


def test_p0_1_geo_cache_refuses_pinout_only_and_accepts_full_geometry(tmp_path: Path, monkeypatch) -> None:
    geo_path = tmp_path / "agent-eda-syslib-geo-cache-v1.json"

    # 1. Pinout-only device (no bodyBBox/fullBBox, no pin x/y) MUST be refused
    pinout_only = {
        "lcsc": "C21264502",
        "mpn": "K230",
        "pins": [
            {"num": "A1", "name": "VDD", "side": "left"},
            {"num": "A2", "name": "GND", "side": "left"},
        ],
    }
    assert eda_client_bridge.save_syslib_geo_cache_entry(pinout_only, geo_cache_path=geo_path) is None
    assert not geo_path.exists()

    # 2. Has valid bodyBBox, but one pin lacks finite numeric x/y (None, "", NaN, bool) -> refused
    for bad_coord in (None, "", "10", float("nan"), float("inf"), True):
        bad_pin_dev = {
            "lcsc": "C12345",
            "mpn": "TEST_IC",
            "symbol": {
                "bodyBBox": {"minX": -100, "minY": -100, "maxX": 100, "maxY": 100},
                "pins": [
                    {"pinNumber": "1", "pinName": "VCC", "x": -120.0, "y": 20.0},
                    {"pinNumber": "2", "pinName": "GND", "x": bad_coord, "y": -20.0},
                ],
            },
        }
        assert eda_client_bridge.save_syslib_geo_cache_entry(bad_pin_dev, geo_cache_path=geo_path) is None
        assert not geo_path.exists()

    # 3. Valid numeric bodyBBox + finite numeric pin x/y -> accepted and persisted
    valid_dev = {
        "lcsc": "C12345",
        "mpn": "TEST_IC",
        "symbol": {
            "bodyBBox": {"minX": -100.0, "minY": -80.0, "maxX": 100.0, "maxY": 80.0},
            "pins": [
                {"pinNumber": "1", "pinName": "VCC", "x": -120.0, "y": 20.0},
                {"pinNumber": "2", "pinName": "GND", "x": -120.0, "y": -20.0},
            ],
        },
    }
    written = eda_client_bridge.save_syslib_geo_cache_entry(valid_dev, geo_cache_path=geo_path)
    assert written == geo_path.resolve()
    data = json.loads(geo_path.read_text(encoding="utf-8"))
    ck = json.dumps(["C12345", "TEST_IC", ""], separators=(",", ":"))
    assert ck in data
    assert data[ck]["symbol"]["bodyBBox"]["minX"] == -100.0
    assert data[ck]["symbol"]["pins"][0]["x"] == -120.0
    assert data[ck]["symbol"]["pins"][1]["y"] == -20.0

    # 4. Subsequent pinout-only attempt for the SAME part MUST NOT overwrite the valid cached entry
    poisoned_same = {
        "lcsc": "C12345",
        "mpn": "TEST_IC",
        "symbol": {"bbox": None, "pins": [{"pinNumber": "1", "pinName": "VCC"}]},
    }
    assert eda_client_bridge.save_syslib_geo_cache_entry(poisoned_same, geo_cache_path=geo_path) is None
    data_after = json.loads(geo_path.read_text(encoding="utf-8"))
    assert data_after[ck]["symbol"]["bodyBBox"]["maxX"] == 100.0
    assert data_after[ck]["symbol"]["pins"][0]["x"] == -120.0

    # 5. lcsc_get_pins(..., live=True) with pinout-only response writes ONLY hydrated_pinouts.json
    fake_home = tmp_path / "home"
    fake_tmp = tmp_path / "tmp"
    fake_home.mkdir()
    fake_tmp.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(eda_client_bridge.tempfile, "gettempdir", lambda: str(fake_tmp))

    live_pinout_only = {
        "key": "C777777",
        "name": "SYNTH_IC",
        "supplierId": "C777777",
        "footprintName": "QFN-16",
        "symbol": {"pins": [{"pinNumber": "1", "pinName": "VDD"}, {"pinNumber": "2", "pinName": "GND"}]},
        "footprint": {"pads": [{"padNumber": "1", "x": 0, "y": 0, "width": 12, "height": 12}]},
    }
    with (
        patch("agent_eda_flow.eda_client_bridge.find_verified_device_pinout", return_value=None),
        patch("agent_eda_flow.eda_client_bridge.get_live_jlc_bridge", return_value=None),
        patch("agent_eda_flow.eda_client_bridge._fetch_syslib_device_multipart_live", return_value=live_pinout_only),
    ):
        res = eda_client_bridge.lcsc_get_pins("C777777", live=True)

    assert res["ok"] is True
    hyd_p = fake_home / ".cache" / "agent-eda-flow" / "hydrated_pinouts.json"
    geo_p = fake_tmp / "agent-eda-syslib-geo-cache-v1.json"
    assert hyd_p.is_file()
    assert not geo_p.exists()
    assert res["caches_written"] == [str(hyd_p)]


def test_p0_1_atomic_replace_retries_permission_error_and_concurrent_threads(tmp_path: Path) -> None:
    target = tmp_path / "cache.json"
    real_replace = os.replace
    attempts = {"count": 0}
    sleeps: list[float] = []

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] <= 3:
            raise PermissionError(13, "WinError 5 simulated lock")
        return real_replace(src, dst)

    with (
        patch("agent_eda_flow.eda_client_bridge.os.replace", side_effect=flaky_replace),
        patch("agent_eda_flow.eda_client_bridge.time.sleep", side_effect=sleeps.append),
    ):
        eda_client_bridge._atomic_write_text(target, '{"ok": true}')

    assert attempts["count"] == 4
    assert len(sleeps) == 3
    assert all(0.05 <= s <= 0.35 for s in sleeps)
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}

    # Exhausting all 6 retries re-raises PermissionError and cleans up the unique temp file
    always_fail_calls = {"count": 0}

    def always_fail(src, dst):
        always_fail_calls["count"] += 1
        raise PermissionError(13, "WinError 32 persistent lock")

    with (
        patch("agent_eda_flow.eda_client_bridge.os.replace", side_effect=always_fail),
        patch("agent_eda_flow.eda_client_bridge.time.sleep"),
        pytest.raises(PermissionError),
    ):
        eda_client_bridge._atomic_write_text(target, '{"fail": true}')

    assert always_fail_calls["count"] == 6
    assert not list(tmp_path.glob("*.tmp.*"))

    # Concurrent multi-threaded writes use PID+thread-unique temp names without colliding
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for j in range(5):
                eda_client_bridge._atomic_write_text(target, json.dumps({"worker": idx, "iter": j}))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert "worker" in json.loads(target.read_text(encoding="utf-8"))
    assert not list(tmp_path.glob("*.tmp.*"))


def test_p0_1_cli_lib_js_cache_guard_rejects_poisoned_entries() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to verify vendor/easyeda-eprj3/scripts/lib/cli-lib.js"
    cli_lib_path = (REPO_ROOT / "vendor" / "easyeda-eprj3" / "scripts" / "lib" / "cli-lib.js").resolve()
    js = r"""
const assert = require('assert');
const lib = require(process.argv[1]);

const validBBox = { minX: -100, minY: -80, maxX: 100, maxY: 80 };
const validEntry = {
  name: 'STM32',
  symbol: {
    bodyBBox: validBBox,
    pins: [
      { pinNumber: '1', x: -120, y: 20 },
      { pinNumber: '2', x: 120, y: -20 }
    ]
  }
};
assert.strictEqual(lib.isValidGeoCacheEntry(validEntry), true);

const validFullBBoxOnly = {
  name: 'MARK1',
  symbol: { fullBBox: { minX: -10, minY: -10, maxX: 10, maxY: 10 }, pins: [] }
};
assert.strictEqual(lib.isValidGeoCacheEntry(validFullBBoxOnly), true);

// Poisoned entries that MUST be rejected:
const invalidCases = [
  null,
  {},
  { error: 'not found', symbol: validEntry.symbol },
  { symbol: { bbox: validBBox, pins: validEntry.symbol.pins } }, // missing bodyBBox/fullBBox
  { symbol: { bodyBBox: { minX: 0, minY: 0, maxX: 0, maxY: 0 }, pins: validEntry.symbol.pins } }, // degenerate bbox
  { symbol: { bodyBBox: validBBox, pins: null } },
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1' }] } }, // undefined x/y
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1', x: null, y: 0 }] } }, // Number(null)===0 trap!
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1', x: '', y: 0 }] } }, // Number('')===0 trap!
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1', x: '10', y: 20 }] } }, // string coords
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1', x: NaN, y: 20 }] } },
  { symbol: { bodyBBox: validBBox, pins: [{ pinNumber: '1', x: Infinity, y: 20 }] } },
];
for (const [idx, bad] of invalidCases.entries()) {
  assert.strictEqual(lib.isValidGeoCacheEntry(bad), false, `Case ${idx} should be rejected`);
}
console.log('CLI_LIB_CACHE_GUARD_OK');
"""
    proc = subprocess.run([node_bin, "-e", js, str(cli_lib_path)], check=True, capture_output=True, text=True)
    assert "CLI_LIB_CACHE_GUARD_OK" in proc.stdout


# ---------------------------------------------------------------------------
# B. P0-4: eprj3_parser POURED x10 Unit-Scaling on Left-Quadrant Islands
# ---------------------------------------------------------------------------


def test_p0_4_poured_island_scaling_left_quadrant_large_board() -> None:
    def _rec(rtype: str, rid: str, body: dict) -> str:
        return json.dumps({"type": rtype, "id": rid, "ticket": 1}) + "||" + json.dumps(body) + "|"

    # 4600 x 3000 mil board with:
    #   - pour_left: bottom-left quadrant island (100..1200, 100..800), POURED in 10-mil units (10..120, 10..80)
    #     where max_pf / max_board_coord = 120 / 4600 = 0.026 <= 0.05 (broke old heuristic!)
    #   - pour_full: full-board pour (0..4600, 0..3000) with a tiny bottom-left island (100..220, 100..200)
    #     stored in 10-mil units (10..22, 10..20)
    #   - pour_1mil: island (2000..3000, 1500..2200) already in 1-mil units -> must stay 1x (never 10x!)
    lines = [
        _rec("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb_p04"}),
        _rec("META", "meta1", {"title": "PCB1"}),
        _rec("LAYER", "lay1", {"layers": {"1": {"name": "Top"}, "2": {"name": "Bottom"}, "15": {"name": "Inner1"}, "16": {"name": "Inner2"}}}),
        _rec("POLY", "out1", {"layerId": 11, "path": [0, 0, "L", 4600, 0, 4600, 3000, 0, 3000, 0, 0]}),
        _rec("POUR", "pour_left", {
            "layerId": 16,
            "netName": "VDD_3V3",
            "name": "POUR_L3_3V3",
            "path": [[100, 100, "L", 1200, 100, 1200, 800, 100, 800, 100, 100]],
        }),
        _rec("POURED", json.dumps(["POURED", "pour_left"]), {
            "pourFill": [{"fill": True, "path": [[10.0, 10.0, "L", 120.0, 10.0, 120.0, 80.0, 10.0, 80.0, 10.0, 10.0]]}],
        }),
        _rec("POUR", "pour_full", {
            "layerId": 15,
            "netName": "GND",
            "name": "POUR_L2_GND",
            "path": [[80, 80, "L", 4520, 80, 4520, 2920, 80, 2920, 80, 80]],
        }),
        _rec("POURED", "poured_by_layer_net", {
            "layerId": 15,
            "netName": "GND",
            "pourFill": [{"fill": True, "path": [[10.0, 10.0, "L", 22.0, 10.0, 22.0, 20.0, 10.0, 20.0, 10.0, 10.0]]}],
        }),
        _rec("POUR", "pour_1mil", {
            "layerId": 1,
            "netName": "VCC_5V",
            "name": "POUR_L1_5V",
            "path": [[2000, 1500, "L", 3000, 1500, 3000, 2200, 2000, 2200, 2000, 1500]],
        }),
        _rec("POURED", json.dumps(["POURED", "pour_1mil"]), {
            "pourFill": [{"fill": True, "path": [[2020.0, 1520.0, "L", 2980.0, 1520.0, 2980.0, 2180.0, 2020.0, 2180.0, 2020.0, 1520.0]]}],
        }),
    ]
    pcb = parse_pcb_from_docs(parse_container_text("\n".join(lines)))
    by_name = {isl.pour_name: isl for isl in pcb.poured_islands}

    assert "POUR_L3_3V3" in by_name
    isl_left = by_name["POUR_L3_3V3"]
    assert isl_left.bbox == (100.0, 100.0, 1200.0, 800.0)
    assert isl_left.width_mil == 1100.0 and isl_left.height_mil == 700.0

    assert "POUR_L2_GND" in by_name
    isl_tiny = by_name["POUR_L2_GND"]
    assert isl_tiny.bbox == (100.0, 100.0, 220.0, 200.0)
    assert isl_tiny.width_mil == 120.0 and isl_tiny.height_mil == 100.0

    assert "POUR_L1_5V" in by_name
    isl_1mil = by_name["POUR_L1_5V"]
    assert isl_1mil.bbox == (2020.0, 1520.0, 2980.0, 2180.0)
    assert isl_1mil.width_mil == 960.0 and isl_1mil.height_mil == 660.0


# ---------------------------------------------------------------------------
# C. board_plan.py: 10L/12L symbolic inner1..inner10 + optical fiducial exemption
# ---------------------------------------------------------------------------


def test_c1_board_plan_symbolic_inner_layers_10l_and_12l(tmp_path: Path) -> None:
    fab = {
        "min_track_mil": 4.0,
        "copper_clearance_mil": 4.0,
        "edge_clearance_mil": 12.0,
        "min_drill_mil": 8.0,
        "min_hole_gap_mil": 10.0,
        "min_annular_ring_mil": 3.0,
    }
    plan_12l = {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC12161H-3313",
        "fabrication": fab,
        "layer_directions": {
            "top": "free",
            "inner1": "off",
            "inner2": "horizontal",
            "inner3": "vertical",
            "inner4": "off",
            "inner5": "horizontal",
            "inner6": "vertical",
            "inner7": "off",
            "inner8": "horizontal",
            "inner9": "vertical",
            "inner10": "off",
            "bottom": "free",
        },
        "pours": [
            {"net": "GND", "layer": "inner1"},
            {"net": "VDD_CORE", "layer": "inner7"},
            {"net": "GND", "layer": "inner10"},
        ],
        "keepouts": [
            {"name": "RF_KEEP", "layers": ["top", "inner5", "inner10"], "rect_mil": [10, 10, 100, 100]},
        ],
        "bus_rivers": [
            {"name": "DDR_D", "nets": ["D0", "D1"], "layer_id": "inner8"},
        ],
    }
    p12 = tmp_path / "plan_12l.json"
    p12.write_text(json.dumps(plan_12l), encoding="utf-8")
    bp12 = load_board_plan(p12)

    assert bp12.layer_directions == {
        1: "free",
        15: "off",
        16: "horizontal",
        17: "vertical",
        18: "off",
        19: "horizontal",
        20: "vertical",
        21: "off",
        22: "horizontal",
        23: "vertical",
        24: "off",
        2: "free",
    }
    assert [pr.layer_id for pr in bp12.pours] == [15, 21, 24]
    assert bp12.keepouts[0].layers == (1, 19, 24)
    assert bp12.bus_rivers[0].layer_id == 22

    # 10L stackup accepts inner1..inner8 (15..22) and rejects inner9 (23)
    plan_10l = {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": "JLC10161H-3313",
        "fabrication": fab,
        "layer_directions": {"inner1": "off", "inner5": "horizontal", "inner8": "off"},
    }
    p10 = tmp_path / "plan_10l.json"
    p10.write_text(json.dumps(plan_10l), encoding="utf-8")
    bp10 = load_board_plan(p10)
    assert bp10.layer_directions == {15: "off", 19: "horizontal", 22: "off"}

    plan_10l["layer_directions"]["inner9"] = "horizontal"
    p10_bad = tmp_path / "plan_10l_bad.json"
    p10_bad.write_text(json.dumps(plan_10l), encoding="utf-8")
    with pytest.raises(ValueError, match="not in stackup"):
        load_board_plan(p10_bad)


def test_c2_board_plan_validate_board_exempts_optical_fiducials() -> None:
    from agent_eda_flow.board_plan import BoardPlan

    src = Source("https://jlcpcb.com/capabilities/pcb-capabilities", "10L", "test")
    bp = BoardPlan(
        stackup="JLC10161H-3313",
        fabrication=Fabrication(4.0, 4.0, 12.0, 8.0, 10.0, 3.0, src),
        anchors=(),
        proximity=(),
        nets=(),
    )
    layers_10l = {lid: {"name": f"L{lid}"} for lid in (1, 2, 15, 16, 17, 18, 19, 20, 21, 22)}
    comps = {
        "U1": _mk_comp("U1", "SOC", 1000.0, 1000.0, [("1", -20, 0, "GND", 20, 20, 0), ("2", 20, 0, "VDD", 20, 20, 0)]),
        "MARK1": _mk_comp("MARK1", "Mark-Point-1mm", 150.0, 150.0, [], footprint_name="FIDUCIAL-1MM"),
        "FID1": _mk_comp("FID1", "FID_1MM", 2850.0, 150.0, [], footprint_name="FIDUCIAL-1MM"),
        "M9": _mk_comp("M9", "Mark-Point-1mm", 150.0, 1850.0, [], footprint_name="FIDUCIAL-1MM"),
    }
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u10",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers=layers_10l,
        nets={"GND", "VDD"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    bp.validate_board(pcb)

    # Non-fiducial zero-pad part must still fail validate_board
    pcb.components["U_BROKEN"] = _mk_comp("U_BROKEN", "SOME_IC", 500.0, 500.0, [], footprint_name="QFN-32")
    with pytest.raises(ValueError, match="readable pad geometry"):
        bp.validate_board(pcb)


# ---------------------------------------------------------------------------
# D. pcb_placer.py: Keepout Exclusions, Dedup, Crystal Width, Grade Mapping
# ---------------------------------------------------------------------------


def test_d1_keepouts_exclude_fiducials_active_xo_and_common_mode_chokes() -> None:
    comps = {
        # Optical fiducials & low/zero-drill SMD mechanical parts -> MUST NOT get M3 keepouts
        "MARK1": _mk_comp("MARK1", "Mark-Point-1mm", 150.0, 150.0, [], footprint_name="FIDUCIAL-1MM"),
        "FID1": _mk_comp("FID1", "FID_1MM", 2850.0, 150.0, [], footprint_name="FIDUCIAL-1MM"),
        "MARK2": _mk_comp("MARK2", "Mark-Point-1mm", 150.0, 1850.0, [("1", 0, 0, "", 39.4, 39.4, 0.0)]),
        "MH2": _mk_comp("MH2", "SMD_PAD", 400.0, 1850.0, [("1", 0, 0, "GND", 50.0, 50.0, 40.0)]),
        # Real mounting holes -> MUST get M3 keepouts
        "TP1": _mk_comp("TP1", "M3_HOLE", 200.0, 400.0, [], footprint_name="HOLE_M3_NPTH"),
        "M3_1": _mk_comp("M3_1", "M3_GND_HOLE", 2800.0, 1850.0, [("1", 0, 0, "GND", 200.0, 200.0, 126.0)]),
        # Active 4-pin CMOS oscillators -> MUST NOT get passive XTAL_AN2867 keepouts
        "X2": _mk_comp(
            "X2",
            "SG-8018CE 50MHz",
            900.0,
            600.0,
            [
                ("1", -40, -30, "OSC_OE", 32, 28, 0),
                ("2", 40, -30, "GND", 32, 28, 0),
                ("3", 40, 30, "ETH_REF_CLK", 32, 28, 0),
                ("4", -40, 30, "VDD_3V3", 32, 28, 0),
            ],
            footprint_name="OSC-SMD_4P-L3.2-W2.5",
        ),
        "Y2": _mk_comp(
            "Y2",
            "CMOS_OSC_25M",
            1200.0,
            600.0,
            [
                ("1", -40, -30, "OSC_EN", 32, 28, 0),
                ("2", 40, -30, "GND", 32, 28, 0),
                ("3", 40, 30, "PHY_CLK_OUT", 32, 28, 0),
                ("4", -40, 30, "3V3_ETH", 32, 28, 0),
            ],
            footprint_name="OSC-SMD_4P",
        ),
        # Passive 4-pin crystal -> MUST get XTAL_AN2867 keepouts
        "X1": _mk_comp(
            "X1",
            "25MHz",
            1600.0,
            600.0,
            [
                ("1", -40, -30, "HSE_IN", 32, 28, 0),
                ("2", 40, -30, "GND", 32, 28, 0),
                ("3", 40, 30, "HSE_OUT", 32, 28, 0),
                ("4", -40, 30, "GND", 32, 28, 0),
            ],
            footprint_name="CRYSTAL-SMD_4P-L3.2-W2.5",
        ),
        # 4-pin common-mode chokes -> MUST NOT get BUCK_SLVA477 keepouts
        "L2": _mk_comp(
            "L2",
            "ACT45B-510-2P",
            600.0,
            1200.0,
            [
                ("1", -80, -40, "CANH_IC", 50, 40, 0),
                ("2", -80, 40, "CANL_IC", 50, 40, 0),
                ("3", 80, 40, "CANL_BUS", 50, 40, 0),
                ("4", 80, -40, "CANH_BUS", 50, 40, 0),
            ],
        ),
        "L3": _mk_comp(
            "L3",
            "DLW21SN900SQ2L",
            1000.0,
            1200.0,
            [
                ("1", -70, -35, "USB_DP_IN", 40, 35, 0),
                ("2", -70, 35, "USB_DM_IN", 40, 35, 0),
                ("3", 70, 35, "USB_DM_OUT", 40, 35, 0),
                ("4", 70, -35, "USB_DP_OUT", 40, 35, 0),
            ],
        ),
        "L4": _mk_comp(
            "L4",
            "CMC_90R",
            1400.0,
            1200.0,
            [
                ("1", -70, -35, "ETH_TXP_A", 40, 35, 0),
                ("2", -70, 35, "ETH_TXN_A", 40, 35, 0),
                ("3", 70, 35, "ETH_TXN_B", 40, 35, 0),
                ("4", 70, -35, "ETH_TXP_B", 40, 35, 0),
            ],
        ),
        # Real 2-pin shielded Buck inductor -> MUST get BUCK_SLVA477 keepouts
        "L1": _mk_comp(
            "L1",
            "FXL0630-8R2-M",
            2000.0,
            1200.0,
            [("1", -110, 0, "SW_5V", 60, 120, 0), ("2", 110, 0, "VCC_5V", 60, 120, 0)],
        ),
    }
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u_ko",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={p.net for c in comps.values() for p in c.pads if p.net},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    regions, _slots = synthesize_emc_keepouts_and_slots(pcb)
    names = {r.name for r in regions}

    # Fiducials & sub-70mil drill SMD parts excluded
    for forbidden in ("MARK1", "FID1", "MARK2", "MH2"):
        assert not any(forbidden in nm for nm in names), f"Unexpected M3 keepout for {forbidden}: {names}"
    # Real mounting holes included
    assert "M3_BODY_KEEPOUT_L1_TP1" in names and "M3_ANTIBURR_L15_TP1" in names
    assert "M3_BODY_KEEPOUT_L1_M3_1" in names and "M3_ANTIBURR_L15_M3_1" in names

    # Active CMOS oscillators excluded, passive crystal included
    assert not any(nm.endswith("_X2") or nm.endswith("_Y2") for nm in names), names
    assert "XTAL_AN2867_L1_X1" in names and "XTAL_AN2867_L3_X1" in names

    # CMCs excluded, Buck inductor included
    for cmc_ref in ("L2", "L3", "L4"):
        assert not any(nm.endswith(f"_{cmc_ref}") for nm in names), f"Unexpected BUCK keepout for CMC {cmc_ref}: {names}"
    assert "BUCK_SLVA477_BODY_L1_L1" in names


def test_d1_keepout_gen_deduplicates_repeated_runs_and_preserves_user_regions(tmp_path: Path) -> None:
    def _rec(rtype: str, rid: str, body: dict) -> str:
        return json.dumps({"type": rtype, "id": rid, "ticket": 1}) + "||" + json.dumps(body) + "|"

    proj = tmp_path / "ko_dedup_proj"
    (proj / "pcb").mkdir(parents=True)
    fp_uuid = "fp_ind_001"
    pcb_lines = [
        _rec("DOCHEAD", "", {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "test"}),
        _rec("PAD", "p1", {"num": "1", "layerId": 1, "centerX": -110.0, "centerY": 0.0, "defaultPad": {"padType": "RECT", "width": 60.0, "height": 120.0}}),
        _rec("PAD", "p2", {"num": "2", "layerId": 1, "centerX": 110.0, "centerY": 0.0, "defaultPad": {"padType": "RECT", "width": 60.0, "height": 120.0}}),
        _rec("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb_ko_dedup", "client": "test"}),
        _rec("META", "meta1", {"title": "PCB1"}),
        _rec("LAYER", "lay1", {"layers": {"1": {"name": "Top"}, "2": {"name": "Bottom"}, "15": {"name": "Inner1"}, "16": {"name": "Inner2"}}}),
        _rec("POLY", "out1", {"layerId": 11, "path": [0, 0, "L", 2400, 0, 2400, 1800, 0, 1800, 0, 0]}),
        _rec("COMPONENT", "c_l1", {"x": 1200.0, "y": 900.0, "angle": 0.0, "layerId": 1}),
        _rec("ATTR", "a1", {"parentId": "c_l1", "key": "Designator", "value": "L1"}),
        _rec("ATTR", "a2", {"parentId": "c_l1", "key": "Footprint", "value": fp_uuid}),
        _rec("ATTR", "a3", {"parentId": "c_l1", "key": "Manufacturer Part", "value": "FXL0630-8R2-M"}),
        _rec("REGION", "r_manual", {
            "layerId": 1,
            "name": "USER_MANUAL_KEEPOUT",
            "locked": True,
            "prohibitType": ["COPPER"],
            "path": [[10, 10, "L", 90, 10, 90, 90, 10, 90, 10, 10]],
        }),
    ]
    (proj / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines) + "\n", encoding="utf-8")

    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps({
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC04161H-7628",
            "fabrication": {
                "min_track_mil": 6.0, "copper_clearance_mil": 6.0, "edge_clearance_mil": 12.0,
                "min_drill_mil": 12.0, "min_hole_gap_mil": 12.0, "min_annular_ring_mil": 5.0,
            },
            "keepouts": [
                {"name": "RF_ANTENNA_ZONE", "layers": [1, 2, 15, 16], "rect_mil": [1800, 1300, 2300, 1700]},
            ],
        }),
        encoding="utf-8",
    )
    custom = [
        {"name": "MECH_BRACKET", "layers": [1, 2], "rect_mil": [100, 1400, 400, 1700]},
        # Duplicate entry inside the same invocation must also collapse to 1
        {"name": "MECH_BRACKET", "layers": [1, 2], "rect_mil": [100, 1400, 400, 1700]},
    ]

    r1 = run_keepout_gen_file(proj, out_path=proj, plan_path=plan_path, custom_keepouts=custom)
    pcb1 = parse_pcb_from_docs(load_project_docs(proj))
    r2 = run_keepout_gen_file(proj, out_path=proj, plan_path=plan_path, custom_keepouts=custom)
    pcb2 = parse_pcb_from_docs(load_project_docs(proj))
    r3 = run_keepout_gen_file(proj, out_path=proj, plan_path=plan_path, custom_keepouts=custom)
    pcb3 = parse_pcb_from_docs(load_project_docs(proj))

    assert r1["ok"] and r2["ok"] and r3["ok"]
    assert len(pcb1.regions) == len(pcb2.regions) == len(pcb3.regions)
    names_final = [r.name for r in pcb3.regions]
    assert "USER_MANUAL_KEEPOUT" in names_final
    assert names_final.count("RF_ANTENNA_ZONE_L1") == 1
    assert names_final.count("MECH_BRACKET_L1") == 1


def test_d2_crystal_preroute_width_050mm_lqfp_prevents_45deg_drc() -> None:
    # 0.50 mm = 19.685 mil pitch LQFP MCU pads (width 11.8 mil, length 40 mil)
    pitch_050 = 0.50 / 0.0254
    u1_pads = [
        ("11", -200.0, -pitch_050, "VDD_3V3", 40.0, 11.8, 0.0),
        ("12", -200.0, 0.0, "HSE_IN", 40.0, 11.8, 0.0),
        ("13", -200.0, pitch_050, "HSE_OUT", 40.0, 11.8, 0.0),
        ("14", -200.0, 2.0 * pitch_050, "NRST", 40.0, 11.8, 0.0),
    ]
    comps = {
        "U1": _mk_comp("U1", "STM32F407VET6", 1500.0, 1000.0, u1_pads),
        "C1": _mk_comp("C1", "18pF", 1180.0, 980.0, [("1", 18, 0, "HSE_IN", 22, 22, 0), ("2", -18, 0, "GND", 22, 22, 0)]),
        "C2": _mk_comp("C2", "18pF", 1180.0, 1040.0, [("1", 18, 0, "HSE_OUT", 22, 22, 0), ("2", -18, 0, "GND", 22, 22, 0)]),
        "X1": _mk_comp(
            "X1",
            "8MHz",
            1040.0,
            1010.0,
            [
                ("1", 40, -30, "HSE_IN", 32, 28, 0),
                ("2", -40, -30, "GND", 32, 28, 0),
                ("3", 40, 30, "HSE_OUT", 32, 28, 0),
                ("4", -40, 30, "GND", 32, 28, 0),
            ],
        ),
    }
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u_xtal",
        board_bbox=(0.0, 0.0, 3000.0, 2000.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2000.0), (0.0, 2000.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 2: {"name": "Bottom"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={"HSE_IN", "HSE_OUT", "GND", "VDD_3V3", "NRST"},
        components=comps,
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )

    tracks_6 = synthesize_an2867_crystal_tracks(pcb, width_mil=10.0, min_clearance_mil=6.0)
    assert tracks_6
    widths_6 = {t.width for t in tracks_6}
    assert all(6.0 <= w <= 8.0 for w in widths_6), widths_6
    # Parallel 45-deg edge-to-edge clearance MUST stay >= 5.9 mil (>> 4.0 mil EasyEDA Pro DRC floor!)
    for w in widths_6:
        assert (pitch_050 / math.sqrt(2.0) - w) >= 5.9

    # Even when caller passes 4.0 mil clearance, floor max(clearance_mil, 4.5) still keeps 45-deg gap >= 4.5 mil!
    tracks_4 = synthesize_an2867_crystal_tracks(pcb, width_mil=10.0, min_clearance_mil=4.0)
    assert tracks_4
    for t in tracks_4:
        assert 6.0 <= t.width < 9.5
        assert (pitch_050 / math.sqrt(2.0) - t.width) >= 4.49


def test_d3_normalize_layout_score_grade_never_good_on_low_or_blocked() -> None:
    # Low scores NEVER map to GOOD or CARBON
    for low_sc in (0, 24, 45, 54, 59):
        res = normalize_layout_score_grade({"score": low_sc, "grade": "GOOD", "hard_blocked": False})
        assert res["grade"] not in {"GOOD", "CARBON"}, res
        if low_sc < 55:
            assert res["grade"] == "POOR"
        else:
            assert res["grade"] == "FAIR"

    # hard_blocked=True NEVER maps to GOOD or CARBON regardless of raw score
    for sc_val in (20, 50, 70, 85, 96):
        res = normalize_layout_score_grade({"score": sc_val, "grade": "GOOD", "hard_blocked": True})
        assert res["grade"] in {"BLOCKED", "POOR"}
        assert res["grade"] not in {"GOOD", "CARBON"}

    # Healthy tiers preserved
    assert normalize_layout_score_grade({"score": 95, "hard_blocked": False, "overlaps": 0, "offboard": 0})["grade"] == "CARBON"
    assert normalize_layout_score_grade({"score": 82, "hard_blocked": False})["grade"] == "GOOD"
    assert normalize_layout_score_grade({"score": 65, "hard_blocked": False})["grade"] == "FAIR"
    assert normalize_layout_score_grade({"score": 40, "hard_blocked": False})["grade"] == "POOR"


# ---------------------------------------------------------------------------
# E. standard_parts.json: LCSC value & package accuracy
# ---------------------------------------------------------------------------


def test_e_standard_parts_lcsc_value_and_package_fixes() -> None:
    parts_path = REPO_ROOT / "src" / "agent_eda_flow" / "data" / "standard_parts.json"
    data = json.loads(parts_path.read_text(encoding="utf-8"))
    parts = data["parts"]
    by_id = {p["id"]: p for p in parts}

    assert by_id["res.33r_0402"]["lcsc"] == "C25105"
    assert by_id["res.33r_0402"]["value"] == "33Ω"
    assert by_id["res.33r_0402"]["footprint"] == "R0402"

    assert by_id["res.49r9_0402"]["lcsc"] == "C25120"
    assert by_id["res.49r9_0402"]["value"] == "49.9Ω"
    assert by_id["res.49r9_0402"]["footprint"] == "R0402"

    assert by_id["res.330r_0402"]["lcsc"] == "C25104"
    assert by_id["res.330r_0402"]["value"] == "330Ω"
    assert by_id["res.330r_0402"]["footprint"] == "R0402"

    assert "cap.22uf_0402_6v3" not in by_id
    assert by_id["cap.22uf_0603_6v3"]["lcsc"] == "C59461"
    assert by_id["cap.22uf_0603_6v3"]["mpn"] == "CL10A226MQ8NRNC"
    assert by_id["cap.22uf_0603_6v3"]["footprint"] == "C0603"

    # Zero duplicate non-empty LCSC codes across the entire catalog
    non_empty_lcsc = [p["lcsc"] for p in parts if p.get("lcsc")]
    assert len(non_empty_lcsc) == len(set(non_empty_lcsc))
