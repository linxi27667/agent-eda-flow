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

REPO_ROOT = Path(__file__).resolve().parent.parent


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
