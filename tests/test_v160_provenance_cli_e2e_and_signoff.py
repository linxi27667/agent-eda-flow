"""`v1.6.0` Provenance, True Full-Stack Tapeout Sign-Off, Context-Aware Gates & Real CLI E2E Suite.

Covers the real-user CLI gaps (U1–U5) so false-green passes on stale or ERC/LINT-broken boards are impossible:
  1. Real CLI subprocess E2E (`disk sch_spec.json` -> `sch-build` -> `workflow-check` -> `auto-layout --with-ground-stitch`
     -> `tapeout-signoff --report-md`): verifies stdout JSON schemas, `summary` counts, `all_gates_passed`, `gate_summary`,
     context-aware conditional gates (`pi-audit` / `impedance+signoff`), and `SIGNOFF_SUMMARY.md` generation;
  2. Anti-false-green & provenance protection:
     - Older `generator.version = "1.1.0"` and modified `agent_sch_spec.json` trigger `stale` / `spec_drift` warnings
       on both JSON and `stderr`, are never overwritten by downstream PCB stages, and fail under `--strict-freshness`;
     - A board with clean PCB LVS (`lvs_error_count == 0`) but broken schematic ERC (`ERC > 0`) MUST FAIL default
       `tapeout-signoff` (`verdict == "FAIL"`, `exit_code == 1`, `EPRJ3_ERC_ERROR`), while `--lvs-only` stays opt-in;
  3. Documentation guard: `SKILL.md` carries the mandatory-vs-optional command matrix and `AGENTS.md` encodes the
     cross-version freshness rule.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from agent_eda_flow import __version__ as PKG_VERSION
from agent_eda_flow.provenance import MANIFEST_FILENAME, SPEC_FILENAME

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_eda_flow.cli", *cli_args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _sample_industrial_spec() -> dict:
    return {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "V160_CLI_E2E_Industrial_IO",
        "board": {"width_mil": 3600, "height_mil": 2800, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": [
            "01_24V防浪涌与5V_3V3电源树",
            "02_STM32F103CBT6主控与调试口",
            "03_隔离RS485与继电器输出",
        ],
        "block_instances": [
            {"block_id": "ind.power.24v_surge_entry", "sheet": 1},
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1},
            {"block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv", "sheet": 1},
            {
                "block_id": "mcu.stm32_core_minsys",
                "sheet": 2,
                "port_bindings": {
                    "VDD_3V3": "VDD3V3",
                    "GND": "GND",
                    "RLY_0": "MCU_RELAY0_EN",
                    "DI_0": "NC",
                    "DI_1": "NC",
                    "UART1_TX": "NC",
                    "UART1_RX": "NC",
                    "I2C1_SCL": "NC",
                    "I2C1_SDA": "NC",
                    "SPI1_CS": "NC",
                    "SPI1_SCK": "NC",
                    "SPI1_MISO": "NC",
                    "SPI1_MOSI": "NC",
                    "ADC_IN0": "NC",
                    "DO_0": "NC",
                    "DO_1": "NC",
                    "CAN_TX": "NC",
                    "CAN_RX": "NC",
                },
            },
            {"block_id": "ind.bus.rs485_thvd1410", "sheet": 3},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 0, "sheet": 3},
        ],
    }


def test_v160_real_cli_subprocess_disk_spec_to_full_stack_signoff_and_card(tmp_path: Path):
    """Real CLI subprocess path from disk spec JSON -> sch-build -> workflow-check -> auto-layout -> tapeout-signoff."""
    spec_path = tmp_path / "sch_spec.json"
    spec_path.write_text(json.dumps(_sample_industrial_spec(), ensure_ascii=False, indent=2), encoding="utf-8")
    board_dir = tmp_path / "v160_board"
    card_md = tmp_path / "SIGNOFF_SUMMARY.md"

    # 1. sch-build via CLI subprocess
    p_sch = _run_cli("sch-build", "--spec", str(spec_path), "--out-dir", str(board_dir))
    assert p_sch.returncode == 0, p_sch.stderr + "\n" + p_sch.stdout
    sb = json.loads(p_sch.stdout)
    assert sb["ok"] is True
    assert sb["generator"]["tool"] == "agent-eda-flow"
    assert sb["generator"]["version"] == PKG_VERSION
    assert len(sb["generator"]["spec_sha256"]) == 64
    assert sb["summary"]["total_parts"] == sb["part_count"] and sb["summary"]["total_parts"] > 40
    assert sb["summary"]["sheets"] == 3
    assert sb["summary"]["total_pins"] > 100
    assert sb["summary"]["total_nets"] > 10
    assert sb["summary"]["total_wires"] > 50
    assert sb["summary"]["erc_errors"] == 0
    assert sb["summary"]["lint_score"] == 100
    assert (board_dir / MANIFEST_FILENAME).is_file()

    # Verify .eprj3 index also carries config.agent_eda_flow stamp
    eprj3_idx = next(board_dir.glob("*.eprj3"))
    idx_data = json.loads(eprj3_idx.read_text(encoding="utf-8"))
    assert idx_data["config"]["agent_eda_flow"]["version"] == PKG_VERSION

    # 2. workflow-check via CLI subprocess -> fresh + context-aware conditional gates
    p_wf = _run_cli("workflow-check", "--path", str(board_dir))
    assert p_wf.returncode == 0, p_wf.stderr
    wf = json.loads(p_wf.stdout)
    assert wf["provenance"]["fresh"] is True
    assert wf["stale_warnings"] == []
    gate_names = {g["gate"] for g in wf["conditional_gates_recommended"]}
    assert "pi-audit" in gate_names
    assert "impedance+signoff" in gate_names

    # 3. auto-layout --with-ground-stitch via CLI subprocess
    p_al = _run_cli(
        "auto-layout",
        "--legacy-auto",
        "--path",
        str(board_dir),
        "--grid",
        "12.0",
        "--seed",
        "6",
        "--with-ground-stitch",
    )
    assert p_al.returncode == 0, p_al.stderr + "\n" + p_al.stdout
    al = json.loads(p_al.stdout)
    assert al["ok"] is True
    assert al["provenance"]["fresh"] is True
    assert al["stale_warnings"] == []
    assert al["ground_stitch"]["ok"] is True
    so = al["signoff"]
    assert so["all_gates_passed"] is True
    assert so["pcb_side_gates_passed"] is True
    assert so["pcb_10gate_passed"] is True
    assert so["erc_errors"] == 0
    assert so["lint_score"] == 100
    assert so["drc_errors"] == 0
    assert so["drc_score"] >= 98
    assert so["netcheck_ok"] is True
    assert "all=PASS" in so["gate_summary"]

    # 4. tapeout-signoff via CLI subprocess (full-stack default + Markdown card)
    p_ts = _run_cli("tapeout-signoff", "--path", str(board_dir), "--report-md", str(card_md))
    assert p_ts.returncode == 0, p_ts.stderr + "\n" + p_ts.stdout
    ts = json.loads(p_ts.stdout)
    assert ts["passed"] is True
    assert ts["verdict"] == "PASS"
    assert ts["findings"] == []
    s = ts["summary"]
    assert s["full_stack_gates_checked"] is True
    assert s["all_gates_passed"] is True
    assert s["erc_errors"] == 0
    assert s["lint_score"] == 100
    assert s["drc_errors"] == 0
    assert s["drc_score"] >= 98
    assert s["netcheck_ok"] is True
    assert s["pcb_10gate_passed"] is True
    assert s["double_reload_idempotent"] is True
    assert s["artifact_fresh"] is True
    assert "PASS |" in s["gate_summary"]

    assert card_md.is_file()
    card_txt = card_md.read_text(encoding="utf-8")
    assert "Spec SHA-256" in card_txt
    assert "Double-Reload Disk Parity" in card_txt
    assert "`PASS`" in card_txt


def test_v160_stale_artifact_spec_drift_and_erc_false_green_rejected(tmp_path: Path):
    """Stale v1.1 manifests, spec drift, and ERC-broken projects MUST NOT silently pass tapeout-signoff."""
    spec_path = tmp_path / "sch_spec.json"
    spec_path.write_text(json.dumps(_sample_industrial_spec(), ensure_ascii=False, indent=2), encoding="utf-8")
    board_dir = tmp_path / "stale_board"

    assert _run_cli("sch-build", "--spec", str(spec_path), "--out-dir", str(board_dir)).returncode == 0
    assert _run_cli("auto-layout", "--legacy-auto", "--path", str(board_dir), "--grid", "12.0", "--seed", "6").returncode == 0

    # 1. Downgrade generator version to v1.1.0 + mutate on-disk spec to simulate stale artifact + spec drift
    manifest_p = board_dir / MANIFEST_FILENAME
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    manifest["generator"]["version"] = "1.1.0"
    manifest_p.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    on_disk_spec_p = board_dir / SPEC_FILENAME
    on_disk_spec = json.loads(on_disk_spec_p.read_text(encoding="utf-8"))
    on_disk_spec["board_name"] = "Drifted_After_Build"
    on_disk_spec_p.write_text(json.dumps(on_disk_spec, ensure_ascii=False, indent=2), encoding="utf-8")

    # Downstream pcb-route MUST emit stale + spec_drift warnings on stderr AND preserve generator.version = "1.1.0"
    p_rt = _run_cli("pcb-route", "--legacy-auto", "--path", str(board_dir), "--grid", "12.0")
    assert p_rt.returncode == 0, p_rt.stderr
    rt = json.loads(p_rt.stdout)
    assert rt["provenance"]["stale"] is True
    assert rt["provenance"]["spec_drift"] is True
    assert any("v1.1.0" in w for w in rt["stale_warnings"])
    assert any("spec_sha256" in w for w in rt["stale_warnings"])
    assert "v1.1.0" in p_rt.stderr
    assert json.loads(manifest_p.read_text(encoding="utf-8"))["generator"]["version"] == "1.1.0"

    # Default tapeout-signoff (strict_freshness=True by default!) MUST FAIL on stale v1.1.0 + spec drift
    p_default_stale = _run_cli("tapeout-signoff", "--path", str(board_dir))
    assert p_default_stale.returncode == 1
    ts_default_stale = json.loads(p_default_stale.stdout)
    assert ts_default_stale["verdict"] == "FAIL"
    assert any(f["code"] == "STALE_ARTIFACT" for f in ts_default_stale["findings"])

    # Also test legacy v1.1–v1.5 build (has agent_sch_spec.json, no manifest & no .eprj3 config stamp) -> MUST FAIL by default!
    manifest_p.unlink()
    eprj3_idx = next(board_dir.glob("*.eprj3"))
    idx_obj = json.loads(eprj3_idx.read_text(encoding="utf-8"))
    idx_obj.get("config", {}).pop("agent_eda_flow", None)
    eprj3_idx.write_text(json.dumps(idx_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    p_legacy = _run_cli("tapeout-signoff", "--path", str(board_dir))
    assert p_legacy.returncode == 1
    ts_legacy = json.loads(p_legacy.stdout)
    assert ts_legacy["verdict"] == "FAIL"
    assert ts_legacy["provenance"]["reason"] == "legacy_agent_build_without_manifest"
    assert any(f["code"] == "STALE_ARTIFACT" for f in ts_legacy["findings"])

    # 2. Simulate a stale v1.1 project whose spec lacks NC declarations for unused MCU pins
    #    (keeps PCB LVS 100% clean while triggering real schematic E001 ERC errors!)
    for pt in on_disk_spec.get("parts") or []:
        pins = pt.get("pins") or {}
        for pno in [k for k, v in pins.items() if str(v).upper() == "NC"]:
            del pins[pno]
    on_disk_spec_p.write_text(json.dumps(on_disk_spec, ensure_ascii=False, indent=2), encoding="utf-8")

    # Even with --allow-stale, default full-stack tapeout-signoff MUST FAIL on ERC > 0 despite LVS == 0!
    p_broken = _run_cli("tapeout-signoff", "--path", str(board_dir), "--allow-stale")
    assert p_broken.returncode == 1, p_broken.stdout
    ts_broken = json.loads(p_broken.stdout)
    assert ts_broken["verdict"] == "FAIL"
    assert ts_broken["summary"]["lvs_error_count"] == 0
    assert ts_broken["summary"]["erc_errors"] > 0
    assert ts_broken["summary"]["sch_gate_failures"] > 0
    assert any(f["code"] == "EPRJ3_ERC_ERROR" for f in ts_broken["findings"])

    # Explicit --lvs-only --allow-stale remains available for pure legacy LVS checks
    p_lvs_only = _run_cli("tapeout-signoff", "--path", str(board_dir), "--lvs-only", "--allow-stale")
    assert p_lvs_only.returncode == 0
    assert json.loads(p_lvs_only.stdout)["verdict"] == "PASS"


def test_v160_skill_mandatory_vs_optional_table_and_cross_version_hygiene():
    """Verify SKILL.md exposes mandatory-vs-optional gates and AGENTS.md enforces fresh-dir cross-version tests."""
    skill_txt = (REPO_ROOT / "skills" / "agent-eda-flow" / "SKILL.md").read_text(encoding="utf-8")
    agents_txt = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    for token in ("主线必跑", "按需加跑", "pi-audit", "ground-stitch", "impedance", "bom-optimize", "--eco-md"):
        assert token in skill_txt, f"Missing '{token}' in SKILL.md"
    assert "agent_build_manifest.json" in agents_txt or "禁止复用历史产物目录" in agents_txt
