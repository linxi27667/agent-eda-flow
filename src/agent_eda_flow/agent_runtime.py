"""7-stage Hardware Agent Runtime with tool allowlists, 5-point compaction, plan gate & 4 brakes.

Author: Jeason Liu · GitHub: @linxi27667
Repository: https://github.com/linxi27667/agent-eda-flow (MIT)

Orchestrates existing `agent-eda-flow` deterministic MCP tools (without altering `len(TOOLS) == 53`)
plus 7 Studio-only internal tools for structured clarification, plan-gate approval, ledgers,
reusable part facts, and local datasheet slicing.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .failure_diagnosis import diagnose_failure_evidence
from .llm_gateway import (
    ProfileStore,
    TransportFn,
    UsageLedger,
    chat_completion,
)
from .mcp_server import TOOLS as MCP_TOOLS
from .mcp_server import dispatch_tool
from .notify_webhook import WebhookNotifier
from .part_facts import (
    PartFactsStore,
    RequirementsLedger,
    SelectionSession,
    slice_local_datasheet,
)
from .studio_meta import AUTHOR_GITHUB, AUTHOR_NAME, STUDIO_VERSION, format_report_footer

STAGES: tuple[str, ...] = (
    "created",
    "requirements",
    "plan",
    "schematic",
    "pcb",
    "check",
    "export",
)
STAGE_LABELS: dict[str, str] = {
    "created": "建档初始化",
    "requirements": "需求账本",
    "plan": "方案选型与计划门",
    "schematic": "原理图编译",
    "pcb": "PCB 布局布线",
    "check": "原生 DRC 与归因",
    "export": "导出与交付",
}

DEFECT_CATEGORIES: tuple[str, ...] = (
    "datasheet",
    "contract",
    "library",
    "wiring",
    "pcb",
    "collision",
    "env",
)
DEFECT_CATEGORY_LABELS: dict[str, str] = {
    "datasheet": "选型/参数越限",
    "contract": "模块/接口契约",
    "library": "符号/封装/焊盘",
    "wiring": "原理图连通/命名",
    "pcb": "布局/层叠/电源岛",
    "collision": "碰撞/短接/DRC",
    "env": "环境/工具缺失",
}

STUDIO_INTERNAL_TOOLS: list[dict[str, Any]] = [
    {
        "name": "studio_jlc_batch_resolve",
        "description": "批量毫秒级查询真实立创商城/嘉立创系统库器件（LCSC料号、MPN、封装、真实物理引脚数与脚序）。新建原理图时第 1 轮把所有 IC/连接器/特殊器件合并成 1 次调用！简单 0603/0402 阻容可跳过（eda_sch_build 自动绑定基础库）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "maxItems": 30,
                    "items": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "lcsc": {"type": "string"},
                            "need_pins": {"type": "boolean"},
                            "limit": {"type": "integer"},
                        },
                    },
                },
                "limit_per_item": {"type": "integer"},
            },
            "required": ["items"],
        },
    },
    {
        "name": "studio_ask_user",
        "description": "向用户发出结构化追问卡片（单选/多选/文本参数），用于确认电压上限、FPC 针序、层数与约束。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "question": {"type": "string"},
                "field_key": {"type": "string"},
                "input_type": {"type": "string", "enum": ["single_select", "multi_select", "text"]},
                "options": {"type": "array", "items": {"type": "string"}},
                "default_assumption": {"type": "string"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "studio_emit_plan_gate",
        "description": "提交方案选型计划门（WAITING_CONFIRMATION），列出目标指标、选定料号、AI 默认假设与被否决方案，等待用户批准。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "scope": {"type": "string"},
                "metrics": {"type": "array", "items": {"type": "object"}},
                "selected_parts": {"type": "array", "items": {"type": "object"}},
                "default_assumptions": {"type": "array", "items": {"type": "string"}},
                "rejected_alternatives": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "studio_ledger_update",
        "description": "增量更新项目需求账本（requirements_ledger.json），明确区分已确认约束与 AI 默认假设。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_summary": {"type": "string"},
                "constraints": {"type": "array", "items": {"type": "object"}},
                "prohibitions": {"type": "array", "items": {"type": "string"}},
                "confirmed_items": {"type": "array", "items": {"type": "string"}},
                "assumed_items": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "merge": {"type": "boolean"},
            },
        },
    },
    {
        "name": "studio_selection_update",
        "description": "增量更新选型会话（selection_session.json），沉淀已选器件/针序核对结果与被否决方案及原因。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "decisions": {"type": "array", "items": {"type": "object"}},
                "rejected_alternatives": {"type": "array", "items": {"type": "object"}},
                "merge": {"type": "boolean"},
            },
        },
    },
    {
        "name": "studio_part_fact_query",
        "description": "检索本地可复用器件实证事实库（~/.agent-eda/part_facts/），避免重复踩坑或重复烧 Token。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "studio_part_fact_save",
        "description": "将已核实的器件硬事实（电压上限、针序、电容介质、焊盘坑）沉淀至本地可复用事实库。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mpn": {"type": "string"},
                "lcsc": {"type": "string"},
                "category": {"type": "string"},
                "voltage_limits": {"type": "string"},
                "pinout_notes": {"type": "string"},
                "capacitance_or_dielectric_notes": {"type": "string"},
                "footprint_pitfalls": {"type": "string"},
                "source_ref": {"type": "string"},
            },
        },
    },
    {
        "name": "studio_datasheet_slice",
        "description": "按页码和关键字对本地数据手册做精准切片（只返回命中段落，严禁把全文灌入上下文）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "max_pages": {"type": "integer"},
                "max_chars": {"type": "integer"},
            },
            "required": ["path", "keywords"],
        },
    },
]

# Focused 6–12 tool allowlists per stage (exact names from mcp_server.TOOLS + Studio internal tools)
STAGE_TOOL_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "created": (
        "eda_get_roadmap",
        "eda_detect_env",
        "eda_init_workspace",
        "eda_workflow_check",
        "studio_ledger_update",
        "studio_part_fact_query",
    ),
    "requirements": (
        "studio_jlc_batch_resolve",
        "studio_ask_user",
        "studio_ledger_update",
        "studio_part_fact_query",
        "studio_part_fact_save",
        "studio_datasheet_slice",
        "eda_lcsc_pins",
        "eda_parts_search",
        "eda_calc_impedance",
        "eda_spec_check",
        "eda_get_roadmap",
    ),
    "plan": (
        "studio_jlc_batch_resolve",
        "studio_emit_plan_gate",
        "studio_ask_user",
        "studio_ledger_update",
        "studio_selection_update",
        "studio_part_fact_query",
        "studio_part_fact_save",
        "eda_plan_init",
        "eda_pinmux_check",
        "eda_blocks_list",
        "eda_block_show",
        "eda_calc_impedance",
    ),
    "schematic": (
        "eda_sch_build",
        "eda_sch_patch",
        "eda_sch_audit",
        "eda_sch_panel",
        "eda_pinmux_check",
        "eda_audit_netlist",
        "eda_solve_physics",
        "eda_bom_optimize",
        "eda_export_spice",
        "studio_part_fact_save",
        "studio_selection_update",
    ),
    "pcb": (
        "eda_plan_init",
        "eda_pcb_place",
        "eda_pcb_route",
        "eda_pcb_pour_and_fanout",
        "eda_pcb_silk_align",
        "eda_ground_stitch",
        "eda_keepout_gen",
        "eda_crystal_macro",
        "eda_route_plan",
        "eda_pin_swap",
        "eda_audit_power_integrity",
        "eda_pcb_audit",
    ),
    "check": (
        "eda_client_verify",
        "eda_tapeout_signoff",
        "eda_pcb_audit",
        "eda_signoff_audit",
        "eda_diff_revisions",
        "eda_review_snapshot",
        "eda_eprj3_gates",
        "eda_render_lens",
        "eda_verify_firmware_contract",
        "studio_datasheet_slice",
    ),
    "export": (
        "eda_export_handoff",
        "eda_export_ibom",
        "eda_sch_annotate",
        "eda_client_open",
        "eda_tapeout_signoff",
        "eda_generate_showcase",
        "studio_part_fact_save",
    ),
}

_MCP_TOOL_MAP: dict[str, dict[str, Any]] = {t["name"]: t for t in MCP_TOOLS}
_INTERNAL_TOOL_MAP: dict[str, dict[str, Any]] = {t["name"]: t for t in STUDIO_INTERNAL_TOOLS}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _sha_short(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


# Dual-mode copilot support: "free" liberates strong models with concise prompt & cross-stage power tools;
# "strict" enforces narrow stage allowlists & step-by-step confirmation rules.
COPILOT_MODES: tuple[str, ...] = ("free", "strict")

# Curated 37-tool cross-stage power set for strong models in free mode (never mutates mcp_server.TOOLS)
FREE_MODE_POWER_TOOLS: tuple[str, ...] = (
    "studio_jlc_batch_resolve",
    "studio_ask_user",
    "studio_emit_plan_gate",
    "studio_ledger_update",
    "studio_selection_update",
    "studio_part_fact_query",
    "studio_part_fact_save",
    "studio_datasheet_slice",
    "eda_get_roadmap",
    "eda_detect_env",
    "eda_init_workspace",
    "eda_blocks_list",
    "eda_block_show",
    "eda_parts_search",
    "eda_lcsc_pins",
    "eda_calc_impedance",
    "eda_pinmux_check",
    "eda_audit_netlist",
    "eda_solve_physics",
    "eda_plan_init",
    "eda_sch_build",
    "eda_sch_patch",
    "eda_sch_panel",
    "eda_sch_audit",
    "eda_pcb_place",
    "eda_pcb_route",
    "eda_pcb_pour_and_fanout",
    "eda_ground_stitch",
    "eda_keepout_gen",
    "eda_pcb_silk_align",
    "eda_audit_power_integrity",
    "eda_pcb_audit",
    "eda_render_lens",
    "eda_client_verify",
    "eda_client_project",
    "eda_client_open",
    "eda_tapeout_signoff",
    "eda_export_handoff",
)

_ARTIFACT_WATCH_EXTS = frozenset({".svg", ".png", ".jpg", ".jpeg", ".json", ".csv"})
_ARTIFACT_SKIP_DIRS = frozenset({"checkpoints", "__pycache__", "node_modules", ".git"})
_ARTIFACT_SKIP_FILES = frozenset({"events.jsonl", "session_state.json", "issues.jsonl"})


def get_tools_for_stage(stage: str, *, copilot_mode: str = "strict") -> list[dict[str, Any]]:
    """Return compact stage-scoped or free-mode power tool schemas (never mutates mcp_server.TOOLS)."""
    allow = (
        FREE_MODE_POWER_TOOLS
        if copilot_mode == "free"
        else STAGE_TOOL_ALLOWLIST.get(stage, STAGE_TOOL_ALLOWLIST["requirements"])
    )
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for name in allow:
        if name in seen:
            continue
        seen.add(name)
        if name in _INTERNAL_TOOL_MAP:
            out.append(_INTERNAL_TOOL_MAP[name])
        elif name in _MCP_TOOL_MAP:
            out.append(_MCP_TOOL_MAP[name])
    return out


def classify_defect_category(
    *,
    code: str = "",
    message: str = "",
    diagnosis: dict[str, Any] | None = None,
) -> str:
    """Classify a finding or R4 diagnosis into one of the 7 canonical Studio defect categories."""
    blob = f"{code} {message}".lower()
    if diagnosis:
        primary = str(diagnosis.get("primary_class") or "").lower()
        if any(k in primary for k in ("env", "missing", "tool", "unavailable", "spice_unavailable")):
            return "env"
        if any(k in primary for k in ("model", "datasheet", "spec", "limit")):
            return "datasheet"
        if any(k in primary for k in ("contract", "interface", "pinmux")):
            return "contract"
    if any(k in blob for k in ("unmeasured", "not found", "missing binary", "ngspice", "timeout", "unavailable", "extractor")):
        return "env"
    if any(k in blob for k in ("overvolt", "vmax", "rating", "derating", "datasheet", "psram_1p8", "thermal", "ampacity")):
        return "datasheet"
    if any(k in blob for k in ("pinmux", "contract", "mismatch", "af_", "strapping", "firmware")):
        return "contract"
    if any(k in blob for k in ("footprint", "pad", "symbol", "lcsc", "via_in_pad", "silk", "partid")):
        return "library"
    if any(k in blob for k in ("erc", "dangling", "unconnected", "floating", "net name", "spell", "dup_net", "opc")):
        return "wiring"
    if any(k in blob for k in ("short", "collision", "overlap", "clearance", "drc", "bridge", "unrouted")):
        return "collision"
    if any(k in blob for k in ("stackup", "impedance", "pour", "split", "seam", "island", "keepout", "stitch", "skew", "return")):
        return "pcb"
    return "pcb"


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    return max(1, chars // 3)


def _combine_verdicts(*verdicts: str | None) -> str:
    norm = [str(v).upper() for v in verdicts if v]
    if not norm:
        return "UNMEASURED"
    if "FAIL" in norm:
        return "FAIL"
    if "UNMEASURED" in norm:
        return "UNMEASURED"
    return "PASS"


def build_system_prompt(
    stage: str,
    project_name: str,
    req_rev: int,
    sel_rev: int,
    *,
    copilot_mode: str = "free",
    project_dir: Path | None = None,
    run_dir: Path | None = None,
    active_board_path: str | None = None,
) -> str:
    """Build hardware-engineering system prompt: concise/liberating for 'free', step-gated for 'strict'."""
    pdir = str(project_dir) if project_dir is not None else "<project_dir>"
    rdir = str(run_dir) if run_dir is not None else "<run_dir>"
    board_line = (
        f"当前已绑定板卡：{active_board_path}（已有工程勿重跑 eda_sch_build，除非用户明确要求重建；修改时输出到 {pdir}/board_eprj3 或新文件）"
        if active_board_path
        else f"从零建板推荐 out_dir={pdir}/board_eprj3"
    )
    if copilot_mode == "free":
        return (
            f"你是 AgentEDA-Flow Studio v{STUDIO_VERSION} 硬件工程协驾（{AUTHOR_NAME} · @{AUTHOR_GITHUB}）。\n"
            f"工程：{project_name} | 阶段：{STAGE_LABELS.get(stage, stage)} | ledger rev={req_rev} | selection rev={sel_rev}\n"
            f"路径：project_dir={pdir} | run_dir={rdir} | {board_line}\n"
            "原则（极速 2 轮直出原理图 · 薄编排 · 厚物理外挂，严禁嘉立创原生自动布局/布线与盲猜坐标）：\n"
            "1. **极速选型**：第 1 轮只需调用 **1 次 `studio_jlc_batch_resolve(items=[{query,lcsc,need_pins:true}])`** 把所有 IC/连接器/稳压/ESD/晶振合并批量直查嘉立创系统库并缓存真实引脚焊盘（**严禁**反复多轮搜索阻容或替代料，**严禁**一轮一个串行调 `eda_parts_search`，跳过普通 `0603/0402` 阻容，`eda_sch_build` 自动绑定 JLCPCB 基础库；无环境异常时跳过 `eda_get_roadmap`/`eda_detect_env`）。\n"
            "2. **极速编译**：第 2 轮立即调用 `eda_sch_build(spec={board_name,preset:\"carbon-a4\",passive_package:\"0603\",sheets:[...],parts:[{id,mpn,lcsc,value,sheet:1,block,pins:{\"1\":\"NET\"}}],blocks:[{title,sheet:1,parts:[...]}]},out_dir=\"<project_dir>/board_eprj3\",use_client_lib=false)` 编译出图（`studio_jlc_batch_resolve` 已缓存真实引脚焊盘，用 `use_client_lib=false` 可保持嘉立创全在线且秒级编译！），再 `eda_sch_panel` + `eda_sch_audit(strict_opc=true,strict_visual=true)` + `eda_pinmux_check`。`>35` 器件多页大板先编第 1 页（省略 NC 脚），后续页 `eda_sch_patch` 增量追加（支持 `sheet_names` 改名）。\n"
            "3. 若用户要求继续做 PCB：`eda_plan_init` → `eda_pcb_place(auto_plan=true,auto_resize_board=true,corner_radius_mil=118)` → `eda_pcb_route(engine=\"hybrid\"|\"builtin\",plan_path=\"<project_dir>/board_eprj3/board_plan.json\",with_fanout_and_pour=true,timeout_s=150,max_passes=14)` → `eda_ground_stitch` → `eda_pcb_silk_align` → `eda_pcb_audit`+`eda_client_verify`。结论必须来自真实工具返回，未测项标 UNMEASURED。\n"
            "4. 关键电气边界缺失或用户要求拍板时，用 `studio_ask_user` / `studio_emit_plan_gate` 暂停确认。"
        )
    return (
        f"你是 AgentEDA-Flow Studio v{STUDIO_VERSION} 的专属硬件工程 Agent（作者 {AUTHOR_NAME}，GitHub @{AUTHOR_GITHUB}）。\n"
        f"当前工程：{project_name}；当前阶段：{stage}（{STAGE_LABELS.get(stage, stage)}）；"
        f"需求账本 rev={req_rev}，选型会话 rev={sel_rev}。\n"
        f"工作路径：project_dir={pdir}；run_dir={rdir}；{board_line}\n"
        "标准 6 阶段流水线（严禁跳过或用原生自动布局/自动布线替代）：\n"
        "- 从零新建（Greenfield）：**第 1 轮必须把所有 IC/连接器/稳压/晶振合并成 1 次 `studio_jlc_batch_resolve(items=[{query,lcsc,need_pins:true}])`** 直连嘉立创系统库并缓存真实引脚焊盘（跳过普通 `0603/0402` 阻容，禁止逐颗串行搜索） → "
        "用 `eda_sch_build`（推荐 `preset: \"carbon-a4\"`, `passive_package: \"0603\"`, `sheets: [...]`, `parts[{id,mpn,lcsc,value,sheet:1,block,pins}]`, `blocks[{title,sheet:1,parts}]`, `out_dir=\"<project_dir>/board_eprj3\"`, `use_client_lib=false`）编译带黑色虚线模块框的原理图 → "
        "`eda_sch_panel` 补右侧红字 PCB 布局建议面板 → `eda_sch_audit(strict_opc=true, strict_visual=true)` + `eda_pinmux_check` + `eda_solve_physics` → "
        "`eda_plan_init` 规划板框与分区 → `eda_pcb_place(auto_plan=true, auto_resize_board=true, corner_radius_mil=118)` 规则布局 → "
        "`eda_pcb_route(engine=\"builtin\"|\"hybrid\"|\"freerouting\", with_fanout_and_pour=true)` 45°/规则布线 → "
        "`eda_ground_stitch` 缝合地孔 → `eda_pcb_silk_align` 零压盘丝印对齐 → `eda_pcb_audit`（P1–P15）+ `eda_client_verify(run_sch_drc=true, run_pcb_drc=true, rebuild_pours=true)`。\n"
        "- 已有 `.epro2`/`.eprj3` 板卡：禁止擅自重跑 `eda_sch_build`；直接对 `active_board_path` 执行审计（`eda_pcb_audit` / `eda_audit_power_integrity` / `eda_sch_audit`）或规则重排重布（输出到 `project_dir` 内新路径）。\n"
        "铁律：\n"
        "1. 所有数字结论（线宽、引脚号、压降、BOM 费用、DRC/LVS 状态）必须来自工具真实返回，严禁编造；\n"
        "2. 未实测项必须标为 UNMEASURED，不得冒充 PASS；\n"
        "3. 关键边界缺失（电压上限、FPC 针序、层数、尺寸）用 `studio_ask_user` 发起结构化追问；\n"
        "4. 方案确定后必须调用 `studio_emit_plan_gate` 提交计划门等待人工批准，未批准前禁止批量建板布线；\n"
        "5. 被否决的器件/方案必须写入 `studio_selection_update.rejected_alternatives`，避免后续重复推荐；\n"
        "6. 核实的器件硬事实用 `studio_part_fact_save` 沉淀；两脚阻容/LED(`R/C/L/LED`)优先查本地库(`live=false`)且免调 `eda_lcsc_pins`；连接器位号统一用 `CN1/CN2`（满足 G3_DESIGNATOR）；严禁嘉立创原生自动布局与自动布线，严禁盲猜坐标手绘。"
    )


def _build_5point_fallback_summary(
    *,
    stage: str,
    project_dir: Path,
    run_dir: Path,
    req_data: dict[str, Any],
    sel_data: dict[str, Any],
    plan_gate: dict[str, Any] | None,
    issues: list[dict[str, Any]],
) -> str:
    constraints = req_data.get("constraints") or []
    prohibitions = req_data.get("prohibitions") or []
    open_qs = req_data.get("open_questions") or []
    decisions = sel_data.get("decisions") or []
    rejected = sel_data.get("rejected_alternatives") or []
    open_issues = [x for x in issues if str(x.get("status", "open")).lower() != "closed"]
    remaining_stages = [STAGE_LABELS[s] for s in STAGES[STAGES.index(stage) :]] if stage in STAGES else list(STAGE_LABELS.values())

    lines = [
        "1. 目标与硬约束："
        + (str(req_data.get("target_summary") or "待补充"))
        + (f"；约束 {len(constraints)} 条" if constraints else "")
        + (f"；禁止项：{'；'.join(str(p) for p in prohibitions[:5])}" if prohibitions else ""),
        "2. 已冻结决定与被否决方案："
        + (
            "已选 " + "、".join(str(d.get("mpn") or d.get("module") or "?") for d in decisions[:8])
            if decisions
            else "暂无已冻结选型"
        )
        + (
            "；已否决 " + "；".join(f"{r.get('mpn', '?')}（{r.get('reason', '未注原因')}）" for r in rejected[:6])
            if rejected
            else ""
        ),
        f"3. 关键文件完整路径：工程={project_dir}；运行目录={run_dir}；"
        f"需求账本={run_dir / 'requirements_ledger.json'}；选型会话={run_dir / 'selection_session.json'}；"
        f"事件日志={run_dir / 'events.jsonl'}；问题账本={run_dir / 'issues.jsonl'}",
        f"4. 未完成顺序与待决项：待推进 {' -> '.join(remaining_stages)}"
        + (f"；待用户拍板：{'；'.join(str(q) for q in open_qs[:5])}" if open_qs else "")
        + (f"；未闭环问题 {len(open_issues)} 项" if open_issues else ""),
        f"5. 账本与快照修订号：requirements_ledger.rev={req_data.get('rev', 0)}；"
        f"selection_session.rev={sel_data.get('rev', 0)}；"
        f"plan_hash={(plan_gate or {}).get('plan_hash', 'none')}；"
        f"plan_status={(plan_gate or {}).get('status', 'NONE')}；"
        f"open_issues={len(open_issues)}",
    ]
    return "\n".join(lines)


class EventBus:
    """Append-only `events.jsonl` store with monotonic IDs and live SSE fan-out."""

    def __init__(self, run_dir: Path) -> None:
        self.events_path = Path(run_dir) / "events.jsonl"
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self._next_id = self._scan_last_id() + 1

    def _scan_last_id(self) -> int:
        if not self.events_path.is_file():
            return 0
        last_id = 0
        try:
            for line in self.events_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                last_id = max(last_id, int(obj.get("id") or 0))
        except Exception:
            pass
        return last_id

    def publish(self, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            ev = {
                "id": self._next_id,
                "ts": _utc_now(),
                "type": event_type,
                "data": data or {},
            }
            self._next_id += 1
            raw = json.dumps(ev, ensure_ascii=False) + "\n"
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(raw)
                fh.flush()
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass
        return ev

    def replay_since(self, last_event_id: int = 0, limit: int = 2000) -> list[dict[str, Any]]:
        if not self.events_path.is_file():
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            lines = self.events_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if int(ev.get("id") or 0) > last_event_id:
                out.append(ev)
                if len(out) >= limit:
                    break
        return out

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=512)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)


class StudioProjectSession:
    """Persistent, resumable 7-stage Hardware Agent session for one local project."""

    STATE_SCHEMA = "agent-eda-flow/studio-session/v1"

    def __init__(
        self,
        *,
        project_id: str,
        name: str,
        project_dir: Path,
        run_dir: Path,
        profile_store: ProfileStore,
        part_facts_store: PartFactsStore,
        webhook_notifier: WebhookNotifier,
        context_token_threshold: int = 28000,
        max_stage_retries: int = 4,
        max_tool_calls_per_turn: int = 96,
        copilot_mode: str = "free",
        transport: TransportFn | None = None,
        tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.project_id = project_id
        self.name = name
        self.project_dir = Path(project_dir).resolve()
        self.run_dir = Path(run_dir).resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "checkpoints").mkdir(parents=True, exist_ok=True)

        self.state_path = self.run_dir / "session_state.json"
        self.issues_path = self.run_dir / "issues.jsonl"
        self.profile_store = profile_store
        self.part_facts_store = part_facts_store
        self.webhook_notifier = webhook_notifier
        self.req_ledger = RequirementsLedger(self.run_dir)
        self.sel_session = SelectionSession(self.run_dir)
        self.events = EventBus(self.run_dir)

        self.context_token_threshold = context_token_threshold
        self.max_stage_retries = max_stage_retries
        self.max_tool_calls_per_turn = max_tool_calls_per_turn
        self._default_copilot_mode = copilot_mode if copilot_mode in COPILOT_MODES else "free"
        self.transport = transport
        self.tool_executor = tool_executor
        self._lock = threading.Lock()
        self._cancel_flag = threading.Event()
        self._busy = False

        self.state = self._load_or_init_state()
        self.usage = UsageLedger.from_dict(self.state.get("usage"))
        if not self.events.events_path.is_file():
            self.events.publish(
                "stage_changed",
                {"stage": self.state["stage"], "label": STAGE_LABELS[self.state["stage"]], "verdict": "UNMEASURED"},
            )

    def _load_or_init_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded.setdefault("stage_verdicts", {s: "UNMEASURED" for s in STAGES})
                    loaded.setdefault("messages", [])
                    loaded.setdefault("compaction_seq", 0)
                    loaded.setdefault("stage_retries", {})
                    loaded.setdefault("no_progress_streak", 0)
                    loaded.setdefault("copilot_mode", self._default_copilot_mode)
                    loaded.setdefault("active_board_path", None)
                    if loaded.get("copilot_mode") not in COPILOT_MODES:
                        loaded["copilot_mode"] = "free"
                    return loaded
            except Exception:
                pass
        cfg = self.profile_store.load_config()
        state = {
            "schema": self.STATE_SCHEMA,
            "studio_version": STUDIO_VERSION,
            "author": AUTHOR_NAME,
            "github": f"@{AUTHOR_GITHUB}",
            "project_id": self.project_id,
            "name": self.name,
            "project_dir": str(self.project_dir),
            "run_dir": str(self.run_dir),
            "active_board_path": None,
            "stage": "requirements",
            "status": "IDLE",
            "copilot_mode": self._default_copilot_mode,
            "stage_verdicts": {s: ("PASS" if s == "created" else "UNMEASURED") for s in STAGES},
            "messages": [],
            "pending_question": None,
            "plan_gate": None,
            "last_compaction": None,
            "compaction_seq": 0,
            "stage_retries": {},
            "last_issue_fingerprint": None,
            "no_progress_streak": 0,
            "brake_state": None,
            "plugin_context": None,
            "usage": UsageLedger(budget_limit_cny=float(cfg.get("budget_limit_cny", 20.0))).to_dict(),
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        _atomic_write_json(self.state_path, state)
        return state

    def _save_state(self) -> None:
        self.state["usage"] = self.usage.to_dict()
        self.state["updated_at"] = _utc_now()
        _atomic_write_json(self.state_path, self.state)

    def load_issues(self) -> list[dict[str, Any]]:
        if not self.issues_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.issues_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return rows

    def record_issue(
        self,
        *,
        code: str,
        message: str,
        severity: str = "error",
        status: str = "open",
        refs: list[str] | None = None,
        diagnosis: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cat = classify_defect_category(code=code, message=message, diagnosis=diagnosis)
        row = {
            "id": f"iss_{uuid.uuid4().hex[:8]}",
            "ts": _utc_now(),
            "stage": self.state["stage"],
            "code": code,
            "category": cat,
            "category_label": DEFECT_CATEGORY_LABELS[cat],
            "severity": severity,
            "status": status,
            "refs": refs or [],
            "message": message,
        }
        with self.issues_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    def get_issues_summary(self) -> dict[str, Any]:
        rows = self.load_issues()
        by_id: dict[str, dict[str, Any]] = {}
        for r in rows:
            by_id[str(r.get("id") or len(by_id))] = r
        opened = len(by_id)
        closed = sum(1 for r in by_id.values() if str(r.get("status", "")).lower() == "closed")
        still_open = [r for r in by_id.values() if str(r.get("status", "open")).lower() != "closed"]
        by_cat: dict[str, int] = {c: 0 for c in DEFECT_CATEGORIES}
        for r in still_open:
            cat = str(r.get("category") or "pcb")
            by_cat[cat] = by_cat.get(cat, 0) + 1
        return {
            "opened": opened,
            "closed": closed,
            "still_open": len(still_open),
            "by_category": by_cat,
            "items": list(by_id.values()),
        }

    def set_copilot_mode(self, mode: str) -> str:
        """Switch session copilot mode between 'free' (model-liberating) and 'strict' (stage-gated)."""
        normalized = str(mode or "").strip().lower()
        if normalized not in COPILOT_MODES:
            raise ValueError(f"Unsupported copilot mode: {mode!r} (expected one of {COPILOT_MODES})")
        self.state["copilot_mode"] = normalized
        self._save_state()
        self.events.publish("mode_changed", {"copilot_mode": normalized})
        return normalized

    def _is_exportable_board_path(self, raw_path: str | Path | None) -> bool:
        if not raw_path:
            return False
        try:
            p = Path(str(raw_path)).resolve()
        except OSError:
            return False
        if not p.exists():
            return False
        if p.is_file() and p.suffix.lower() in {".epro2", ".eprj3"}:
            return True
        if p.is_dir():
            return any(p.glob("*.eprj3")) or any(p.rglob("*.esch*")) or any(p.rglob("*.epcb*"))
        return False

    def set_active_board_path(self, path: Path | str) -> str:
        resolved = str(Path(str(path)).resolve())
        self.state["active_board_path"] = resolved
        self._save_state()
        self.events.publish("board_updated", {"board_path": resolved})
        return resolved

    def _track_tool_board_and_stage(self, tool_name: str, args: dict[str, Any], tool_res: dict[str, Any]) -> None:
        """Auto-track the active `.eprj3`/`.epro2` output path and advance session stage after tool runs."""
        if not tool_res.get("ok"):
            return
        board_tools = {
            "eda_sch_build",
            "eda_sch_patch",
            "eda_sch_panel",
            "eda_pcb_place",
            "eda_pcb_route",
            "eda_pcb_pour_and_fanout",
            "eda_ground_stitch",
            "eda_keepout_gen",
            "eda_pcb_silk_align",
            "eda_auto_layout",
        }
        if tool_name in board_tools:
            candidates: list[str] = []
            inner = tool_res.get("result")
            if isinstance(inner, dict):
                for k in ("out_dir", "project_dir", "out_path", "output_path", "path"):
                    if inner.get(k):
                        candidates.append(str(inner[k]))
            for k in ("out_dir", "out_path", "project_path"):
                if args.get(k):
                    candidates.append(str(args[k]))
            for cand_raw in candidates:
                try:
                    cp = Path(cand_raw).resolve()
                    in_scope = False
                    for root in (self.project_dir, self.run_dir):
                        try:
                            cp.relative_to(root.resolve())
                            in_scope = True
                            break
                        except ValueError:
                            continue
                    if in_scope and self._is_exportable_board_path(cp):
                        if self.state.get("active_board_path") != str(cp):
                            self.set_active_board_path(cp)
                        if tool_name in {"eda_sch_build", "eda_sch_patch", "eda_sch_panel"}:
                            try:
                                from .sch_builder import extract_live_schematic_preview

                                preview = extract_live_schematic_preview(cp)
                                if preview.get("sheets"):
                                    self.events.publish(
                                        "schematic_compiled",
                                        {
                                            "board_path": str(cp),
                                            "tool": tool_name,
                                            "preview": preview,
                                        },
                                    )
                            except Exception:
                                pass
                        break
                except OSError:
                    continue

        stage_map = {
            "eda_sch_build": "schematic",
            "eda_sch_patch": "schematic",
            "eda_sch_panel": "schematic",
            "eda_sch_audit": "schematic",
            "eda_plan_init": "pcb",
            "eda_pcb_place": "pcb",
            "eda_pcb_route": "pcb",
            "eda_pcb_pour_and_fanout": "pcb",
            "eda_ground_stitch": "pcb",
            "eda_keepout_gen": "pcb",
            "eda_pcb_silk_align": "pcb",
            "eda_auto_layout": "pcb",
            "eda_pcb_audit": "check",
            "eda_client_verify": "check",
            "eda_tapeout_signoff": "check",
            "eda_export_handoff": "export",
            "eda_client_project": "export",
        }
        target_stage = stage_map.get(tool_name)
        if target_stage and target_stage in STAGES:
            inner = tool_res.get("result")
            verdict_val: str | None = None
            if isinstance(inner, dict):
                if inner.get("passed") is True:
                    verdict_val = "PASS"
                elif inner.get("passed") is False:
                    verdict_val = "FAIL"
                elif str(inner.get("verdict") or "").upper() in {"PASS", "FAIL", "UNMEASURED"}:
                    verdict_val = str(inner["verdict"]).upper()
            changed = self.state["stage"] != target_stage
            if verdict_val:
                self.state["stage_verdicts"][target_stage] = verdict_val
            if changed:
                self.state["stage"] = target_stage
                self._save_state()
                self.events.publish(
                    "stage_changed",
                    {
                        "stage": target_stage,
                        "label": STAGE_LABELS[target_stage],
                        "stage_verdicts": dict(self.state["stage_verdicts"]),
                    },
                )
            elif verdict_val:
                self._save_state()

    def _artifact_signature(self) -> tuple[tuple[str, int], ...]:
        """Lightweight depth-bounded snapshot of visual/report artifacts for live viewport pushes."""
        entries: list[tuple[str, int]] = []
        for root in (self.project_dir, self.run_dir):
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                rel_dir = Path(dirpath).relative_to(root)
                if len(rel_dir.parts) >= 3:
                    dirnames[:] = []
                else:
                    dirnames[:] = [d for d in dirnames if d not in _ARTIFACT_SKIP_DIRS]
                for fn in filenames:
                    if fn in _ARTIFACT_SKIP_FILES:
                        continue
                    ext = Path(fn).suffix.lower()
                    if ext not in _ARTIFACT_WATCH_EXTS:
                        continue
                    fp = Path(dirpath) / fn
                    try:
                        st = fp.stat()
                        entries.append((str(fp), int(st.st_mtime_ns)))
                    except OSError:
                        continue
        entries.sort()
        return tuple(entries)

    def snapshot(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "name": self.name,
            "project_dir": str(self.project_dir),
            "run_dir": str(self.run_dir),
            "active_board_path": self.state.get("active_board_path"),
            "has_exportable_board": self._is_exportable_board_path(self.state.get("active_board_path")),
            "stage": self.state["stage"],
            "stage_label": STAGE_LABELS.get(self.state["stage"], self.state["stage"]),
            "status": self.state["status"],
            "copilot_mode": self.state.get("copilot_mode", "free"),
            "busy": self._busy,
            "overall_verdict": _combine_verdicts(*self.state["stage_verdicts"].values()),
            "stage_verdicts": self.state["stage_verdicts"],
            "pending_question": self.state.get("pending_question"),
            "plan_gate": self.state.get("plan_gate"),
            "last_compaction": self.state.get("last_compaction"),
            "brake_state": self.state.get("brake_state"),
            "requirements_ledger": self.req_ledger.load(),
            "selection_session": self.sel_session.load(),
            "issues_summary": self.get_issues_summary(),
            "plugin_context": self.state.get("plugin_context"),
            "usage": self.usage.to_dict(),
            "messages_count": len(self.state.get("messages") or []),
            "updated_at": self.state["updated_at"],
        }

    def set_stage(self, new_stage: str, *, verdict: str | None = None) -> None:
        if new_stage not in STAGES:
            raise ValueError(f"Unknown stage: {new_stage}")
        if verdict in {"PASS", "FAIL", "UNMEASURED"}:
            self.state["stage_verdicts"][self.state["stage"]] = verdict
        self.state["stage"] = new_stage
        self._save_state()
        self.events.publish(
            "stage_changed",
            {
                "stage": new_stage,
                "label": STAGE_LABELS[new_stage],
                "stage_verdicts": dict(self.state["stage_verdicts"]),
            },
        )

    def _trigger_brake(self, kind: str, message: str, suggestion: str) -> dict[str, Any]:
        brake = {
            "kind": kind,
            "stage": self.state["stage"],
            "message": message,
            "suggestion": suggestion,
            "ts": _utc_now(),
        }
        self.state["status"] = "PAUSED_BRAKE"
        self.state["brake_state"] = brake
        self._save_state()
        self.events.publish("brake_triggered", brake)
        self.webhook_notifier.notify(
            project_id=self.project_id,
            project_name=self.name,
            event_type="brake_triggered",
            summary=f"[{kind}] {message}",
            stage=self.state["stage"],
        )
        return brake

    def check_no_progress(self, fingerprint: str) -> bool:
        """Return True and pause via `no_progress` brake if fingerprint repeats twice in a row."""
        prev = self.state.get("last_issue_fingerprint")
        if prev is not None and fingerprint == prev:
            self.state["no_progress_streak"] = int(self.state.get("no_progress_streak") or 0) + 1
        else:
            self.state["no_progress_streak"] = 0
        self.state["last_issue_fingerprint"] = fingerprint
        self._save_state()
        if self.state["no_progress_streak"] >= 2:
            self._trigger_brake(
                "no_progress",
                "连续 2 轮几何指纹与未闭环问题集合没有实质变化，已自动刹车以节省 Token。",
                "建议指定具体修改目标（如调整板框尺寸、更换封装、修改层数或手动确认冲突脚位）后继续。",
            )
            return True
        return False

    def record_stage_retry(self, stage: str | None = None) -> bool:
        st = stage or self.state["stage"]
        cnt = int((self.state.get("stage_retries") or {}).get(st) or 0) + 1
        self.state.setdefault("stage_retries", {})[st] = cnt
        self._save_state()
        if cnt >= self.max_stage_retries:
            self._trigger_brake(
                "gate_exhausted",
                f"阶段 {STAGE_LABELS.get(st, st)} 已重试 {cnt} 轮仍未通过门禁，已暂停等待人工介入。",
                "请检查问题账本中的 7 类缺陷归因，先修复根因约束或切换更强模型后再恢复。",
            )
            return True
        return False

    def compact_context(self, *, use_llm: bool = True) -> dict[str, Any]:
        """Run hardware 5-point pointer compaction and discard raw tool outputs from history."""
        req_data = self.req_ledger.load()
        sel_data = self.sel_session.load()
        issues = self.load_issues()
        fallback = _build_5point_fallback_summary(
            stage=self.state["stage"],
            project_dir=self.project_dir,
            run_dir=self.run_dir,
            req_data=req_data,
            sel_data=sel_data,
            plan_gate=self.state.get("plan_gate"),
            issues=issues,
        )
        summary = fallback
        compacted_by = "deterministic_fallback"
        if use_llm and self.state.get("messages"):
            worker = self.profile_store.select_profile_for_role("worker")
            api_key = self.profile_store.resolve_api_key(worker)
            if api_key or self.transport is not None or worker.get("preset") == "ollama":
                compact_prompt = (
                    "请把当前硬件工程上下文压缩为严格 5 条简体中文交接摘要：\n"
                    "1. 目标与硬约束（指标、禁止项、指定路线）；\n"
                    "2. 已冻结决定与被否决方案及原因；\n"
                    "3. 涉及文件与目录的完整路径；\n"
                    "4. 未完成顺序与挂起待用户拍板的问题；\n"
                    "5. 需求账本、选型会话、计划门与问题账本修订号。\n"
                    "铁律：彻底丢弃工具原始大输出（长日志、完整网表、检索原文、手册正文），只留结论与路径。"
                )
                digest_src = "\n".join(
                    f"[{m.get('role')}] {str(m.get('content') or '')[:300]}"
                    for m in (self.state.get("messages") or [])[-16:]
                    if m.get("role") in {"user", "assistant"}
                )
                try:
                    resp = chat_completion(
                        worker,
                        api_key=api_key,
                        messages=[
                            {"role": "system", "content": compact_prompt},
                            {"role": "user", "content": f"参考账本事实：\n{fallback}\n\n最近对话：\n{digest_src}"},
                        ],
                        tools=[],
                        max_tokens=1024,
                        transport=self.transport,
                    )
                    self.usage.record(
                        model=worker["model"],
                        role="worker",
                        usage=resp.get("usage"),
                        pricing_cny_per_1m=worker.get("pricing_cny_per_1m"),
                    )
                    txt = str(resp.get("content") or "").strip()
                    if txt:
                        summary = txt
                        compacted_by = worker["model"]
                except Exception:
                    pass

        seq = int(self.state.get("compaction_seq") or 0) + 1
        cp_path = self.run_dir / "checkpoints" / f"compaction_{seq:03d}.md"
        cp_path.write_text(
            f"# 上下文 5 条指针式压缩快照 #{seq}\n\n{summary}\n\n{format_report_footer()}",
            encoding="utf-8",
        )
        old_msgs = self.state.get("messages") or []
        before_tokens = _estimate_tokens(old_msgs)
        kept_tail = [m for m in old_msgs[-2:] if m.get("role") == "user"]
        self.state["messages"] = [
            {"role": "system", "content": f"【压缩交接摘要 #{seq}】\n{summary}"},
            *kept_tail,
        ]
        after_tokens = _estimate_tokens(self.state["messages"])
        info = {
            "seq": seq,
            "path": str(cp_path),
            "compacted_by": compacted_by,
            "tokens_before": before_tokens,
            "tokens_after": after_tokens,
            "summary": summary,
            "ts": _utc_now(),
        }
        self.state["compaction_seq"] = seq
        self.state["last_compaction"] = info
        self._save_state()
        self.events.publish("compaction", info)
        self.events.publish("usage_update", self.usage.to_dict())
        return info

    def _emit_plan_gate(self, args: dict[str, Any]) -> dict[str, Any]:
        req_data = self.req_ledger.load()
        sel_data = self.sel_session.load()
        plan_body = {
            "summary": str(args.get("summary") or ""),
            "scope": str(args.get("scope") or "full_board"),
            "metrics": args.get("metrics") or req_data.get("constraints") or [],
            "selected_parts": args.get("selected_parts") or sel_data.get("decisions") or [],
            "default_assumptions": args.get("default_assumptions") or req_data.get("assumed_items") or [],
            "rejected_alternatives": args.get("rejected_alternatives") or sel_data.get("rejected_alternatives") or [],
            "requirements_rev": req_data.get("rev", 0),
            "selection_rev": sel_data.get("rev", 0),
        }
        plan_hash = _sha_short(plan_body)
        rev = int((self.state.get("plan_gate") or {}).get("rev") or 0) + 1
        snap_path = self.run_dir / "checkpoints" / f"pre_approve_rev{rev}_{plan_hash}.json"
        _atomic_write_json(snap_path, {"snapshot_at": _utc_now(), "state_stage": self.state["stage"], "plan": plan_body})
        gate = {
            "schema": "agent-eda-flow/plan-gate/v1",
            "status": "WAITING_CONFIRMATION",
            "rev": rev,
            "plan_hash": plan_hash,
            "snapshot_path": str(snap_path),
            "created_at": _utc_now(),
            **plan_body,
        }
        self.state["stage"] = "plan"
        self.state["status"] = "WAITING_CONFIRMATION"
        self.state["plan_gate"] = gate
        self._save_state()
        self.events.publish("plan_gate", gate)
        self.webhook_notifier.notify(
            project_id=self.project_id,
            project_name=self.name,
            event_type="waiting_confirmation",
            summary=f"方案计划门已生成（plan_hash={plan_hash}），等待人工拍板：{plan_body['summary'][:120]}",
            stage="plan",
        )
        return {"ok": True, "status": "WAITING_CONFIRMATION", "plan_hash": plan_hash, "rev": rev}

    def decide_plan_gate(
        self,
        action: str,
        *,
        plan_hash: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        gate = self.state.get("plan_gate")
        if not gate:
            raise ValueError("No active plan gate to decide")
        if plan_hash and plan_hash != gate.get("plan_hash"):
            raise ValueError(f"plan_hash mismatch: expected {gate.get('plan_hash')}, got {plan_hash}")

        act = action.lower().strip()
        if act == "approve":
            gate["status"] = "APPROVED"
            gate["approved_at"] = _utc_now()
            gate["decision_note"] = note
            self.state["stage_verdicts"]["plan"] = "PASS"
            self.state["stage"] = "schematic"
            self.state["status"] = "IDLE"
            self.state["brake_state"] = None
            self._save_state()
            self.events.publish("plan_gate", gate)
            self.events.publish(
                "stage_changed",
                {"stage": "schematic", "label": STAGE_LABELS["schematic"], "stage_verdicts": dict(self.state["stage_verdicts"])},
            )
            return gate
        if act == "revise":
            gate["status"] = "REVISE_REQUESTED"
            gate["decision_note"] = note
            self.state["status"] = "IDLE"
            if note:
                self.state["messages"].append({"role": "user", "content": f"【局部修订计划门（保留未提及部分）】{note}"})
            self._save_state()
            self.events.publish("plan_gate", gate)
            return gate
        if act == "reject":
            gate["status"] = "REJECTED"
            gate["decision_note"] = note
            self.state["stage_verdicts"]["plan"] = "FAIL"
            self.state["status"] = "ABORTED"
            self._save_state()
            self.events.publish("plan_gate", gate)
            return gate
        raise ValueError(f"Unsupported plan gate action: {action}")

    def _exec_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Execute internal Studio tool or existing MCP tool. Returns (result, pause_turn)."""
        if name == "studio_jlc_batch_resolve":
            from .eda_client_bridge import batch_resolve_parts_live

            res_b = batch_resolve_parts_live(
                list(args.get("items") or []),
                limit_per_item=int(args.get("limit_per_item") or 5),
            )
            return res_b, False

        if name == "studio_ask_user":
            qcard = {
                "id": f"q_{uuid.uuid4().hex[:8]}",
                "title": str(args.get("title") or "需要你确认的设计边界"),
                "question": str(args.get("question") or ""),
                "field_key": str(args.get("field_key") or ""),
                "input_type": str(args.get("input_type") or "text"),
                "options": list(args.get("options") or []),
                "default_assumption": str(args.get("default_assumption") or ""),
                "ts": _utc_now(),
            }
            self.state["pending_question"] = qcard
            self.state["status"] = "WAITING_USER"
            self._save_state()
            self.events.publish("question_card", qcard)
            self.webhook_notifier.notify(
                project_id=self.project_id,
                project_name=self.name,
                event_type="waiting_confirmation",
                summary=qcard["question"][:150],
                stage=self.state["stage"],
            )
            return {"ok": True, "status": "WAITING_USER", "question_id": qcard["id"]}, True

        if name == "studio_emit_plan_gate":
            return self._emit_plan_gate(args), True

        if name == "studio_ledger_update":
            updated = self.req_ledger.update(
                target_summary=args.get("target_summary"),
                constraints=args.get("constraints"),
                prohibitions=args.get("prohibitions"),
                confirmed_items=args.get("confirmed_items"),
                assumed_items=args.get("assumed_items"),
                open_questions=args.get("open_questions"),
                merge=bool(args.get("merge", True)),
            )
            self.events.publish("ledger_update", {"kind": "requirements", "data": updated})
            return {"ok": True, "rev": updated["rev"]}, False

        if name == "studio_selection_update":
            updated = self.sel_session.update(
                decisions=args.get("decisions"),
                rejected_alternatives=args.get("rejected_alternatives"),
                merge=bool(args.get("merge", True)),
            )
            self.events.publish("ledger_update", {"kind": "selection", "data": updated})
            return {"ok": True, "rev": updated["rev"]}, False

        if name == "studio_part_fact_query":
            hits = self.part_facts_store.query_facts(
                str(args.get("query") or ""),
                limit=int(args.get("limit") or 10),
            )
            return {"ok": True, "count": len(hits), "facts": hits}, False

        if name == "studio_part_fact_save":
            saved = self.part_facts_store.save_fact(args)
            return saved, False

        if name == "studio_datasheet_slice":
            sliced = slice_local_datasheet(
                args.get("path", ""),
                list(args.get("keywords") or []),
                max_pages=int(args.get("max_pages") or 4),
                max_chars=int(args.get("max_chars") or 4000),
            )
            return sliced, False

        # Existing deterministic MCP tool dispatch
        try:
            if self.tool_executor is not None:
                res = self.tool_executor(name, args)
            else:
                res = dispatch_tool(name, args or {})
            return {"ok": True, "result": res}, False
        except Exception as exc:
            diag = None
            try:
                diag = diagnose_failure_evidence(
                    failure_text=f"{type(exc).__name__}: {exc}",
                    context={"tool": name, "stage": self.state["stage"]},
                )
            except Exception:
                pass
            iss = self.record_issue(
                code=f"TOOL_ERROR:{name}",
                message=f"{type(exc).__name__}: {exc}",
                severity="error",
                diagnosis=diag if isinstance(diag, dict) else None,
            )
            self.events.publish("ledger_update", {"kind": "issues", "data": self.get_issues_summary()})
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "issue": iss}, False

    def request_cancel(self) -> None:
        self._cancel_flag.set()

    def run_turn(self, user_message: str, *, role_override: str | None = None) -> dict[str, Any]:
        """Run one complete Agent turn with stage tool scoping, compaction, and 4 brakes."""
        if not self._lock.acquire(blocking=False):
            return {"ok": False, "error": "TURN_ALREADY_RUNNING"}
        self._busy = True
        self._cancel_flag.clear()
        self.state["status"] = "RUNNING"
        self.state["pending_question"] = None
        self.state["brake_state"] = None
        try:
            if user_message.strip():
                self.state["messages"].append({"role": "user", "content": user_message.strip()})
                self._save_state()
                self.events.publish("user_message", {"content": user_message.strip()})

            # Auto-compact before starting if context grew past threshold
            if _estimate_tokens(self.state["messages"]) > self.context_token_threshold:
                self.compact_context(use_llm=True)

            role = role_override or ("architect" if self.state["stage"] in {"requirements", "plan", "check"} else "worker")
            profile = self.profile_store.select_profile_for_role(role)
            api_key = self.profile_store.resolve_api_key(profile)
            if not api_key and self.transport is None and profile.get("preset") != "ollama":
                self.state["status"] = "PAUSED_CONFIG"
                self._save_state()
                msg = (
                    f"未检测到模型配置「{profile['name']}」的 API Key。"
                    f"请在右上角「设置」中填入 Key 或设置环境变量 `{profile.get('api_key_env') or 'API_KEY'}` 后重试。"
                )
                self.events.publish("error", {"code": "MISSING_API_KEY", "message": msg})
                return {"ok": False, "code": "MISSING_API_KEY", "message": msg}

            # Keep budget limit synced with profile config
            cfg = self.profile_store.load_config()
            self.usage.budget_limit_cny = float(cfg.get("budget_limit_cny", self.usage.budget_limit_cny))

            tool_calls_used = 0
            empty_retries = 0
            final_text = ""
            while True:
                if self._cancel_flag.is_set():
                    self.state["status"] = "CANCELLED"
                    self._save_state()
                    self.events.publish("assistant_message", {"content": "已按你的指令暂停当前回合。", "cancelled": True})
                    return {"ok": True, "status": "CANCELLED"}

                if self.usage.check_budget() == "exceeded":
                    brake = self._trigger_brake(
                        "budget_limit",
                        f"已达参考预算上限（{self.usage.estimated_cost_cny:.4f} / {self.usage.budget_limit_cny:.2f} 元），已暂停避免继续扣费。",
                        "可在「设置」中上调单任务预算上限后继续。",
                    )
                    return {"ok": False, "status": "PAUSED_BRAKE", "brake": brake}

                req_data = self.req_ledger.load()
                sel_data = self.sel_session.load()
                mode = str(self.state.get("copilot_mode") or "free")
                sys_prompt = build_system_prompt(
                    self.state["stage"],
                    self.name,
                    int(req_data.get("rev", 0)),
                    int(sel_data.get("rev", 0)),
                    copilot_mode=mode,
                    project_dir=self.project_dir,
                    run_dir=self.run_dir,
                    active_board_path=self.state.get("active_board_path"),
                )
                stage_tools = get_tools_for_stage(self.state["stage"], copilot_mode=mode)
                messages = [{"role": "system", "content": sys_prompt}, *self.state["messages"]]

                self.events.publish("thinking_start", {"model": profile["model"], "stage": self.state["stage"]})
                _llm_t0 = time.monotonic()

                def _make_batcher(ev_type: str) -> tuple[Callable[[str], None], Callable[[], int]]:
                    buf: list[str] = []
                    state = {"last_flush": time.monotonic(), "total": 0}

                    def _flush() -> int:
                        if buf:
                            chunk = "".join(buf)
                            buf.clear()
                            state["last_flush"] = time.monotonic()
                            self.events.publish(ev_type, {"delta": chunk})
                        return state["total"]

                    def _push(piece: str) -> None:
                        if not piece:
                            return
                        buf.append(piece)
                        state["total"] += len(piece)
                        buffered_len = sum(len(x) for x in buf)
                        if buffered_len >= 60 or (time.monotonic() - state["last_flush"]) >= 0.30:
                            _flush()

                    return _push, _flush

                _push_content, _flush_content = _make_batcher("assistant_delta")
                _push_think, _flush_think = _make_batcher("thinking_delta")

                resp = chat_completion(
                    profile,
                    api_key=api_key,
                    messages=messages,
                    tools=stage_tools,
                    max_tokens=16384,
                    timeout_s=360.0,
                    stream_callback=_push_content,
                    reasoning_callback=_push_think,
                    transport=self.transport,
                )
                _think_chars = _flush_think()
                _flush_content()
                _llm_ms = int((time.monotonic() - _llm_t0) * 1000)
                if _think_chars > 0 or resp.get("reasoning"):
                    self.events.publish(
                        "thinking_end",
                        {
                            "chars": max(_think_chars, len(str(resp.get("reasoning") or ""))),
                            "duration_ms": _llm_ms,
                            "model": profile["model"],
                        },
                    )
                self.usage.record(
                    model=profile["model"],
                    role=role,
                    usage=resp.get("usage"),
                    pricing_cny_per_1m=profile.get("pricing_cny_per_1m"),
                )
                self.events.publish("usage_update", self.usage.to_dict())

                content = str(resp.get("content") or "")
                tcs = resp.get("tool_calls") or []
                assistant_record: dict[str, Any] = {"role": "assistant", "content": content}
                if tcs:
                    assistant_record["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                            },
                        }
                        for tc in tcs
                    ]
                self.state["messages"].append(assistant_record)
                if content:
                    final_text = content
                    self.events.publish(
                        "assistant_message",
                        {"content": content, "model": profile["model"], "role": role, "stage": self.state["stage"]},
                    )
                self._save_state()

                if not tcs:
                    if not content.strip() and empty_retries < 2:
                        empty_retries += 1
                        self.state["messages"].pop()
                        self.state["messages"].append(
                            {
                                "role": "user",
                                "content": "上一条回复为空（可能因推理或流中断）。请直接调用下一步工具继续完成当前工程任务；若全部阶段均已验证完毕，请用简洁中文汇报实测结果。",
                            }
                        )
                        self._save_state()
                        continue
                    self.state["status"] = "IDLE"
                    self._save_state()
                    return {"ok": True, "status": "IDLE", "content": final_text, "usage": self.usage.to_dict()}
                empty_retries = 0

                paused = False
                for tc in tcs:
                    tool_calls_used += 1
                    if tool_calls_used > self.max_tool_calls_per_turn:
                        brake = self._trigger_brake(
                            "runaway_guard",
                            f"单回合工具调用已达上限（{self.max_tool_calls_per_turn} 次），触发防失控刹车。",
                            "请拆分需求分步推进，或查看工具折叠日志定位反复失败的调用。",
                        )
                        return {"ok": False, "status": "PAUSED_BRAKE", "brake": brake}

                    t0 = time.monotonic()
                    sig_before = self._artifact_signature()
                    self.events.publish(
                        "tool_start",
                        {"call_id": tc["id"], "name": tc["name"], "arguments": tc["arguments"]},
                    )
                    if isinstance(tc.get("arguments"), dict) and "_raw" in tc["arguments"]:
                        tool_res = {
                            "ok": False,
                            "error": (
                                "TOOL_ARGS_JSON_TRUNCATED: tool call arguments exceeded output token limit; "
                                "omit unconnected NC pins (eda_sch_build auto-sets omitted pins to NC) or build core sheets first then eda_sch_patch."
                            ),
                        }
                        should_pause = False
                    else:
                        tool_res, should_pause = self._exec_tool(tc["name"], tc["arguments"])
                    dur_ms = int((time.monotonic() - t0) * 1000)
                    verdict = "PASS" if tool_res.get("ok") else ("UNMEASURED" if tool_res.get("verdict") == "UNMEASURED" else "FAIL")
                    self.events.publish(
                        "tool_end",
                        {
                            "call_id": tc["id"],
                            "name": tc["name"],
                            "duration_ms": dur_ms,
                            "verdict": verdict,
                            "summary": _compact_tool_summary(tool_res),
                            "result": _truncate_payload(tool_res),
                        },
                    )
                    sig_after = self._artifact_signature()
                    if sig_after != sig_before:
                        self.events.publish("artifacts_updated", {"count": len(sig_after)})
                    self._track_tool_board_and_stage(tc["name"], tc["arguments"], tool_res)
                    llm_payload = compact_tool_payload_for_llm(tool_res)
                    self.state["messages"].append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": tc["name"],
                            "content": json.dumps(llm_payload, ensure_ascii=False)[:10000],
                        }
                    )
                    self._save_state()
                    if should_pause:
                        paused = True
                        break
                if paused:
                    return {"ok": True, "status": self.state["status"], "usage": self.usage.to_dict()}
        except Exception as exc:
            err_msg = str(exc)
            self.state["status"] = "ERROR"
            self._save_state()
            self.events.publish("error", {"code": type(exc).__name__, "message": err_msg[:400]})
            return {"ok": False, "code": type(exc).__name__, "message": err_msg[:400]}
        finally:
            self._busy = False
            self._lock.release()


def _compact_tool_summary(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return str(res.get("error") or res.get("reason") or "执行失败")[:140]
    if "status" in res:
        return str(res["status"])
    if "rev" in res:
        return f"已更新 rev={res['rev']}"
    if "count" in res:
        if "resolved_count" in res:
            return f"解析 {res['resolved_count']}/{res['count']} 件（直连={bool(res.get('jlc_bridge_used'))}, {res.get('elapsed_ms', 0)}ms）"
        return f"命中 {res['count']} 条"
    inner = res.get("result")
    if isinstance(inner, dict):
        if "passed" in inner:
            return f"passed={inner['passed']}"
        if "verdict" in inner:
            return f"verdict={inner['verdict']}"
    return "已完成"


def compact_tool_payload_for_llm(res: dict[str, Any], *, max_findings: int = 15) -> dict[str, Any]:
    """Condense verbose audit/findings/pinout payloads into high-signal format for LLM self-repair."""
    if not isinstance(res, dict):
        return _truncate_payload(res)
    inner = res.get("result")
    # Preserve EVERY pin of high-pin-count ICs (105-pin ESP32-P4, 144-pin STM32H7, etc.) in compact form!
    pin_src = inner if (isinstance(inner, dict) and isinstance(inner.get("pins"), list)) else None
    if pin_src is None and isinstance(inner, dict) and isinstance(inner.get("result"), dict) and isinstance(inner["result"].get("pins"), list):
        pin_src = inner["result"]
    if pin_src is not None and pin_src["pins"] and isinstance(pin_src["pins"][0], dict) and "num" in pin_src["pins"][0] and "name" in pin_src["pins"][0]:
        pins_compact: list[str] = []
        for p in pin_src["pins"][:300]:
            side_raw = str(p.get("side") or "").strip().upper()
            side_ch = side_raw[0] if side_raw[:1] in {"L", "R", "T", "B"} else ""
            entry = f"{p.get('num')}:{p.get('name')}" + (f"({side_ch})" if side_ch else "")
            pins_compact.append(entry)
        compact_pins_out: dict[str, Any] = {
            "ok": bool(res.get("ok", True) and pin_src.get("ok", True)),
            "source": pin_src.get("source"),
            "mpn": pin_src.get("mpn"),
            "lcsc": pin_src.get("lcsc"),
            "symbolName": pin_src.get("symbolName"),
            "footprintName": pin_src.get("footprintName"),
            "pin_count": int(pin_src.get("pin_count") or pin_src.get("pinCount") or len(pin_src["pins"])),
            "pins_compact": pins_compact,
            "note": "All pins included; omitted pins default to NC in eda_sch_build.",
        }
        return compact_pins_out
    if isinstance(inner, dict) and any(k in inner for k in ("findings", "errors", "warnings")):
        raw_items: list[Any] = []
        if isinstance(inner.get("findings"), list):
            raw_items.extend(inner["findings"])
        else:
            for sev_key, sev_val in (("errors", "error"), ("warnings", "warning")):
                seq = inner.get(sev_key)
                if isinstance(seq, list):
                    for item in seq:
                        if isinstance(item, dict):
                            raw_items.append({**item, "severity": item.get("severity") or sev_val})
                        else:
                            raw_items.append({"severity": sev_val, "message": str(item)})
        # Prioritize blocking errors first, then warnings
        def _sev_rank(item: Any) -> int:
            if not isinstance(item, dict):
                return 2
            s = str(item.get("severity") or "").lower()
            return 0 if s in {"error", "fail", "critical"} else (1 if s in {"warn", "warning"} else 2)

        ordered = sorted(raw_items, key=_sev_rank)
        top_findings: list[dict[str, Any]] = []
        for item in ordered[:max_findings]:
            if not isinstance(item, dict):
                top_findings.append({"message": str(item)[:240]})
                continue
            compact_item: dict[str, Any] = {}
            for src_k, dst_k in (
                ("code", "code"),
                ("rule", "rule"),
                ("gate", "gate"),
                ("severity", "severity"),
                ("target", "target"),
                ("item", "target"),
                ("ref", "ref"),
                ("x", "x"),
                ("y", "y"),
                ("message", "message"),
                ("msg", "message"),
                ("fix", "fix"),
                ("recommendation", "fix"),
            ):
                if src_k in item and dst_k not in compact_item and item[src_k] is not None:
                    val = item[src_k]
                    compact_item[dst_k] = val[:240] if isinstance(val, str) else val
            top_findings.append(compact_item)

        condensed: dict[str, Any] = {"ok": bool(res.get("ok", True))}
        for key in ("passed", "verdict", "pcb_title"):
            if key in inner:
                condensed[key] = inner[key]
        if isinstance(inner.get("summary"), dict):
            condensed["summary"] = _truncate_payload(inner["summary"], max_str=300)
        condensed["top_findings"] = top_findings
        condensed["omitted_findings_count"] = max(0, len(ordered) - len(top_findings))
        return condensed
    return _truncate_payload(res)


def _truncate_payload(obj: Any, max_str: int = 1200) -> Any:
    if isinstance(obj, str):
        return obj if len(obj) <= max_str else obj[:max_str] + "...[truncated]"
    if isinstance(obj, list):
        items = [_truncate_payload(x, max_str) for x in obj[:40]]
        if len(obj) > 40:
            items.append(f"...(+{len(obj) - 40} items)")
        return items
    if isinstance(obj, dict):
        return {str(k): _truncate_payload(v, max_str) for k, v in list(obj.items())[:50]}
    return obj
