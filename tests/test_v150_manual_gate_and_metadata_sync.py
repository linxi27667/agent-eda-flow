"""`v1.5.0` Manual-to-Gate Parity, 100/100 0-DRC/D012, Tombstone Guard & Anti-Drift Suite.

Verifies fixes for all code, documentation, and rule-parity gaps identified against `agent-eda-flow` + KB:
  1. End-to-end 85-part 4-layer industrial board (`seed=6`) passes `route 107/107`, `ERC 0/0`, `LINT 100/100`,
     `DRC 100/100` (`0` errors AND `0` warnings — zero `D012` acute bends, zero `D007` orphan pads),
     `audit_pcb_file` clean (zero `P1_HV_CREEPAGE` coil false positives & zero `P4_SMD_TOMBSTONE_DAM` via-in-pad),
     and `tapeout-signoff` `PASS` with `double_reload_idempotent=True`;
  2. `is_hv_net_name` excludes LV relay coils (`_RELAY_220VAC_..._COIL_N0`) while catching true AC contacts;
  3. `ind.bus.rs485_thvd1410` defaults `VCC_BUS` to `VDD3V3` (protecting 3.3V MCUs from 5V IO);
  4. `keepout-gen` synthesizes `r=145 mil` top/bottom + `r=115 mil` inner M3 mounting-hole keepouts;
  5. Anti-drift CI guard ensures version numbers, 16-manual count, SKILL redline heading counts, `architecture-and-workflow.md`
     updated `agent-eda` guidance, and zero dead `agent-eda design --prompt` references remain synchronized.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agent_eda_flow import __version__ as PKG_VERSION
from agent_eda_flow.blocks import get_block
from agent_eda_flow.eprj3_bridge import run_full_eprj3_gates
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad
from agent_eda_flow.pcb_audit import audit_pcb_file, is_hv_net_name
from agent_eda_flow.pcb_placer import (
    auto_place_pcb,
    run_pcb_place_file,
    synthesize_emc_keepouts_and_slots,
)
from agent_eda_flow.pcb_router import run_pcb_route_file
from agent_eda_flow.sch_builder import build_schematic_from_spec
from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_v150_85part_industrial_board_achieves_100_drc_0_d012_0_tombstone_and_0_hv_false_positive(tmp_path: Path):
    """85-part 4-layer PLC board achieves 100/100 DRC (0 errors, 0 warnings), clean audit, and double-reload PASS."""
    board_dir = tmp_path / "demo_ind_v150"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "Demo_Industrial_IO_4DI_2RLY_RS485",
        "board": {"width_mil": 3600, "height_mil": 2800, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": [
            "01_24V防浪涌与5V_3V3电源树",
            "02_STM32F103CBT6主控与调试口",
            "03_四路24V光耦DI与隔离RS485",
            "04_双路220VAC继电器输出",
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
                    "DI_0": "MCU_INPUT0",
                    "DI_1": "MCU_INPUT1",
                    "RLY_0": "MCU_RELAY0_EN",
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
                "pin_overrides": {
                    "STM32F103CBT6": {
                        "25": "MCU_INPUT2",
                        "26": "MCU_INPUT3",
                        "28": "MCU_RELAY1_EN",
                    }
                },
            },
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 0, "sheet": 3, "port_bindings": {"WET_24V": "VDD24V"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 1, "sheet": 3, "port_bindings": {"WET_24V": "VDD24V"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 2, "sheet": 3, "port_bindings": {"WET_24V": "VDD24V"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 3, "sheet": 3, "port_bindings": {"WET_24V": "VDD24V"}},
            {"block_id": "ind.bus.rs485_thvd1410", "sheet": 3},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 0, "sheet": 4},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 1, "sheet": 4},
        ],
    }
    sb = build_schematic_from_spec(spec, board_dir)
    assert sb["ok"] is True

    pl = run_pcb_place_file(board_dir, seed=6)
    assert pl["ok"] is True

    rt = run_pcb_route_file(board_dir, grid_mil=12.0, stackup_code="JLC04161H-7628")
    assert rt["routing_completion_pct"] == 100.0
    assert rt["unrouted"] == []

    gates = run_full_eprj3_gates(board_dir)
    assert gates["passed"] is True, gates
    assert gates["erc"]["errors"] == []
    assert gates["lint_layout"]["errors"] == 0
    assert gates["lint_layout"]["warnings"] == 0
    assert gates["lint_layout"]["score"] == 100
    assert gates["drc"]["errors"] == 0, gates["drc"]["findings"]
    assert gates["drc"]["warnings"] == 0, gates["drc"]["findings"]
    assert gates["drc"]["score"] == 100

    aud = audit_pcb_file(board_dir)
    assert aud["passed"] is True, aud["findings"]
    assert not any(f["gate"] == "P1_HV_CREEPAGE" for f in aud["findings"])
    assert not any(f["gate"] == "P4_SMD_TOMBSTONE_DAM" for f in aud["findings"])

    lvs = run_tapeout_signoff_file(board_dir)
    assert lvs["passed"] is True
    assert lvs["verdict"] == "PASS"
    assert lvs["summary"]["double_reload_idempotent"] is True


def test_v150_hv_net_detector_m3_keepout_and_rs485_default_rail():
    """Verify HV detector ignores coil nets, RS485 block defaults 3.3V, and M3 keepouts use 145 mil."""
    assert is_hv_net_name("_RELAY_220VAC_ULN2003_1_COIL_N0") is False
    assert is_hv_net_name("MCU_RELAY0_EN") is False
    assert is_hv_net_name("_RELAY_220VAC_ULN2003_1_AC_COM") is True
    assert is_hv_net_name("_RELAY_220VAC_ULN2003_0_AC_NO") is True
    assert is_hv_net_name("220VAC_L") is True

    blk = get_block("ind.bus.rs485_thvd1410")
    assert blk["ports"]["VCC_BUS"] == "VDD3V3"

    tp1 = PcbComponent(
        comp_id="c_tp1",
        designator="TP1",
        layer_id=1,
        x=150.0,
        y=150.0,
        angle=0.0,
        mpn="M3_HOLE",
        pads=[],
        bbox=(80.0, 80.0, 220.0, 220.0),
    )
    dummy_pad = PcbPad(num="1", elem_id="e1", net="GND", layer_id=1, x=1000.0, y=1000.0, width=20.0, height=20.0)
    u1 = PcbComponent(
        comp_id="c_u1",
        designator="U1",
        layer_id=1,
        x=1000.0,
        y=1000.0,
        angle=0.0,
        mpn="IC",
        pads=[dummy_pad],
        bbox=(950.0, 950.0, 1050.0, 1050.0),
    )
    swd_pad = PcbPad(num="2", elem_id="e2", net="MCU_SWDIO", layer_id=12, x=2400.0, y=2400.0, width=35.0, height=35.0, hole_d=20.0)
    cn_swd = PcbComponent(
        comp_id="c_cn1",
        designator="CN1",
        layer_id=1,
        x=2400.0,
        y=2400.0,
        angle=0.0,
        mpn="SWD_4P",
        pads=[swd_pad],
        bbox=(2300.0, 2320.0, 2500.0, 2480.0),
    )
    pcb = ParsedPcb(
        title="PCB1",
        uuid="d1",
        board_bbox=(0.0, 0.0, 3000.0, 2400.0),
        board_outline=[(0.0, 0.0), (3000.0, 0.0), (3000.0, 2400.0), (0.0, 2400.0)],
        cutouts=[],
        layers={1: {"name": "TopLayer"}, 2: {"name": "BottomLayer"}, 15: {"name": "Inner1"}, 16: {"name": "Inner2"}},
        nets={"GND", "MCU_SWDIO"},
        components={"TP1": tp1, "U1": u1, "CN1": cn_swd},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    regions, _slots = synthesize_emc_keepouts_and_slots(pcb)
    outer_tp1 = [r for r in regions if r.name == "M3_BODY_KEEPOUT_L1_TP1"]
    assert len(outer_tp1) == 1
    xs = [pt[0] for pt in outer_tp1[0].polygon]
    ys = [pt[1] for pt in outer_tp1[0].polygon]
    assert max(xs) - min(xs) == 290.0
    assert max(ys) - min(ys) == 290.0

    placed = auto_place_pcb(pcb, seed=6)
    cn1_upd = placed["placements"]["CN1"]
    # SWD/UART debug connector placed cleanly in the mid-left edge zone
    assert cn1_upd.x <= 400.0
    assert 600.0 <= cn1_upd.y <= 1800.0


def test_v150_ci_metadata_version_reference_and_redline_count_anti_drift():
    """Guard against SKILL.md reference/redline count drift, version drift, or stale doc workflows."""
    pyproject_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    skill_path = REPO_ROOT / "skills" / "agent-eda-flow" / "SKILL.md"
    skill_txt = skill_path.read_text(encoding="utf-8")
    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    tasks_obj = json.loads((REPO_ROOT / "evals" / "tasks.json").read_text(encoding="utf-8"))
    arch_txt = (REPO_ROOT / "docs" / "architecture-and-workflow.md").read_text(encoding="utf-8")
    pcb06_txt = (REPO_ROOT / "skills" / "agent-eda-flow" / "references" / "pcb-06-4layer-emc-routing-pours-and-zero-drc.md").read_text(encoding="utf-8")
    sch07_txt = (REPO_ROOT / "skills" / "agent-eda-flow" / "references" / "sch-07-dual-branch-textbook-annotation.md").read_text(encoding="utf-8")

    # 1. Version parity
    assert f'version = "{PKG_VERSION}"' in pyproject_txt
    assert f"(v{PKG_VERSION}," in skill_txt
    assert f"（`v{PKG_VERSION}`）" in skill_txt
    assert f"`v{PKG_VERSION}`" in readme_txt
    assert tasks_obj["benchmark_version"] == PKG_VERSION

    # 2. Manual count parity
    refs_count = len(list((REPO_ROOT / "skills" / "agent-eda-flow" / "references").glob("*.md")))
    assert refs_count == 16
    assert f"{refs_count} 篇实战手册" in skill_txt
    assert f"## 三、{refs_count} 篇实战工程参考手册" in skill_txt

    # 3. SKILL Section A / B heading item count parity
    sec_a = re.search(r"### A\. .*?(四)条红线\n(.*?)\n### B\.", skill_txt, flags=re.DOTALL)
    assert sec_a is not None
    a_items = re.findall(r"(?m)^\d+\.\s+\*\*", sec_a.group(2))
    assert len(a_items) == 4

    sec_b = re.search(r"### B\. .*?(十一)条红线\n(.*?)\n---", skill_txt, flags=re.DOTALL)
    assert sec_b is not None
    b_items = re.findall(r"(?m)^\d+\.\s+\*\*", sec_b.group(2))
    assert len(b_items) == 11

    # 4. Architecture banner, G4/G5/G12 content, and zero dead `design --prompt`
    assert "agent-eda" in arch_txt
    assert "## 5. 验收门禁与回滚恢复" in pcb06_txt
    assert "doc reload" in pcb06_txt
    assert "board-plan.json" in pcb06_txt
    assert "## 三、标准 7 步双分支防呆流水线" in sch07_txt
    for md_p in [skill_path, *sorted((REPO_ROOT / "skills" / "agent-eda-flow" / "references").glob("*.md"))]:
        assert "agent-eda design" not in md_p.read_text(encoding="utf-8"), md_p
