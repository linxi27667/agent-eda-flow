"""Regression tests for `agent-mcu-flow v0.3.0` SHA-256 handoff contract & mechanical envelope export."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, extract_enet_from_project
from agent_eda_flow.handoff import (
    export_mechanical_envelope,
    generate_handoff_bundle,
    verify_firmware_pin_contract,
    write_handoff_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CLEAN_ENET = REPO_ROOT / "examples" / "stm32f407-industrial-4g" / "sample_clean.enet"
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"
CASE4_AFTER = REPO_ROOT / "examples" / "case4-4layer-industrial-signoff" / "after_signoff"
PLAN_555 = REPO_ROOT / "examples" / "board-plan" / "555-plan.json"


def _esp32_sample_enet() -> dict:
    return {
        "components": {
            "u1": {
                "props": {"Designator": "U1", "Manufacturer Part": "ESP32-S3-WROOM-1"},
                "pinInfoMap": {
                    "1": {"name": "GPIO4", "net": "MCU_UART1_TX"},
                    "2": {"name": "GPIO5", "net": "MCU_UART1_RX"},
                    "3": {"name": "GPIO8", "net": "I2C1_SDA"},
                    "4": {"name": "GPIO9", "net": "I2C1_SCL"},
                    "5": {"name": "GPIO15", "net": "STATUS_LED"},
                },
            },
            "r_sda": {
                "props": {"Designator": "R1", "Value": "4.7k"},
                "pinInfoMap": {"1": {"name": "1", "net": "I2C1_SDA"}, "2": {"name": "2", "net": "VCC3V3"}},
            },
            "r_scl": {
                "props": {"Designator": "R2", "Value": "4.7k"},
                "pinInfoMap": {"1": {"name": "1", "net": "I2C1_SCL"}, "2": {"name": "2", "net": "VCC3V3"}},
            },
        }
    }


def _parse_mcu_v03_board_pins(header_text: str) -> dict:
    mcu_match = re.search(r'^#define\s+BOARD_PINS_MCU_NAME\s+"([^"]+)"', header_text, re.MULTILINE)
    sha_match = re.search(r'^#define\s+BOARD_PINS_SPEC_SHA256\s+"([0-9a-f]{64})"', header_text, re.MULTILINE)
    ports = dict(
        re.findall(r'^#define\s+BOARD_([A-Z0-9_]+)_PORT_NAME\s+"(GPIO[A-I])"', header_text, re.MULTILINE)
    )
    pins = dict(re.findall(r"^#define\s+BOARD_([A-Z0-9_]+)_PIN_NUM\s+\((\d+)U\)", header_text, re.MULTILINE))
    gpios = dict(re.findall(r"^#define\s+BOARD_([A-Z0-9_]+)_GPIO_NUM\s+\((\d+)U\)", header_text, re.MULTILINE))

    resolved: dict[str, str] = {}
    for lbl, port in ports.items():
        if lbl in pins:
            resolved[lbl] = f"P{port[-1]}{pins[lbl]}"
    for lbl, num in gpios.items():
        resolved[lbl] = f"GPIO{num}"
    return {
        "mcu_name": mcu_match.group(1) if mcu_match else None,
        "spec_sha256": sha_match.group(1) if sha_match else None,
        "ports": ports,
        "pins": pins,
        "gpios": gpios,
        "resolved": resolved,
    }


def test_write_handoff_files_canonical_sha256_and_macro_placement(tmp_path: Path) -> None:
    enet = json.loads(SAMPLE_CLEAN_ENET.read_text(encoding="utf-8"))
    bundle = generate_handoff_bundle(enet, project_name="stm32_v03_pilot")
    out_dir = tmp_path / "handoff_stm32"
    written = write_handoff_files(enet, out_dir, project_name="stm32_v03_pilot")

    hw_path = Path(written["files"]["hardware_spec"])
    h_path = Path(written["files"]["board_pins_h"])
    hw_bytes = hw_path.read_bytes()

    assert b"\r\n" not in hw_bytes
    assert hw_bytes.endswith(b"\n")
    expected_canonical = (json.dumps(bundle["hardware_spec"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    assert hw_bytes == expected_canonical

    actual_sha = hashlib.sha256(hw_bytes).hexdigest()
    assert len(actual_sha) == 64
    assert bundle["spec_sha256"] == actual_sha
    assert written["spec_sha256"] == actual_sha

    header_text = h_path.read_text(encoding="utf-8")
    assert b"\r\n" not in h_path.read_bytes()
    idx_guard = header_text.index("#define BOARD_PINS_H")
    idx_target = header_text.index("/* Target MCU:")
    idx_mcu = header_text.index(f'#define BOARD_PINS_MCU_NAME      "{bundle["hardware_spec"]["mcu"]}"')
    idx_sha = header_text.index(f'#define BOARD_PINS_SPEC_SHA256   "{actual_sha}"')
    idx_first_pin = header_text.index("#define BOARD_UART1_TX_PORT_NAME")
    idx_endif = header_text.index("#endif /* BOARD_PINS_H */")
    assert idx_guard < idx_target < idx_mcu < idx_sha < idx_first_pin < idx_endif


def test_board_pins_h_mcu_v03_conventions_and_c11_compile(tmp_path: Path) -> None:
    stm_enet = json.loads(SAMPLE_CLEAN_ENET.read_text(encoding="utf-8"))
    stm_dir = tmp_path / "stm32"
    stm_res = write_handoff_files(stm_enet, stm_dir, project_name="stm32_v03")
    stm_spec = json.loads((stm_dir / "hardware_spec.json").read_text(encoding="utf-8"))
    stm_h_path = stm_dir / "board_pins.h"
    stm_parsed = _parse_mcu_v03_board_pins(stm_h_path.read_text(encoding="utf-8"))

    assert stm_parsed["mcu_name"] == stm_spec["mcu"]
    assert stm_parsed["spec_sha256"] == stm_res["spec_sha256"]
    assert set(stm_parsed["ports"]) == set(stm_parsed["pins"])
    for p in stm_spec["pins"]:
        assert stm_parsed["resolved"][p["label"]] == p["pin"]

    esp_dir = tmp_path / "esp32"
    esp_res = write_handoff_files(_esp32_sample_enet(), esp_dir, project_name="esp32_v03")
    esp_spec = json.loads((esp_dir / "hardware_spec.json").read_text(encoding="utf-8"))
    esp_h_path = esp_dir / "board_pins.h"
    esp_parsed = _parse_mcu_v03_board_pins(esp_h_path.read_text(encoding="utf-8"))

    assert esp_parsed["mcu_name"] == "ESP32-S3-WROOM-1"
    assert esp_parsed["spec_sha256"] == esp_res["spec_sha256"]
    for p in esp_spec["pins"]:
        assert esp_parsed["resolved"][p["label"]] == p["pin"]

    compiler = shutil.which("gcc") or shutil.which("clang")
    if compiler is None:
        pytest.skip("Neither gcc nor clang found in PATH for standalone C11 compilation")

    for tag, hdr_path, pin_expr in (
        ("stm32", stm_h_path, "BOARD_UART1_TX_PIN_NUM"),
        ("esp32", esp_h_path, "BOARD_UART1_TX_GPIO_NUM"),
    ):
        hdr_obj = hdr_path.parent / f"{tag}_hdr.o"
        proc_hdr = subprocess.run(
            [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-c", "-x", "c", str(hdr_path), "-o", str(hdr_obj)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc_hdr.returncode == 0, f"{compiler} failed on {hdr_path}: {proc_hdr.stderr}"

        probe_c = hdr_path.parent / f"{tag}_probe.c"
        probe_o = hdr_path.parent / f"{tag}_probe.o"
        probe_c.write_text(
            '#include "board_pins.h"\n'
            "const char *probe_mcu(void) { return BOARD_PINS_MCU_NAME; }\n"
            "const char *probe_sha(void) { return BOARD_PINS_SPEC_SHA256; }\n"
            f"unsigned probe_pin(void) {{ return {pin_expr}; }}\n",
            encoding="utf-8",
        )
        proc_probe = subprocess.run(
            [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-c", str(probe_c), "-o", str(probe_o)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc_probe.returncode == 0, f"{compiler} failed on {probe_c}: {proc_probe.stderr}"


def test_verify_firmware_pin_contract_sha256_and_pin_drift(tmp_path: Path) -> None:
    enet = extract_enet_from_project(CASE3_REV_B)
    ho_dir = tmp_path / "ho"
    ho_res = write_handoff_files(enet, ho_dir, project_name="open_io_v03")
    spec_sha = ho_res["spec_sha256"]
    h_path = Path(ho_res["files"]["board_pins_h"])
    orig_h = h_path.read_text(encoding="utf-8")

    # 1. Matching SHA + matching pins -> PASS
    ok_rep = verify_firmware_pin_contract(enet, h_path, mcu_des="U1", expected_spec_sha256=spec_sha)
    assert ok_rep["passed"] is True
    assert ok_rep["verdict"] == "PASS"
    assert ok_rep["spec_sha256_found"] == spec_sha

    # 2. Tampered/stale SHA with valid pins -> FAIL PIN_CONTRACT_SHA256_MISMATCH
    stale_sha = ("0" if spec_sha[0] != "0" else "f") + spec_sha[1:]
    stale_h = tmp_path / "stale_sha_board_pins.h"
    stale_h.write_text(orig_h.replace(spec_sha, stale_sha), encoding="utf-8")
    stale_rep = verify_firmware_pin_contract(enet, stale_h, mcu_des="U1", expected_spec_sha256=spec_sha)
    assert stale_rep["passed"] is False
    assert stale_rep["spec_sha256_found"] == stale_sha
    assert any(f["code"] == "PIN_CONTRACT_SHA256_MISMATCH" for f in stale_rep["findings"])

    # 3. Tampered SHA + pin drift (PA9 -> PA10) -> catches BOTH errors
    drifted_txt = stale_h.read_text(encoding="utf-8").replace(
        "#define BOARD_UART1_TX_PIN_NUM    (9U)",
        "#define BOARD_UART1_TX_PIN_NUM    (10U)",
    )
    drifted_h = tmp_path / "drifted_board_pins.h"
    drifted_h.write_text(drifted_txt, encoding="utf-8")
    drift_rep = verify_firmware_pin_contract(enet, drifted_h, mcu_des="U1", expected_spec_sha256=spec_sha)
    drift_codes = {f["code"] for f in drift_rep["findings"]}
    assert drift_rep["passed"] is False
    assert {"PIN_CONTRACT_SHA256_MISMATCH", "PIN_NUMBER_MISMATCH"}.issubset(drift_codes)

    # 4. Missing BOARD_PINS_SPEC_SHA256 macro: fails when expected_spec_sha256 is explicitly given,
    #    and stays backward-compatible PASS when expected_spec_sha256 is omitted.
    legacy_lines = [ln for ln in orig_h.splitlines() if "BOARD_PINS_SPEC_SHA256" not in ln]
    legacy_h = tmp_path / "legacy_board_pins.h"
    legacy_h.write_text("\n".join(legacy_lines) + "\n", encoding="utf-8")

    legacy_compat = verify_firmware_pin_contract(enet, legacy_h, mcu_des="U1")
    assert legacy_compat["passed"] is True
    assert legacy_compat["spec_sha256_found"] is None

    legacy_strict = verify_firmware_pin_contract(enet, legacy_h, mcu_des="U1", expected_spec_sha256=spec_sha)
    assert legacy_strict["passed"] is False
    assert legacy_strict["spec_sha256_found"] is None
    assert any(f["code"] == "PIN_CONTRACT_SHA256_MISSING" for f in legacy_strict["findings"])


def test_export_mechanical_envelope_geometry_holes_and_height_bounds() -> None:
    # 1. Real .eprj3 4-layer industrial signoff board
    env_case4 = export_mechanical_envelope(CASE4_AFTER)
    for key in (
        "project",
        "pcb_thickness_mm",
        "board_mm",
        "outline_mm",
        "mounting_holes_mm",
        "tall_components_mm",
        "edge_connectors_mm",
    ):
        assert key in env_case4
    assert env_case4["pcb_thickness_mm"] == 1.6
    assert abs(env_case4["board_mm"]["length_mm"] - 60.96) < 0.05
    assert abs(env_case4["board_mm"]["width_mm"] - 38.1) < 0.05
    assert len(env_case4["outline_mm"]) == 4
    assert any(tc["ref"] == "RLY1" and tc["height_mm"] >= 15.0 for tc in env_case4["tall_components_mm"])
    assert len(env_case4["edge_connectors_mm"]) >= 2

    # 2. Synthetic ParsedPcb with 4 corner M3 mounting holes, tall parts, flat passives, and 4-edge connectors
    pcb = ParsedPcb(
        title="mech_ctrl_v1",
        uuid="mech_uuid_01",
        board_bbox=(100.0, 200.0, 4100.0, 3200.0),
        board_outline=[(100.0, 200.0), (4100.0, 200.0), (4100.0, 3200.0), (100.0, 3200.0)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={"GND", "VDD24V"},
        components={
            "MH1": PcbComponent("c1", "MH1", 1, 300.0, 400.0, 0.0, "M3_HOLE", "M3_NPTH", bbox=(230, 330, 370, 470)),
            "MH2": PcbComponent("c2", "MH2", 1, 3900.0, 400.0, 0.0, "M3_HOLE", "M3_NPTH", bbox=(3830, 330, 3970, 470)),
            "MH3": PcbComponent("c3", "MH3", 1, 3900.0, 3000.0, 0.0, "M3_HOLE", "M3_NPTH", bbox=(3830, 2930, 3970, 3070)),
            "MH4": PcbComponent("c4", "MH4", 1, 300.0, 3000.0, 0.0, "M3_HOLE", "M3_NPTH", bbox=(230, 2930, 370, 3070)),
            "RLY1": PcbComponent("c5", "RLY1", 1, 3200.0, 1200.0, 0.0, "RELAY_4P", "HF32F", bbox=(3000, 1050, 3400, 1350)),
            "C10": PcbComponent("c6", "C10", 1, 900.0, 1200.0, 0.0, "CAP-SMD_BD6.3", "RV63V47M6X8", bbox=(770, 1070, 1030, 1330)),
            "L1": PcbComponent("c7", "L1", 1, 1400.0, 1200.0, 0.0, "IND-SMD_6X6", "SWPA6045S100MT", bbox=(1280, 1080, 1520, 1320)),
            "R1": PcbComponent("c8", "R1", 1, 1800.0, 1500.0, 0.0, "R0603", "0603WAF1002T5E", bbox=(1745, 1470, 1855, 1530)),
            "CN1": PcbComponent("c9", "CN1", 1, 240.0, 1700.0, 90.0, "TYPE-C-16P", "TYPE-C-31-M-12", bbox=(140, 1520, 340, 1880)),
            "CN2": PcbComponent("c10", "CN2", 1, 2100.0, 3060.0, 180.0, "RJ45", "HR911105A", bbox=(1800, 2860, 2400, 3180)),
        },
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
        footprint_holes=[(2100.0, 1700.0, 2226.0, 1826.0)],
    )
    env_pcb = export_mechanical_envelope(pcb, stackup="JLC04121H-7628")
    assert env_pcb["project"] == "mech_ctrl_v1"
    assert env_pcb["pcb_thickness_mm"] == 1.2
    assert env_pcb["board_mm"] == {"length_mm": 101.6, "width_mm": 76.2}
    assert env_pcb["outline_mm"] == [[0.0, 0.0], [101.6, 0.0], [101.6, 76.2], [0.0, 76.2]]
    assert len(env_pcb["mounting_holes_mm"]) == 5
    for hole in env_pcb["mounting_holes_mm"]:
        assert 0.0 < hole["x_mm"] < env_pcb["board_mm"]["length_mm"]
        assert 0.0 < hole["y_mm"] < env_pcb["board_mm"]["width_mm"]
        assert 2.0 <= hole["diameter_mm"] <= 5.0

    tall_refs = [tc["ref"] for tc in env_pcb["tall_components_mm"]]
    assert "RLY1" in tall_refs and "C10" in tall_refs and "L1" in tall_refs
    assert "R1" not in tall_refs
    heights = [tc["height_mm"] for tc in env_pcb["tall_components_mm"]]
    assert heights == sorted(heights, reverse=True)
    assert all(h >= 2.5 for h in heights)

    conn_edges = {ec["ref"]: ec["edge"] for ec in env_pcb["edge_connectors_mm"]}
    assert conn_edges == {"CN1": "WEST", "CN2": "NORTH"}

    # 3. BoardPlan & dict variants produce clean JSON-serializable envelope
    plan = load_board_plan(PLAN_555)
    env_plan = export_mechanical_envelope(plan, project_name="ne555_timer")
    assert env_plan["project"] == "ne555_timer"
    assert env_plan["pcb_thickness_mm"] == 1.6
    assert env_plan["board_mm"]["length_mm"] > 0 and env_plan["board_mm"]["width_mm"] > 0
    assert any(c["ref"] == "J1" for c in env_plan["edge_connectors_mm"])
    assert json.loads(json.dumps(env_plan)) == env_plan

    # 4. Design JSON path & explicit mechanical dict
    env_design = export_mechanical_envelope(CASE3_REV_B.parent / "design_rev_b.json")
    assert env_design["project"] == "open_io_module_rev_b"
    assert env_design["board_mm"] == {"length_mm": 40.64, "width_mm": 22.86}
    assert any(c["ref"] == "J1" and c["edge"] == "WEST" for c in env_design["edge_connectors_mm"])

    env_explicit = export_mechanical_envelope(
        {
            "project": "custom_enclosure_ctrl",
            "stackup": "JLC04101H-3313",
            "outline_mm": [[10.0, 20.0], [110.0, 20.0], [110.0, 90.0], [10.0, 90.0]],
            "mounting_holes_mm": [{"ref": "MH1", "x_mm": 15.0, "y_mm": 25.0, "diameter_mm": 3.2}],
            "tall_components_mm": [{"ref": "K1", "x_mm": 60.0, "y_mm": 55.0, "height_mm": 15.5}],
            "edge_connectors_mm": [{"ref": "J1", "x_mm": 12.0, "y_mm": 55.0, "height_mm": 8.5}],
        }
    )
    assert env_explicit["pcb_thickness_mm"] == 1.0
    assert env_explicit["board_mm"] == {"length_mm": 100.0, "width_mm": 70.0}
    assert env_explicit["outline_mm"] == [[0.0, 0.0], [100.0, 0.0], [100.0, 70.0], [0.0, 70.0]]
    assert env_explicit["mounting_holes_mm"][0]["x_mm"] == 5.0
    assert env_explicit["mounting_holes_mm"][0]["y_mm"] == 5.0
    assert env_explicit["edge_connectors_mm"][0]["edge"] == "WEST"
    assert env_explicit["tall_components_mm"][0]["height_mm"] == 15.5
