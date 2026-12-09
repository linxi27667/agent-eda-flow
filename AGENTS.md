# Agent Instructions (`agent-eda-flow`)

> **READ THIS FIRST.** Whether you are **designing a circuit board** with `agent-eda-flow` or **modifying the codebase**, follow the single canonical path and hard policies below. Full diagrams & schemas live in [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md).

## 1. Hard Architecture Policies (Never Violate)

1. **⛔ STRICTLY FORBIDDEN: EasyEDA Pro Built-In Auto-Place & Auto-Route**  
   - **NEVER** call EasyEDA Pro's native auto-router (`pcb_Document.autoRouting`, `--engine client`) or native auto-placer. Code guards in `eda_client_bridge.py` and `pcb_router.py` block them at runtime.
   - All circuit topology, PCB zoning (`board-plan.json`), placement (`pcb-place` / macros), routing (`pcb-route --engine builtin|freerouting|hybrid`), silkscreen (`pcb-silk`), and final layout refinement MUST be driven by the **AI Agent** using rules and deterministic engines.
   - Use the EasyEDA Desktop Client (`V4.1.94+`) **ONLY** for `SYS_LIB` part/pin introspection, live hydration (`lcsc-pins`), schematic/PCB native DRC (`client-verify`), screenshots, and official Gerber/BOM/CPL export.
2. **Knowledge Base vs. Project-Only Dual Mode**  
   - **If you have a Knowledge Base / Skills mounted** (e.g., Obsidian `04-系统知识/` / `10-Skill仓库/` or embedded `skills/agent-eda-flow/`): read `SKILL.md` + `references/sch-00..07` + `references/pcb-01..06` first and design according to those rules.
   - **If you have NO external Knowledge Base**: rely 100% on this repository's rules (`AGENTS.md`, `docs/AGENT_PATH_MAP.md`, `skills/agent-eda-flow/references/pcb-design-workflow.md`, `design-spec.md`, `board-plan.json`), live LCSC pin introspection (`eda_parts_search` / `eda_lcsc_pins`), and MCP gate errors/candidates (`eda_pinmux_check`, `eda_sch_audit`, `eda_tapeout_signoff`).
   - Run `uv run agent-eda roadmap` (or call MCP `eda_get_roadmap`) at session start to inspect your exact phase plan and rule mode.
3. **Clean-Room Hygiene**  
   - Never commit `.epro2` binaries, temporary `.easyeda/` caches, API keys/credentials, or private employer board files.
4. **Artifact Provenance & Cross-Version Hygiene (`v1.6.0`)**  
   - **任何跨版本对照或评测实验，必须用当前版本从干净目录重新运行 `sch-build` 生成全部产物，严禁复用历史产物目录。**
   - `sch-build` / `sch-patch` 自动在工程目录写入 `agent_build_manifest.json` 与 `.eprj3` 内嵌 `config.agent_eda_flow`（记录 `tool_version`、`built_at` 与规范 `spec_sha256`）；`workflow-check` / `auto-layout` / `pcb-route` / `tapeout-signoff` 消费产物时自动校验新鲜度，**`tapeout-signoff` 默认开启严格新鲜度拦截（`strict_freshness=True`，旧版本或 Spec 漂移直接拒判 `FAIL`，仅显式加 `--allow-stale` 放行）**。
   - `tapeout-signoff` 默认执行**全栈真签核**（4-source/3D Copper LVS + 双轮磁盘重载 + `eprj3` `validate/erc/lint/drc/netcheck` + PCB 10 门禁），彻底杜绝 ERC/LINT 报错仍给 `PASS` 的假绿灯（仅显式加 `--lvs-only` 时跳过前端门禁）。

---

## 2. Progress-First 3-Way Entry & Canonical 6-Phase Hardware Path Map (`v1.8.0` · 50 CLI / 53 MCP)

Always check project progress FIRST (`uv run agent-eda workflow-check --path <PROJ>` or `eda_get_roadmap(project_path=...)`) so existing schematics or partially completed PCBs skip redundant work instead of rebuilding from zero.

```mermaid
flowchart LR
    P0[Phase 0: Rules, Progress Check & LCSC Pins<br/>roadmap --path / workflow-check / lcsc-pins / impedance]
    --> BR{Existing Project?}
    BR -- No / Empty --> P1[Phase 1: Schematic First 先画原理图<br/>sch-build -> pinmux-check/audit/physics -> sch-patch -> sch-drc]
    BR -- Already Has Schematic --> R1[Read & Verify Schematic Only<br/>pinmux-check / audit / physics]
    BR -- Partial PCB --> RS[Jump to Blocking Stage S2..S8]
    P1 --> P2[Phase 2: Rule Layout 再根据规则布局<br/>plan-init -> pin-swap -> pcb-place --plan -> crystal-macro -> keepout-gen]
    R1 --> P2
    RS --> P2
    P2 --> P3[Phase 3: Rule Route 再根据规则布线<br/>route-plan -> pcb-route builtin / freerouting / hybrid]
    --> P4[Phase 4: Silkscreen 再摆放丝印<br/>pcb-silk on-body-tight / smt-outside]
    --> P5[Phase 5: Final Layout Polish & Sign-Off 最后再Layout终调/铺铜/签核<br/>review/lens -> micro-adjust & re-silk -> pcb-pour -> ground-stitch -> pcb-drc -> tapeout-signoff -> handoff]
```

*Detailed Mermaid diagram & step-by-step payloads: [`docs/AGENT_PATH_MAP.md`](docs/AGENT_PATH_MAP.md).*

---

## 3. Where Code Lives (For Agents Coding in This Repo)

| Phase / Layer | Modules in `src/agent_eda_flow/` | Primary Tests |
| :--- | :--- | :--- |
| **CLI & MCP Entry** | `cli.py` (`49` cmds), `mcp_server.py` (`52` tools), `mcp_installer.py` | `tests/test_agent_eda_flow.py` |
| **Phase 0 · Prep & Catalog** | `workflow_compiler.py` (`roadmap`), `env_paths.py`, `spec_gate.py`, `parts_catalog.py`, `eda_client_bridge.py`, `si_pi_engine.py` | `tests/test_v110_agent_native_workflow.py` |
| **Phase 1 · Schematic** | `sch_builder.py`, `sch_engine.py`, `blocks.py`, `mcu_pinmux_validator.py`, `audit.py`, `physics_solver.py`, `spice_gen.py`, `live_sch_sdk.py`, `lib_builder.py` | `tests/test_v110_agent_native_workflow.py`, `tests/test_v120_production_readiness.py` |
| **Phase 2 · Rule Layout** | `board_plan.py`, `pin_swap.py`, `pcb_placer.py`, `workflow_compiler.py` | `tests/test_board_plan.py`, `tests/test_pin_swap.py`, `tests/test_v090_workflow_compiler.py` |
| **Phase 3 · Rule Routing** | `pcb_router.py`, `specctra_dsn.py` | `tests/test_v110_agent_native_workflow.py`, `tests/test_v120_production_readiness.py` |
| **Phase 4 · Silkscreen** | `pcb_placer.py` (`solve_pcb_silkscreen`), `signoff_engine.py` (`audit_silkscreen_quality`) | `tests/test_silkscreen_v3.py` |
| **Phase 5 · Final Polish & Sign-Off** | `auto_layout.py`, `review_runner.py`, `pcb_audit.py`, `signoff_engine.py`, `tapeout_signoff.py`, `provenance.py`, `native_board.py`, `lens.py`, `ibom.py`, `diff_engine.py`, `handoff.py` | `tests/test_v080_flagship_upgrades.py`, `tests/test_competition_cases.py`, `tests/test_signoff_engine.py`, `tests/test_v160_provenance_cli_e2e_and_signoff.py` |
| **Core `.eprj3` I/O** | `eprj3_parser.py`, `pcb_writer.py`, `eprj3_bridge.py`, `bom_optimizer.py` | All suites |

## 4. Mandatory Verification After Any Edit

```bash
uv run ruff check src tests evals scripts
uv run python evals/multi_model_bench.py --mode deterministic-mcp
uv run pytest -v
```
