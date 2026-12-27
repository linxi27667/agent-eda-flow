"""v2.0.0 regression tests: Datasheet-Grade Schematic Engine, 5-Island 4-Edge Modular PCB Engine & 11 P0/P1 Fixes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agent_eda_flow import __version__
from agent_eda_flow.eda_client_bridge import convert_resolved_syslib_to_verified_device
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    PcbTrack,
)
from agent_eda_flow.mcu_pinmux_validator import validate_mcu_and_board_pinmux
from agent_eda_flow.pcb_audit import audit_pcb_geometry, compute_unrouted_nets
from agent_eda_flow.physics_solver import solve_schematic_physics
from agent_eda_flow.provenance import format_signoff_summary_markdown
from agent_eda_flow.tapeout_signoff import verify_tapeout_package

DATA_DIR = Path(__file__).resolve().parents[1] / "src" / "agent_eda_flow" / "data"


def _make_pcb(
    *,
    board_outline: list[tuple[float, float]],
    board_bbox: tuple[float, float, float, float],
    components: dict[str, PcbComponent],
    tracks: list[PcbTrack] | None = None,
    nets: set[str] | None = None,
) -> ParsedPcb:
    return ParsedPcb(
        title="PCB1",
        uuid="test-pcb-uuid",
        board_outline=board_outline,
        board_bbox=board_bbox,
        cutouts=[],
        layers=[1, 2, 15, 16],
        components=components,
        tracks=list(tracks or []),
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
        nets=set(nets or set()),
    )


def test_v200_version_and_syslib_audited_catalog() -> None:
    """P0-3 & version check: 112/112 SYS_LIB audit repaired all 10 legacy bad LCSC IDs and added bare ESP32-S3."""
    assert __version__ == "2.0.0"

    banned_bad_lcsc = {
        "C356702",
        "C84674",
        "C273377",
        "C18527",
        "C25952",
        "C1590",
        "C1592",
        "C70116",
        "C9002",
        "C15777",
    }
    for fname in ("industrial_blocks.json", "standard_parts.json"):
        raw = (DATA_DIR / fname).read_text(encoding="utf-8")
        for bad in banned_bad_lcsc:
            assert f'"{bad}"' not in raw, f"Legacy broken LCSC ID {bad} leaked back into {fname}"

    pinouts_doc = json.loads((DATA_DIR / "verified_ic_pinouts.json").read_text(encoding="utf-8"))
    by_lcsc = {str(d.get("lcsc") or ""): d for d in (pinouts_doc.get("devices") or [])}
    assert "C2913192" in by_lcsc, "Bare QFN-56 ESP32-S3 (C2913192) must be in verified_ic_pinouts.json"
    assert len(by_lcsc["C2913192"]["pins"]) == 57
    assert "C330090" in by_lcsc, "PESD15VL2BT (C330090) must be in verified_ic_pinouts.json"
    assert "C2682774" in by_lcsc, "X32258MSB4SI (C2682774) must be in verified_ic_pinouts.json for offline CI"
    for req_lcsc, req_label in (
        ("C22387510", "ESP32-P4NRW32"),
        ("C6908287", "ESP32-C6FH4"),
        ("C78988", "SY8089AAAC"),
        ("C141836", "TLV62569DBVR"),
        ("C485154", "TLV74325PDBVR"),
        ("C485152", "TLV74318PDBVR"),
        ("C143164", "SMBJ33CA"),
        ("C356744", "SMAJ33CA"),
        ("C511856", "SS310SMA"),
    ):
        assert req_lcsc in by_lcsc, f"{req_label} ({req_lcsc}) must be in verified_ic_pinouts.json for offline CI"

    # Guard against offline CI drift: EVERY multi-pin part in industrial_blocks.json MUST exist in verified_ic_pinouts.json!
    blocks = json.loads((DATA_DIR / "industrial_blocks.json").read_text(encoding="utf-8"))["blocks"]
    missing_offline = []
    for blk in blocks:
        for bp in blk.get("bom") or []:
            if len(bp.get("pins") or {}) > 2 or str(bp.get("ref_prefix") or "").upper() in {"U", "X", "Y", "RLY", "CN", "J", "SW"}:
                lcsc = str(bp.get("lcsc") or "").strip()
                if lcsc and lcsc not in by_lcsc:
                    missing_offline.append((blk["id"], lcsc, bp.get("mpn")))
    assert missing_offline == [], f"Multi-pin block parts missing from offline verified_ic_pinouts.json: {missing_offline}"


def test_p0_1_convert_syslib_reads_pad_number_key() -> None:
    """P0-1: EasyEDA Pro CLI emits `padNumber`; live hydration must parse it instead of dropping pads."""
    resolved: dict[str, Any] = {
        "device": {"lcsc": "C2913192", "name": "ESP32-S3", "mpn": "ESP32-S3"},
        "symbol": {
            "pins": [
                {"pinNumber": "1", "pinName": "LNA_IN"},
                {"pinNumber": "57", "pinName": "GND"},
            ]
        },
        "footprint": {
            "name": "QFN-56_L7.0-W7.0-P0.40-TL-EP",
            "pads": [
                {"padNumber": "1", "x": -130.0, "y": 80.0, "width": 28.0, "height": 10.0},
                {"padNumber": "57", "x": 0.0, "y": 0.0, "width": 160.0, "height": 160.0},
            ],
        },
    }
    entry = convert_resolved_syslib_to_verified_device(resolved)
    assert entry is not None
    assert len(entry["pins"]) == 2
    assert len(entry["pads"]) == 2
    assert entry["pads"][0][0] == "1"
    assert entry["pads"][1][0] == "57"


def test_p0_2_esp32_s3_bare_qfn56_pinmux_package_aware() -> None:
    """P0-2: Bare QFN-56 ESP32-S3 (57 pins) must NOT trip WROOM 41-pin max_pins false errors."""
    enet = {
        "components": {
            "U1": {
                "props": {
                    "Designator": "U1",
                    "Supplier Part": "C2913192",
                    "Manufacturer Part": "ESP32-S3",
                    "FootprintName": "QFN-56_L7.0-W7.0-P0.40-TL-EP",
                },
                "pinInfoMap": {
                    "2": {"name": "VDD3P3", "net": "+3V3"},
                    "43": {"name": "VDD3P3_CPU", "net": "+3V3"},
                    "46": {"name": "VDD_SPI", "net": "+3V3"},
                    "49": {"name": "U0TXD", "net": "ESP_UART0_TX"},
                    "50": {"name": "U0RXD", "net": "ESP_UART0_RX"},
                    "53": {"name": "XTAL_P", "net": "ESP_XTAL_P"},
                    "54": {"name": "XTAL_N", "net": "ESP_XTAL_N"},
                    "55": {"name": "VDD3P3", "net": "+3V3"},
                    "57": {"name": "GND", "net": "GND"},
                },
            }
        }
    }
    res = validate_mcu_and_board_pinmux(enet)
    g7_errors = [f for f in res["errors"] if f["gate"] == "G7_NONEXISTENT_PACKAGE_PIN"]
    assert g7_errors == [], f"Unexpected G7 false positives on QFN-56 pins: {g7_errors}"


def test_p0_4_unrouted_net_gate_and_honest_audit() -> None:
    """P0-4: `compute_unrouted_nets` and `P0_UNROUTED_NET` must catch unrouted nets on routed boards."""
    pcb = _make_pcb(
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1500.0), (0.0, 1500.0)],
        board_bbox=(0.0, 0.0, 2000.0, 1500.0),
        components={
            "R1": PcbComponent(
                comp_id="c1",
                designator="R1",
                mpn="0603",
                value="10k",
                x=400.0,
                y=500.0,
                angle=0.0,
                layer_id=1,
                bbox=(360.0, 480.0, 440.0, 520.0),
                pads=[
                    PcbPad(num="1", elem_id="p1", net="SIG_A", layer_id=1, x=375.0, y=500.0, width=30.0, height=30.0),
                    PcbPad(num="2", elem_id="p2", net="SIG_B", layer_id=1, x=425.0, y=500.0, width=30.0, height=30.0),
                ],
            ),
            "R2": PcbComponent(
                comp_id="c2",
                designator="R2",
                mpn="0603",
                value="10k",
                x=1200.0,
                y=500.0,
                angle=0.0,
                layer_id=1,
                bbox=(1160.0, 480.0, 1240.0, 520.0),
                pads=[
                    PcbPad(num="1", elem_id="p3", net="SIG_A", layer_id=1, x=1175.0, y=500.0, width=30.0, height=30.0),
                    PcbPad(num="2", elem_id="p4", net="SIG_B", layer_id=1, x=1225.0, y=500.0, width=30.0, height=30.0),
                ],
            ),
        },
        tracks=[
            PcbTrack(track_id="t0", net="SIG_A", layer_id=1, width=10.0, x1=375.0, y1=500.0, x2=1175.0, y2=500.0),
            *[
                PcbTrack(
                    track_id=f"td{i}",
                    net="SIG_A",
                    layer_id=1,
                    width=10.0,
                    x1=375.0 + i * 10.0,
                    y1=500.0,
                    x2=385.0 + i * 10.0,
                    y2=500.0,
                )
                for i in range(22)
            ],
        ],
        nets={"SIG_A", "SIG_B"},
    )
    conn = compute_unrouted_nets(pcb)
    assert conn["unrouted_net_count"] == 1
    assert "SIG_B" in conn["unrouted_nets"]
    assert "SIG_A" not in conn["unrouted_nets"]

    aud = audit_pcb_geometry(pcb)
    assert aud["passed"] is False
    assert aud["summary"]["unrouted_nets"] == 1
    p0_findings = [f for f in aud["findings"] if f["gate"] == "P0_UNROUTED_NET"]
    assert len(p0_findings) == 1
    assert "SIG_B" in p0_findings[0]["msg"]


def test_p0_5_signoff_findings_unified_schema_no_none_lines() -> None:
    """P0-5: `tapeout_signoff` emits ref/item & message/msg and markdown summary never prints `(None): None`."""
    pcb = _make_pcb(
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
        board_bbox=(0.0, 0.0, 1000.0, 1000.0),
        components={
            "R1": PcbComponent(
                comp_id="c1",
                designator="R1",
                mpn="0603",
                value="10k",
                x=200.0,
                y=200.0,
                angle=0.0,
                layer_id=1,
                bbox=(170.0, 180.0, 230.0, 220.0),
                pads=[
                    PcbPad(num="1", elem_id="p1", net="N1", layer_id=1, x=180.0, y=200.0, width=24.0, height=24.0),
                    PcbPad(num="2", elem_id="p2", net="GND", layer_id=1, x=220.0, y=200.0, width=24.0, height=24.0),
                ],
            ),
            "R2": PcbComponent(
                comp_id="c2",
                designator="R2",
                mpn="0603",
                value="10k",
                x=600.0,
                y=200.0,
                angle=0.0,
                layer_id=1,
                bbox=(570.0, 180.0, 630.0, 220.0),
                pads=[
                    PcbPad(num="1", elem_id="p3", net="N1", layer_id=1, x=580.0, y=200.0, width=24.0, height=24.0),
                    PcbPad(num="2", elem_id="p4", net="GND", layer_id=1, x=620.0, y=200.0, width=24.0, height=24.0),
                ],
            ),
        },
        nets={"N1", "GND"},
    )
    res = verify_tapeout_package(pcb, s1_enet=None)
    assert res["findings"], "Expected unrouted S2.5 findings on trackless PCB"
    for f in res["findings"]:
        assert f["item"] == f["ref"] and f["ref"] is not None
        assert f["msg"] == f["message"] and f["message"] is not None

    md = format_signoff_summary_markdown(res)
    assert "(None): None" not in md
    assert "N1" in md


def test_p1_3_and_p1_4_physics_gm_table_and_coin_cell_exemption() -> None:
    """P1-3 & P1-4: ESP32/STM32H7 crystal g_m uses datasheet 20mA/V and coin-cell holders skip ESD warning."""
    enet = {
        "components": {
            "U1": {
                "props": {"Designator": "U1", "Manufacturer Part": "ESP32-S3", "Value": "ESP32-S3"},
                "pinInfoMap": {
                    "53": {"name": "XTAL_P", "net": "XTAL_P"},
                    "54": {"name": "XTAL_N", "net": "XTAL_N"},
                    "57": {"name": "GND", "net": "GND"},
                },
            },
            "X1": {
                "props": {"Designator": "X1", "Manufacturer Part": "X322540MSB4SI", "Value": "40MHz"},
                "pinInfoMap": {
                    "1": {"name": "1", "net": "XTAL_P"},
                    "2": {"name": "GND", "net": "GND"},
                    "3": {"name": "3", "net": "XTAL_N"},
                    "4": {"name": "GND", "net": "GND"},
                },
            },
            "C1": {
                "props": {"Designator": "C1", "Value": "12pF"},
                "pinInfoMap": {"1": {"name": "1", "net": "XTAL_P"}, "2": {"name": "2", "net": "GND"}},
            },
            "C2": {
                "props": {"Designator": "C2", "Value": "12pF"},
                "pinInfoMap": {"1": {"name": "1", "net": "XTAL_N"}, "2": {"name": "2", "net": "GND"}},
            },
            "CN3": {
                "props": {"Designator": "CN3", "Manufacturer Part": "BS-02-A1AJ001", "Value": "CR1220_Holder"},
                "pinInfoMap": {"1": {"name": "BAT+", "net": "VBAT_RTC"}, "2": {"name": "BAT-", "net": "GND"}},
            },
            "U2": {
                "props": {"Designator": "U2", "Manufacturer Part": "DS3231SN", "Value": "DS3231"},
                "pinInfoMap": {"13": {"name": "GND", "net": "GND"}, "14": {"name": "VBAT", "net": "VBAT_RTC"}},
            },
        }
    }
    res = solve_schematic_physics(enet)
    cats = {f["category"] for f in res["findings"]}
    assert "CRYSTAL_GM_STARTUP_OVERLOAD" not in cats, f"Unexpected crystal g_m error: {res['findings']}"
    assert "CONNECTOR_ESD_GAP" not in cats, f"Coin-cell holder CN3 should not trigger ESD gap: {res['findings']}"
