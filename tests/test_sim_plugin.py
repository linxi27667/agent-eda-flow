"""Wave 8.0 Optional Circuit Simulation & Electrical Audit Engine tests."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from agent_eda_flow.eprj3_parser import ParsedPcb, PcbTrack
from agent_eda_flow.plugins.sim_suite import (
    SIM_SUITE_SCHEMA,
    discover_simulatable_blocks,
    doctor_sim,
    find_sim_ngspice,
    render_sim_html_report,
    run_ngspice_block,
    run_sim_suite,
)
from agent_eda_flow.spice_verify import check_deck_safety

REPO_ROOT = Path(__file__).resolve().parents[1]
CASE1_DIR = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
CASE3_REV_A = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_a"
CASE3_REV_B = REPO_ROOT / "examples" / "case3-industrial-io-spice-handoff" / "rev_b"

HAS_NGSPICE = find_sim_ngspice() is not None


def _write_enet(tmp_path: Path, name: str, components: dict) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"components": components}, indent=2), encoding="utf-8")
    return path


def _comp(
    des: str,
    val: str,
    pins: dict[str, tuple[str, str]],
    *,
    fp: str = "0603",
    mpn: str = "",
) -> dict:
    return {
        "props": {
            "Designator": des,
            "Value": val,
            "Manufacturer Part": mpn,
            "FootprintName": fp,
            "Add into BOM": "yes",
        },
        "pinInfoMap": {pno: {"name": pname, "net": net} for pno, (pname, net) in pins.items()},
    }


# ---------------------------------------------------------------------------
# 1. Doctor & ngspice Discovery
# ---------------------------------------------------------------------------


def test_doctor_sim_contract_and_explicit_empty_bin():
    doc = doctor_sim()
    assert isinstance(doc["available"], bool)
    assert set(doc["supported_analyses"]) == {"op", "tran", "ac", "analytical_dc_rc_power_thermal"}
    assert isinstance(doc["install_hint"], str) and doc["install_hint"]
    if doc["available"]:
        assert doc["binary"] is not None
        assert Path(doc["binary"]).is_file()
        assert doc["version"] is not None

    # Explicit empty string must disable ngspice discovery cleanly.
    assert find_sim_ngspice("") is None
    doc_off = doctor_sim(ngspice_bin="")
    assert doc_off["available"] is False
    assert doc_off["binary"] is None
    assert doc_off["version"] is None


# ---------------------------------------------------------------------------
# 2. Voltage Divider: Exact DC + Over-Wattage 0402 Fault Injection
# ---------------------------------------------------------------------------


def test_voltage_divider_nominal_and_over_wattage_fault(tmp_path: Path):
    # Healthy 12V -> 10k / 10k (0603) divider: Vmid = 6.0V, I = 0.6 mA, P = 3.6 mW (3.6% of 100 mW)
    good_enet = _write_enet(
        tmp_path,
        "good_div.enet",
        {
            "r1": _comp("R1", "10kΩ", {"1": ("1", "VCC12V"), "2": ("2", "VSENSE")}, fp="R0603"),
            "r2": _comp("R2", "10kΩ", {"1": ("1", "VSENSE"), "2": ("2", "GND")}, fp="R0603"),
        },
    )
    res_good = run_sim_suite(good_enet)
    assert res_good["schema"] == SIM_SUITE_SCHEMA
    divs = [b for b in res_good["blocks"] if b["type"] == "voltage_divider"]
    assert len(divs) == 1
    blk = divs[0]
    assert check_deck_safety(blk["spice_deck"]) == []
    assert blk["analytical"]["v_mid_v"] == pytest.approx(6.0, rel=1e-4)
    assert blk["analytical"]["i_div_ma"] == pytest.approx(0.6, rel=1e-3)
    assert blk["analytical"]["p_top_mw"] == pytest.approx(3.6, rel=1e-2)

    if HAS_NGSPICE:
        assert res_good["ngspice_available"] is True
        assert res_good["verdict"] == "PASS"
        assert res_good["exit_code"] == 0
        assert blk["spice"]["status"] == "MEASURED"
        assert blk["spice"]["dc_vout"] == pytest.approx(6.0, rel=1e-3)
        assert len(blk["spice"]["tran_points"]) >= 10

    # Faulty 24V -> 100R / 100R in 0402 (rated 63 mW): I = 120 mA, P = 1.44 W each -> ERROR / FAIL (1)
    bad_enet = _write_enet(
        tmp_path,
        "burned_div.enet",
        {
            "r1": _comp("R1", "100Ω", {"1": ("1", "VDD24V"), "2": ("2", "VSENSE_HOT")}, fp="R0402"),
            "r2": _comp("R2", "100Ω", {"1": ("1", "VSENSE_HOT"), "2": ("2", "GND")}, fp="R0402"),
        },
    )
    res_bad = run_sim_suite(bad_enet)
    assert res_bad["verdict"] == "FAIL"
    assert res_bad["exit_code"] == 1
    err_codes = {f["code"] for f in res_bad["findings"] if f["severity"] == "ERROR"}
    assert "RESISTOR_OVER_WATTAGE" in err_codes


# ---------------------------------------------------------------------------
# 3. RC Low-Pass Filter: Analytical + Real ngspice Transient & AC Bode Check
# ---------------------------------------------------------------------------


def test_rc_lowpass_1k_100nf_analytical_and_live_ngspice(tmp_path: Path):
    enet_path = _write_enet(
        tmp_path,
        "rc_lpf.enet",
        {
            "r1": _comp("R1", "1kΩ", {"1": ("1", "VCC3V3"), "2": ("2", "LPF_OUT")}, fp="R0603"),
            "c1": _comp("C1", "100nF", {"1": ("1", "LPF_OUT"), "2": ("2", "GND")}, fp="C0603"),
        },
    )
    res = run_sim_suite(enet_path)
    rcs = [b for b in res["blocks"] if b["type"] == "rc_filter"]
    assert len(rcs) == 1
    rc = rcs[0]
    assert check_deck_safety(rc["spice_deck"]) == []

    expected_fc = 1591.5494
    assert rc["analytical"]["fc_hz"] == pytest.approx(expected_fc, rel=1e-3)
    assert rc["analytical"]["tau_s"] == pytest.approx(100e-6, rel=1e-3)
    assert rc["analytical"]["rise_time_10_90_s"] == pytest.approx(220e-6, rel=1e-3)

    if HAS_NGSPICE:
        assert res["ngspice_available"] is True
        assert res["verdict"] == "PASS"
        assert res["exit_code"] == 0
        assert "(real)" in res["engine"]
        sp = rc["spice"]
        assert sp["status"] == "MEASURED"
        assert len(sp["tran_points"]) >= 10
        assert len(sp["ac_points"]) >= 10
        assert sp["measured_fc_hz"] is not None
        assert abs(sp["measured_fc_hz"] - expected_fc) / expected_fc < 0.08
        assert sp["measured_t63_s"] is not None
        assert abs(sp["measured_t63_s"] - 100e-6) / 100e-6 < 0.10


# ---------------------------------------------------------------------------
# 4. LED Over-Current / Burned 0402 Resistor & Diode Branch Detection
# ---------------------------------------------------------------------------


def test_led_overcurrent_and_burned_0402_resistor(tmp_path: Path):
    # 5V -> 10R (0402, 63mW) -> LED -> GND => If = (5 - 2)/10 = 300 mA (>25mA), P = 0.90 W (>> 63mW)
    bad_led = _write_enet(
        tmp_path,
        "burned_led.enet",
        {
            "r1": _comp("R1", "10Ω", {"1": ("1", "VBUS5V"), "2": ("2", "LED_A")}, fp="R0402"),
            "d1": _comp("D1", "RED", {"1": ("A", "LED_A"), "2": ("K", "GND")}, fp="LED0603"),
        },
    )
    res = run_sim_suite(bad_led)
    assert res["verdict"] == "FAIL"
    assert res["exit_code"] == 1
    codes = {f["code"] for f in res["findings"] if f["severity"] == "ERROR"}
    assert "LED_OVERCURRENT" in codes
    assert "RESISTOR_OVER_WATTAGE" in codes

    # Healthy Schottky branch using APPROVED_MODEL_REGISTRY D_SCHOTTKY card
    ok_schottky = _write_enet(
        tmp_path,
        "schottky.enet",
        {
            "r1": _comp("R1", "1kΩ", {"1": ("1", "VCC5V"), "2": ("2", "DIODE_A")}, fp="R0603"),
            "d1": _comp("D1", "SS34", {"1": ("A", "DIODE_A"), "2": ("K", "GND")}, fp="SMA", mpn="SS34"),
        },
    )
    res_ok = run_sim_suite(ok_schottky)
    branches = [b for b in res_ok["blocks"] if b["type"] == "led_or_diode_branch"]
    assert len(branches) == 1
    assert branches[0]["analytical"]["diode_kind"] == "schottky"
    assert ".model D_SCHOTTKY" in branches[0]["spice_deck"]
    assert check_deck_safety(branches[0]["spice_deck"]) == []
    if HAS_NGSPICE:
        assert res_ok["verdict"] == "PASS"
        assert branches[0]["spice"]["status"] == "MEASURED"
        assert branches[0]["spice"]["dc_current_ma"] == pytest.approx(4.7, abs=0.4)


# ---------------------------------------------------------------------------
# 5. Power Rail PDN / LDO Thermal & PCB Differential Pair Skew
# ---------------------------------------------------------------------------


def test_ldo_thermal_pdn_and_pcb_diff_skew():
    enet = {
        "components": {
            "u1": _comp(
                "U1",
                "AMS1117-3.3",
                {"1": ("GND", "GND"), "2": ("VOUT", "VCC3V3"), "3": ("VIN", "VCC12V")},
                fp="SOT-223",
                mpn="AMS1117-3.3",
            ),
            "c1": _comp("C1", "10uF", {"1": ("1", "VCC3V3"), "2": ("2", "GND")}, fp="C0805"),
            "c2": _comp("C2", "100nF", {"1": ("1", "VCC3V3"), "2": ("2", "GND")}, fp="C0603"),
        }
    }
    pcb = ParsedPcb(
        title="skew_test",
        uuid="u1",
        board_bbox=(0.0, 0.0, 2000.0, 1000.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {"name": "Top"}, 15: {"name": "Inner1"}},
        nets={"USB_P", "USB_N", "CLK_SIG"},
        components={},
        tracks=[
            PcbTrack("t1", "USB_P", 1, 0.0, 0.0, 1000.0, 0.0, 6.0),  # 1.0 in microstrip -> 152 ps
            PcbTrack("t2", "USB_N", 1, 0.0, 50.0, 500.0, 50.0, 6.0),  # 0.5 in microstrip -> 76 ps (skew 76 ps!)
            PcbTrack("t3", "CLK_SIG", 15, 0.0, 100.0, 1000.0, 100.0, 6.0),  # 1.0 in stripline -> 170 ps
        ],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    blocks = discover_simulatable_blocks(enet, pcb=pcb)
    pdn = next(b for b in blocks if b["type"] == "power_rail_summary")
    assert pdn["analytical"]["total_decoupling_uf"] == pytest.approx(10.1, rel=1e-3)
    assert len(pdn["analytical"]["ldo_thermal_estimates"]) == 1
    assert any(f["code"] == "LDO_THERMAL_RISE_HIGH" for f in pdn["findings"])

    timing = next(b for b in blocks if b["type"] == "pcb_timing_estimate")
    assert timing["analytical"]["max_delay_ps"] == pytest.approx(152.0, abs=20.0)
    assert len(timing["analytical"]["diff_pairs"]) == 1
    pair = timing["analytical"]["diff_pairs"][0]
    assert pair["skew_ps"] == pytest.approx(76.0, rel=1e-2)
    assert any(f["code"] == "DIFF_PAIR_SKEW_HIGH" for f in timing["findings"])


# ---------------------------------------------------------------------------
# 6. Anti-Fabrication: Missing ngspice Honest Degradation & Deck Safety
# ---------------------------------------------------------------------------


def test_missing_ngspice_honest_unmeasured_no_fake_waveforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.delenv("AGENT_EDA_NGSPICE", raising=False)

    enet_path = _write_enet(
        tmp_path,
        "rc_only.enet",
        {
            "r1": _comp("R1", "1kΩ", {"1": ("1", "VCC3V3"), "2": ("2", "RC_NODE")}, fp="R0603"),
            "c1": _comp("C1", "100nF", {"1": ("1", "RC_NODE"), "2": ("2", "GND")}, fp="C0603"),
        },
    )

    # Auto mode without ngspice -> analytical runs, top-level UNMEASURED (2), zero fabricated waveforms
    res_auto = run_sim_suite(enet_path, mode="auto", ngspice_bin="")
    assert res_auto["ngspice_available"] is False
    assert res_auto["verdict"] == "UNMEASURED"
    assert res_auto["exit_code"] == 2
    assert res_auto["engine"] == "analytical-only (ngspice not found)"
    rc = next(b for b in res_auto["blocks"] if b["type"] == "rc_filter")
    assert rc["analytical"]["fc_hz"] == pytest.approx(1591.5494, rel=1e-3)
    assert rc["spice"]["status"] == "UNMEASURED"
    assert rc["spice"]["tran_points"] == []
    assert rc["spice"]["ac_points"] == []
    assert rc["spice"]["measured_fc_hz"] is None
    assert rc["spice"]["measured_t63_s"] is None

    # HTML report shows explicit UNMEASURED notice and zero fake <svg> waveform curves
    html_text = render_sim_html_report(res_auto)
    assert "UNMEASURED" in html_text
    assert "<svg" not in html_text

    # Explicit spice mode without ngspice -> UNMEASURED (2)
    res_spice = run_sim_suite(enet_path, mode="spice", ngspice_bin="")
    assert res_spice["verdict"] == "UNMEASURED"
    assert res_spice["exit_code"] == 2

    # Analytical mode -> explicitly skips SPICE, still returns zero fake waveforms
    res_ana = run_sim_suite(enet_path, mode="analytical")
    assert res_ana["verdict"] == "PASS"
    assert res_ana["exit_code"] == 0
    rc_ana = next(b for b in res_ana["blocks"] if b["type"] == "rc_filter")
    assert rc_ana["spice"]["status"] == "UNMEASURED"
    assert rc_ana["spice"]["tran_points"] == []
    assert rc_ana["spice"]["ac_points"] == []


def test_unsafe_deck_rejected_by_run_ngspice_block():
    unsafe_block = {
        "id": "unsafe_1",
        "type": "rc_filter",
        "spice_applicable": True,
        "spice_deck": "* bad\n.include /etc/passwd\nR1 a 0 1k\n.end\n",
        "_spice_cfg": {"analyses": ["op"], "src_node": "a", "out_node": "a", "v_stim": 3.3},
    }
    sp = run_ngspice_block(unsafe_block)
    assert sp["status"] == "ERROR"
    assert sp["executed"] is False
    assert "UNSAFE_SPICE_DECK" in sp["reason"]


# ---------------------------------------------------------------------------
# 7. Real Repository `.eprj3` Integration Tests + Zero-CDN HTML Verification
# ---------------------------------------------------------------------------


def _assert_zero_external_cdn(html_text: str) -> None:
    ext_tags = re.findall(r"<(?:script|link)[^>]*(?:src|href)\s*=\s*['\"]https?://", html_text, re.IGNORECASE)
    assert ext_tags == [], f"Found prohibited external CDN tags: {ext_tags}"


def test_real_case1_555_breath_led_integration_and_html(tmp_path: Path):
    html_out = tmp_path / "sim_report.html"
    res = run_sim_suite(CASE1_DIR, html_out=html_out)

    assert res["schema"] == SIM_SUITE_SCHEMA
    btypes = {b["type"] for b in res["blocks"]}
    assert "rc_filter" in btypes
    assert "led_or_diode_branch" in btypes
    assert "power_rail_summary" in btypes

    assert html_out.is_file()
    html_text = html_out.read_text(encoding="utf-8")
    _assert_zero_external_cdn(html_text)

    if HAS_NGSPICE:
        assert res["verdict"] == "PASS"
        assert res["exit_code"] == 0
        assert res["metrics"]["spice_verified_blocks"] == 3
        rc = next(b for b in res["blocks"] if b["type"] == "rc_filter")
        # R3 = 47k, C1 = 10uF -> fc = 0.3386 Hz, tau = 0.47 s
        assert rc["spice"]["measured_fc_hz"] == pytest.approx(0.3386, rel=0.05)
        assert rc["spice"]["measured_t63_s"] == pytest.approx(0.47, rel=0.05)
        assert "<svg" in html_text
        assert "Transient Step Response" in html_text
        assert "AC Bode Magnitude" in html_text


def test_real_case3_industrial_io_rev_a_and_rev_b_integration(tmp_path: Path):
    out_a = tmp_path / "rev_a_out"
    res_a = run_sim_suite(CASE3_REV_A, out_dir=out_a)
    res_b = run_sim_suite(CASE3_REV_B, focus_net="MCU_ADC0")

    # rev_a should discover voltage_divider (R1/R2 + C1=100nF), power_rail_summary, pcb_timing_estimate
    btypes_a = {b["type"] for b in res_a["blocks"]}
    assert {"voltage_divider", "power_rail_summary", "pcb_timing_estimate"}.issubset(btypes_a)
    div_a = next(b for b in res_a["blocks"] if b["type"] == "voltage_divider")
    assert div_a["analytical"]["v_mid_v"] == pytest.approx(2.181818, rel=1e-4)
    assert div_a["analytical"]["fc_hz"] == pytest.approx(175.0704, rel=1e-3)

    # focus_net="MCU_ADC0" filters to MCU_ADC0-touching blocks; rev_b has C1=1uF -> fc = 17.507 Hz
    div_b = next(b for b in res_b["blocks"] if b["type"] == "voltage_divider")
    assert div_b["analytical"]["fc_hz"] == pytest.approx(17.5070, rel=1e-3)

    # Artifacts written cleanly with zero external CDN URLs
    html_file = Path(res_a["artifacts"]["html_report"])
    json_file = Path(res_a["artifacts"]["json_report"])
    assert html_file.is_file() and json_file.is_file()
    html_text = html_file.read_text(encoding="utf-8")
    _assert_zero_external_cdn(html_text)

    if HAS_NGSPICE:
        assert res_a["verdict"] == "PASS" and res_a["exit_code"] == 0
        assert res_b["verdict"] == "PASS" and res_b["exit_code"] == 0
        assert div_a["spice"]["dc_vout"] == pytest.approx(2.181818, rel=1e-3)
        assert div_a["spice"]["measured_fc_hz"] == pytest.approx(175.0704, rel=0.05)
        assert div_b["spice"]["measured_fc_hz"] == pytest.approx(17.5070, rel=0.05)
        assert "<svg" in html_text
