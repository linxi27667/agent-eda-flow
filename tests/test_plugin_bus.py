"""Tests for the Wave 8.0 Hot-Pluggable Module Bus (`agent_eda_flow.plugins`)."""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from agent_eda_flow.plugins import (
    ENV_PLUGIN_CONFIG,
    ENV_PLUGIN_DIRS,
    VERDICT_EXIT_CODES,
    PluginContext,
    PluginHandler,
    PluginRegistry,
    PluginResult,
    PluginSpec,
    aggregate_verdicts,
    get_registry,
    normalize_result,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CASE1_BOARD = REPO_ROOT / "examples" / "case1-555-typec-breath-led" / "board_eprj3"
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
CASE2_FAULTY = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "faulty_board"
STM32_ENET = REPO_ROOT / "examples" / "stm32f407-industrial-4g" / "sample_clean.enet"


@pytest.fixture(autouse=True)
def _isolate_plugin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Ensure tests never touch or read the user's real `~/.agent-eda/` config or drop-ins."""
    user_cfg = tmp_path / "_isolated_user_home" / "plugins.json"
    monkeypatch.setenv(ENV_PLUGIN_CONFIG, str(user_cfg))
    monkeypatch.delenv(ENV_PLUGIN_DIRS, raising=False)
    return user_cfg


def test_builtin_discovery_and_defaults(tmp_path: Path) -> None:
    reg = get_registry(project_dir=tmp_path)
    listed = {item["name"]: item for item in reg.list_plugins()}

    assert set(listed) == {"sim", "fab-cost", "mcu-pinmux", "eco-diff", "sipi-thermal"}

    assert listed["sim"]["default_enabled"] is False
    assert listed["sim"]["enabled"] is False
    assert listed["sim"]["category"] == "simulation"
    assert listed["sim"]["optional_deps"] == ["ngspice"]
    assert listed["sim"]["effective_source"] == "builtin"
    assert set(listed["sim"]["stages"]) == {"schematic", "pcb", "signoff", "audit"}

    assert listed["fab-cost"]["default_enabled"] is True
    assert listed["fab-cost"]["enabled"] is True
    assert listed["fab-cost"]["category"] == "manufacturing"

    assert listed["mcu-pinmux"]["default_enabled"] is True
    assert listed["mcu-pinmux"]["enabled"] is True
    assert listed["mcu-pinmux"]["category"] == "firmware"

    assert listed["eco-diff"]["default_enabled"] is False
    assert listed["eco-diff"]["enabled"] is False
    assert listed["eco-diff"]["category"] == "review"

    assert listed["sipi-thermal"]["default_enabled"] is False
    assert listed["sipi-thermal"]["enabled"] is False
    assert listed["sipi-thermal"]["category"] == "physics"


def test_enable_disable_persistence_and_precedence(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    reg = PluginRegistry(project_dir=proj)

    # Default enabled set
    assert reg.resolve_enabled(project_dir=proj) == ["fab-cost", "mcu-pinmux"]

    # 1. User scope enables `sim`
    res_u = reg.set_enabled("sim", True, project_dir=proj, scope="user")
    assert res_u["ok"] is True
    assert res_u["effective_enabled"] is True
    assert Path(res_u["config_path"]).is_file()
    assert "sim" in reg.resolve_enabled(project_dir=proj)

    # 2. Project scope disables `sim` -> overrides user scope
    res_p = reg.set_enabled("sim", False, project_dir=proj, scope="project")
    assert res_p["ok"] is True
    assert res_p["effective_enabled"] is False
    proj_cfg_file = proj / ".agent-eda-plugins.json"
    assert proj_cfg_file.is_file()
    cfg_data = json.loads(proj_cfg_file.read_text(encoding="utf-8"))
    assert "sim" in cfg_data["disabled"]
    assert "sim" not in cfg_data["enabled"]
    assert "sim" not in reg.resolve_enabled(project_dir=proj)

    # 3. Project scope enables `sipi-thermal` and disables `fab-cost`
    reg.set_enabled("sipi-thermal", True, project_dir=proj, scope="project")
    reg.set_enabled("fab-cost", False, project_dir=proj, scope="project")
    assert reg.resolve_enabled(project_dir=proj) == ["mcu-pinmux", "sipi-thermal"]

    # 4. Per-call `with_plugins` overrides project disabled
    with_enabled = reg.resolve_enabled(project_dir=proj, with_plugins=["sim", "fab-cost"])
    assert with_enabled == ["fab-cost", "mcu-pinmux", "sim", "sipi-thermal"]

    # 5. Per-call `without_plugins` overrides `with_plugins` and configs
    without_enabled = reg.resolve_enabled(
        project_dir=proj,
        with_plugins=["sim", "fab-cost"],
        without_plugins=["sim", "mcu-pinmux"],
    )
    assert without_enabled == ["fab-cost", "sipi-thermal"]

    # 6. Fresh registry instance reloads persisted project/user configs cleanly
    fresh = PluginRegistry(project_dir=proj)
    assert fresh.resolve_enabled(project_dir=proj) == ["mcu-pinmux", "sipi-thermal"]

    # 7. Stage filtering works accurately
    assert fresh.resolve_enabled(project_dir=proj, stage="review") == []
    assert fresh.resolve_enabled(project_dir=proj, with_plugins=["eco-diff"], stage="review") == [
        "eco-diff"
    ]

    # 8. Unknown plugin rejected by set_enabled
    with pytest.raises(ValueError, match="Unknown plugin"):
        reg.set_enabled("does-not-exist", True, project_dir=proj)


def test_live_dropin_hot_load_and_hot_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "hot_proj"
    dropin_dir = proj / ".agent-eda" / "plugins"
    dropin_dir.mkdir(parents=True)

    # Helper file starting with `_` must be ignored
    (dropin_dir / "_internal_helper.py").write_text("VALUE = 42\n", encoding="utf-8")

    # Protocol 1: `register()` with live hot-reload
    plugin_file = dropin_dir / "live_probe.py"
    plugin_file.write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginResult, PluginSpec

def register() -> PluginHandler:
    spec = PluginSpec(
        name="live-probe",
        version="1.0.0",
        title="Live Probe",
        description="Hot-reloadable probe",
        category="custom",
        default_enabled=True,
        stages=("audit",),
    )
    def _run(ctx: PluginContext) -> PluginResult:
        return PluginResult(
            plugin="live-probe",
            version="1.0.0",
            verdict="PASS",
            exit_code=0,
            summary="revision-v1",
            metrics={"rev": 1},
        )
    return PluginHandler(spec=spec, run=_run)
""",
        encoding="utf-8",
    )

    # Protocol 2: `PLUGIN` export in env drop-in dir
    env_dir = tmp_path / "env_plugins"
    env_dir.mkdir()
    (env_dir / "env_rule.py").write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginSpec

PLUGIN = PluginHandler(
    spec=PluginSpec(
        name="env-rule",
        version="0.2.0",
        title="Env Rule",
        description="Loaded via AGENT_EDA_PLUGIN_DIRS",
        category="custom",
        default_enabled=True,
    ),
    run=lambda ctx: {"verdict": "PASS", "summary": "env-ok", "metrics": {"from_env": True}},
)
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_PLUGIN_DIRS, str(env_dir))

    # Protocol 3: `(PLUGIN_SPEC, run)` export in user drop-in dir
    user_dropin = Path(os.environ[ENV_PLUGIN_CONFIG]).parent / "plugins"
    user_dropin.mkdir(parents=True)
    (user_dropin / "pair_rule.py").write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginSpec

PLUGIN_SPEC = PluginSpec(
    name="pair-rule",
    version="0.3.0",
    title="Pair Rule",
    description="Loaded via PLUGIN_SPEC + run",
    category="custom",
    default_enabled=False,
)

def run(ctx: PluginContext) -> dict:
    return {"verdict": "PASS", "summary": "pair-ok"}
""",
        encoding="utf-8",
    )

    reg = PluginRegistry(project_dir=proj)
    listed = {p["name"]: p for p in reg.list_plugins()}
    assert listed["live-probe"]["effective_source"] == "project-dropin"
    assert listed["env-rule"]["effective_source"] == "env-dropin"
    assert listed["pair-rule"]["effective_source"] == "user-dropin"

    res1 = reg.run_plugin("live-probe", proj)
    assert res1.verdict == "PASS"
    assert res1.exit_code == 0
    assert res1.summary == "revision-v1"
    assert res1.metrics["rev"] == 1

    # Modify the drop-in .py on disk and bump mtime slightly to verify live reload!
    plugin_file.write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginResult, PluginSpec

def register() -> PluginHandler:
    spec = PluginSpec(
        name="live-probe",
        version="2.0.0",
        title="Live Probe",
        description="Hot-reloaded probe v2",
        category="custom",
        default_enabled=True,
        stages=("audit",),
    )
    def _run(ctx: PluginContext) -> PluginResult:
        return PluginResult(
            plugin="live-probe",
            version="2.0.0",
            verdict="FAIL",
            exit_code=1,
            summary="revision-v2",
            metrics={"rev": 2},
        )
    return PluginHandler(spec=spec, run=_run)
""",
        encoding="utf-8",
    )
    stat_now = plugin_file.stat()
    os.utime(plugin_file, ns=(stat_now.st_atime_ns, stat_now.st_mtime_ns + 5_000_000))

    reg.reload()
    res2 = reg.run_plugin("live-probe", proj)
    assert res2.version == "2.0.0"
    assert res2.verdict == "FAIL"
    assert res2.exit_code == 1
    assert res2.summary == "revision-v2"
    assert res2.metrics["rev"] == 2

    # Also verify project drop-in can override a built-in cleanly (precedence: project > builtin)
    (dropin_dir / "override_fab.py").write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginSpec

def register() -> PluginHandler:
    return PluginHandler(
        spec=PluginSpec(
            name="fab-cost",
            version="9.9.9",
            title="Custom Fab Override",
            description="Project-local fab override",
            category="manufacturing",
            default_enabled=True,
        ),
        run=lambda ctx: {"verdict": "PASS", "summary": "custom-fab-override"},
    )
""",
        encoding="utf-8",
    )
    reg.reload()
    overridden = {p["name"]: p for p in reg.list_plugins()}["fab-cost"]
    assert overridden["effective_source"] == "project-dropin"
    assert overridden["version"] == "9.9.9"
    ov_res = reg.run_plugin("fab-cost", proj)
    assert ov_res.summary == "custom-fab-override"


def test_broken_dropin_isolation_and_doctor_reporting(tmp_path: Path) -> None:
    proj = tmp_path / "broken_proj"
    dropin_dir = proj / ".agent-eda" / "plugins"
    dropin_dir.mkdir(parents=True)

    # Syntax error drop-in
    (dropin_dir / "bad_syntax.py").write_text("def oops(:\n    pass\n", encoding="utf-8")
    # Missing protocol exports drop-in
    (dropin_dir / "missing_exports.py").write_text("ANSWER = 42\n", encoding="utf-8")

    reg = PluginRegistry(project_dir=proj)
    # All 5 built-ins still loaded cleanly despite broken drop-ins
    assert {"sim", "fab-cost", "mcu-pinmux", "eco-diff", "sipi-thermal"}.issubset(set(reg.names()))

    doc = reg.doctor(project_dir=proj)
    assert doc["ok"] is False
    assert doc["plugin_count"] == 5
    assert doc["enabled_count"] == 2
    assert len(doc["load_errors"]) == 2
    err_types = {e["error_type"] for e in doc["load_errors"]}
    assert "SyntaxError" in err_types
    assert "ValueError" in err_types


def test_scaffold_plugin_immediate_discovery_and_run(tmp_path: Path) -> None:
    proj = tmp_path / "scaffold_proj"
    dropin_dir = proj / ".agent-eda" / "plugins"
    reg = PluginRegistry(project_dir=proj)

    info = reg.scaffold_plugin(
        "silk-guard",
        dropin_dir,
        title="Silkscreen Clearance Guard",
        category="review",
        with_test=True,
    )
    assert info["ok"] is True
    assert Path(info["plugin_file"]).is_file()
    assert Path(info["plugin_file"]).name == "silk-guard.py"
    assert info["test_file"] is not None
    assert Path(info["test_file"]).is_file()

    # Reload picks up the new scaffolded module and ignores `test_plugin_silk_guard.py`
    reg.reload(project_dir=proj)
    assert reg.load_errors == []
    assert reg.get("silk-guard") is not None

    res = reg.run_plugin("silk-guard", proj)
    assert res.verdict == "PASS"
    assert res.exit_code == 0
    assert res.plugin == "silk-guard"
    assert res.metrics["project_name"] == proj.name

    doc = reg.doctor(project_dir=proj)
    assert doc["ok"] is True
    assert doc["load_errors"] == []


def test_real_builtin_adapters_on_example_boards(tmp_path: Path) -> None:
    reg = PluginRegistry(project_dir=tmp_path)

    # 1. fab-cost on case1 (PASS), case2_fixed (PASS), case2_faulty (FAIL), missing (UNMEASURED)
    r_fc1 = reg.run_plugin("fab-cost", CASE1_BOARD, out_dir=tmp_path / "fc1")
    assert r_fc1.verdict == "PASS"
    assert r_fc1.exit_code == 0
    assert r_fc1.metrics["layer_count"] == 2
    assert "html_report" in r_fc1.artifacts
    assert Path(r_fc1.artifacts["html_report"]).is_file()

    r_fc2_ok = reg.run_plugin("fab-cost", CASE2_FIXED)
    assert r_fc2_ok.verdict == "PASS"
    assert r_fc2_ok.exit_code == 0
    assert r_fc2_ok.metrics["layer_count"] == 4

    r_fc2_bad = reg.run_plugin("fab-cost", CASE2_FAULTY)
    assert r_fc2_bad.verdict == "FAIL"
    assert r_fc2_bad.exit_code == 1
    assert any(f.get("severity") == "error" for f in r_fc2_bad.findings)

    r_fc_miss = reg.run_plugin("fab-cost", tmp_path / "nonexistent.eprj3")
    assert r_fc_miss.verdict == "UNMEASURED"
    assert r_fc_miss.exit_code == 2

    # 2. mcu-pinmux on case2_fixed (STM32F103C8T6 PASS), case1 (0 MCUs PASS / require_mcu UNMEASURED), .enet (PASS)
    r_pm2 = reg.run_plugin("mcu-pinmux", CASE2_FIXED)
    assert r_pm2.verdict == "PASS"
    assert r_pm2.exit_code == 0
    assert r_pm2.metrics["checked_mcu_count"] == 1
    assert r_pm2.metrics["checked_mcus"][0]["family"] == "STM32F103"

    r_pm1 = reg.run_plugin("mcu-pinmux", CASE1_BOARD)
    assert r_pm1.verdict == "PASS"
    assert r_pm1.exit_code == 0
    assert r_pm1.metrics["checked_mcu_count"] == 0

    r_pm1_strict = reg.run_plugin("mcu-pinmux", CASE1_BOARD, params={"require_mcu": True})
    assert r_pm1_strict.verdict == "UNMEASURED"
    assert r_pm1_strict.exit_code == 2

    r_pm_enet = reg.run_plugin("mcu-pinmux", STM32_ENET)
    assert r_pm_enet.verdict == "PASS"
    assert r_pm_enet.exit_code == 0
    assert r_pm_enet.metrics["checked_mcu_count"] >= 1

    # 3. eco-diff without compare_with (UNMEASURED), faulty->fixed (PASS), fixed->faulty (FAIL)
    r_diff_no_base = reg.run_plugin("eco-diff", CASE2_FIXED, stage="review")
    assert r_diff_no_base.verdict == "UNMEASURED"
    assert r_diff_no_base.exit_code == 2
    assert "compare_with" in r_diff_no_base.summary

    r_diff_ok = reg.run_plugin(
        "eco-diff",
        CASE2_FIXED,
        stage="review",
        params={"compare_with": str(CASE2_FAULTY)},
        out_dir=tmp_path / "eco_ok",
    )
    assert r_diff_ok.verdict == "PASS"
    assert r_diff_ok.exit_code == 0
    assert r_diff_ok.metrics["high_risk_count"] == 0
    assert "diff_svg" in r_diff_ok.artifacts
    assert "eco_markdown" in r_diff_ok.artifacts
    assert Path(r_diff_ok.artifacts["diff_svg"]).is_file()
    assert Path(r_diff_ok.artifacts["eco_markdown"]).is_file()

    r_diff_fail = reg.run_plugin(
        "eco-diff",
        CASE2_FAULTY,
        stage="review",
        params={"compare_with": str(CASE2_FIXED)},
    )
    assert r_diff_fail.verdict == "FAIL"
    assert r_diff_fail.exit_code == 1
    assert r_diff_fail.metrics["risk_level"] == "HIGH"
    assert any(f.get("code") == "PROTECTION_PART_REMOVED" for f in r_diff_fail.findings)

    # 4. sipi-thermal on case1 (PASS), case2_fixed (PASS), case2_faulty (FAIL)
    r_si1 = reg.run_plugin("sipi-thermal", CASE1_BOARD)
    assert r_si1.verdict == "PASS"
    assert r_si1.exit_code == 0
    assert r_si1.metrics["schematic_analyzed"] is True
    assert r_si1.metrics["pcb_analyzed"] is True
    assert r_si1.metrics["rc_filters_detected"] >= 1

    r_si2_ok = reg.run_plugin("sipi-thermal", CASE2_FIXED)
    assert r_si2_ok.verdict == "PASS"
    assert r_si2_ok.exit_code == 0
    assert r_si2_ok.metrics["rails_analyzed"] == 2
    assert r_si2_ok.metrics["impedance_tier1_count"] == 2

    r_si2_bad = reg.run_plugin("sipi-thermal", CASE2_FAULTY)
    assert r_si2_bad.verdict == "FAIL"
    assert r_si2_bad.exit_code == 1
    assert r_si2_bad.metrics["physics_error_count"] >= 1


def test_sim_adapter_lazy_import_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `sim` adapter lazily imports `sim_suite` and forwards exact parameters."""
    captured: dict[str, Any] = {}
    fake_mod = types.ModuleType("agent_eda_flow.plugins.sim_suite")

    def _fake_run_sim_suite(
        project_path: Path,
        *,
        mode: str = "auto",
        focus_net: str | None = None,
        out_dir: Path | None = None,
        html_out: str | None = None,
        ngspice_bin: str | None = None,
        max_blocks: int = 8,
    ) -> dict[str, Any]:
        captured.update(
            {
                "project_path": project_path,
                "mode": mode,
                "focus_net": focus_net,
                "out_dir": out_dir,
                "html_out": html_out,
                "ngspice_bin": ngspice_bin,
                "max_blocks": max_blocks,
            }
        )
        return {
            "verdict": "PASS",
            "summary": "Simulated 2 blocks cleanly",
            "blocks_simulated": 2,
            "ngspice_used": False,
        }

    def _fake_doctor_sim() -> dict[str, Any]:
        return {"ok": True, "available": True, "detail": "mock sim_suite ready"}

    fake_mod.run_sim_suite = _fake_run_sim_suite  # type: ignore[attr-defined]
    fake_mod.doctor_sim = _fake_doctor_sim  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent_eda_flow.plugins.sim_suite", fake_mod)

    reg = PluginRegistry(project_dir=tmp_path)
    out_d = tmp_path / "sim_out"
    res = reg.run_plugin(
        "sim",
        CASE1_BOARD,
        params={"mode": "behavioral", "focus_net": "VOUT", "max_blocks": 4, "html_out": str(out_d / "sim.html")},
        out_dir=out_d,
    )
    assert res.verdict == "PASS"
    assert res.exit_code == 0
    assert captured["project_path"] == CASE1_BOARD
    assert captured["mode"] == "behavioral"
    assert captured["focus_net"] == "VOUT"
    assert captured["out_dir"] == out_d
    assert captured["max_blocks"] == 4
    assert res.metrics["blocks_simulated"] == 2

    doc = reg.doctor(project_dir=tmp_path)
    sim_doc = next(p for p in doc["plugins"] if p["name"] == "sim")
    assert sim_doc["status"]["ok"] is True


def test_run_pipeline_verdict_aggregation(tmp_path: Path) -> None:
    proj = tmp_path / "agg_proj"
    dropin_dir = proj / ".agent-eda" / "plugins"
    dropin_dir.mkdir(parents=True)

    (dropin_dir / "verdict_probes.py").write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginSpec

def register() -> list[PluginHandler]:
    return [
        PluginHandler(
            spec=PluginSpec(name="p-pass", version="1.0", title="P", description="pass", category="custom"),
            run=lambda ctx: {"verdict": "PASS", "summary": "ok"},
        ),
        PluginHandler(
            spec=PluginSpec(name="p-unm", version="1.0", title="U", description="unmeasured", category="custom"),
            run=lambda ctx: {"verdict": "UNMEASURED", "summary": "missing input"},
        ),
        PluginHandler(
            spec=PluginSpec(name="p-fail", version="1.0", title="F", description="fail", category="custom"),
            run=lambda ctx: {"verdict": "FAIL", "summary": "hard violation"},
        ),
    ]
""",
        encoding="utf-8",
    )

    reg = PluginRegistry(project_dir=proj)

    # PASS only -> PASS (0)
    r_pass = reg.run_pipeline(
        CASE2_FIXED,
        stage="audit",
        with_plugins=["p-pass"],
        without_plugins=["fab-cost", "mcu-pinmux"],
        project_dir=proj,
    )
    assert r_pass["verdict"] == "PASS"
    assert r_pass["exit_code"] == 0
    assert r_pass["counts"] == {"total": 1, "pass": 1, "fail": 0, "unmeasured": 0}

    # PASS + UNMEASURED -> UNMEASURED (2)
    r_unm = reg.run_pipeline(
        CASE2_FIXED,
        stage="audit",
        with_plugins=["p-pass", "p-unm"],
        without_plugins=["fab-cost", "mcu-pinmux"],
        project_dir=proj,
    )
    assert r_unm["verdict"] == "UNMEASURED"
    assert r_unm["exit_code"] == 2
    assert r_unm["counts"] == {"total": 2, "pass": 1, "fail": 0, "unmeasured": 1}

    # PASS + UNMEASURED + FAIL -> FAIL (1)
    r_fail = reg.run_pipeline(
        CASE2_FIXED,
        stage="audit",
        with_plugins=["p-pass", "p-unm", "p-fail"],
        without_plugins=["fab-cost", "mcu-pinmux"],
        project_dir=proj,
    )
    assert r_fail["verdict"] == "FAIL"
    assert r_fail["exit_code"] == 1
    assert r_fail["counts"] == {"total": 3, "pass": 1, "fail": 1, "unmeasured": 1}

    # Real default pipeline on case2_fixed -> PASS (0)
    r_real_ok = reg.run_pipeline(CASE2_FIXED, stage="audit")
    assert r_real_ok["verdict"] == "PASS"
    assert r_real_ok["exit_code"] == 0
    assert set(r_real_ok["plugins_executed"]) == {"fab-cost", "mcu-pinmux"}

    # Real default pipeline on case2_faulty -> FAIL (1) due to fab-cost redlines
    r_real_bad = reg.run_pipeline(CASE2_FAULTY, stage="audit")
    assert r_real_bad["verdict"] == "FAIL"
    assert r_real_bad["exit_code"] == 1


def test_spec_validation_and_normalize_result(tmp_path: Path) -> None:
    assert VERDICT_EXIT_CODES == {"PASS": 0, "FAIL": 1, "UNMEASURED": 2}
    assert aggregate_verdicts(["PASS", "PASS"]) == ("PASS", 0)
    assert aggregate_verdicts(["PASS", "UNMEASURED"]) == ("UNMEASURED", 2)
    assert aggregate_verdicts(["PASS", "UNMEASURED", "FAIL"]) == ("FAIL", 1)

    with pytest.raises(ValueError, match="Invalid plugin name"):
        PluginSpec(name="Bad Name!", version="1.0", title="X", description="X", category="custom")

    with pytest.raises(ValueError, match="unsupported category"):
        PluginSpec(name="ok-name", version="1.0", title="X", description="X", category="invalid")

    with pytest.raises(ValueError, match="unsupported stage"):
        PluginSpec(
            name="ok-name",
            version="1.0",
            title="X",
            description="X",
            category="custom",
            stages=("unknown-stage",),
        )

    spec = PluginSpec(name="direct-demo", version="1.0", title="Direct", description="desc", category="custom")
    ctx = PluginContext(project_path=tmp_path, stage="audit", params={"k": "v"})
    handler = PluginHandler(
        spec=spec,
        run=lambda c: PluginResult(
            plugin=spec.name,
            version=spec.version,
            verdict="PASS",
            exit_code=0,
            summary=f"ok:{c.params['k']}",
        ),
    )
    direct = handler.run(ctx)
    assert isinstance(direct, PluginResult)
    assert direct.verdict == "PASS"
    assert direct.summary == "ok:v"

    # normalize_result enforces strict exit_code even if raw dict has mismatched exit_code
    n1 = normalize_result("demo", "1.0", {"verdict": "fail", "exit_code": 0, "summary": "bad"}, 12.34)
    assert n1.verdict == "FAIL"
    assert n1.exit_code == 1
    assert n1.duration_ms == 12.34

    n2 = normalize_result("demo", "1.0", {"verdict": "BOGUS", "summary": "weird"}, 5.0)
    assert n2.verdict == "UNMEASURED"
    assert n2.exit_code == 2

    n3 = normalize_result("demo", "1.0", 12345, 1.0)
    assert n3.verdict == "UNMEASURED"
    assert n3.exit_code == 2
    assert n3.error is not None

    d = n1.to_dict()
    assert d["verdict"] == "FAIL"
    assert d["exit_code"] == 1
    assert d["passed"] is False


def test_runtime_crash_and_disabled_force_enable_isolation(tmp_path: Path) -> None:
    proj = tmp_path / "crash_proj"
    dropin_dir = proj / ".agent-eda" / "plugins"
    dropin_dir.mkdir(parents=True)

    (dropin_dir / "boom.py").write_text(
        """from __future__ import annotations
from agent_eda_flow.plugins.spec import PluginContext, PluginHandler, PluginSpec

def register() -> PluginHandler:
    def _boom(ctx: PluginContext) -> dict:
        raise RuntimeError("boom-inside-plugin")
    return PluginHandler(
        spec=PluginSpec(
            name="boom-plugin",
            version="0.1.0",
            title="Boom",
            description="Always raises",
            category="custom",
            default_enabled=False,
        ),
        run=_boom,
    )
""",
        encoding="utf-8",
    )

    reg = PluginRegistry(project_dir=proj)
    # Disabled with force_enable=False returns UNMEASURED without running
    r_dis = reg.run_plugin("boom-plugin", proj, force_enable=False)
    assert r_dis.verdict == "UNMEASURED"
    assert r_dis.exit_code == 2
    assert "disabled" in r_dis.summary.lower()

    # Running crashing plugin never propagates an unhandled exception
    r_boom = reg.run_plugin("boom-plugin", proj, force_enable=True)
    assert r_boom.verdict == "UNMEASURED"
    assert r_boom.exit_code == 2
    assert r_boom.error is not None
    assert "boom-inside-plugin" in r_boom.error


def test_entrypoint_discovery_and_override_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeEntryPoint:
        name = "ep-checker"
        value = "fake_pkg.ep:register"

        def load(self) -> Any:
            return lambda: PluginHandler(
                spec=PluginSpec(
                    name="ep-checker",
                    version="1.2.3",
                    title="EP Checker",
                    description="Loaded via entry_points",
                    category="review",
                    default_enabled=True,
                    stages=("review", "audit"),
                ),
                run=lambda ctx: {"verdict": "PASS", "summary": "ep-ok"},
            )

    monkeypatch.setattr(
        "agent_eda_flow.plugins.registry.importlib.metadata.entry_points",
        lambda group="": [_FakeEntryPoint()] if group == "agent_eda_flow.plugins" else [],
    )
    reg = PluginRegistry(project_dir=tmp_path)
    listed = {p["name"]: p for p in reg.list_plugins()}
    assert listed["ep-checker"]["effective_source"] == "entrypoint"
    res = reg.run_plugin("ep-checker", tmp_path)
    assert res.verdict == "PASS"
    assert res.summary == "ep-ok"

