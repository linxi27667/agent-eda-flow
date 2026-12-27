/**
 * Shared protocol constants & author metadata for AgentEDA-Flow Studio v4.0.
 * Zero UI dependencies. Author: Jeason Liu (@linxi27667) · MIT License.
 */

export const STUDIO_ATTRIBUTION = Object.freeze({
  name: "AgentEDA-Flow Studio",
  version: "4.0.0",
  author: "Jeason Liu",
  github: "linxi27667",
  githubHandle: "@linxi27667",
  githubUrl: "https://github.com/linxi27667",
  repoUrl: "https://github.com/linxi27667/agent-eda-flow",
  license: "MIT",
  competitionTag: "#嘉立创EDA AI生态热身赛",
});

export const STAGES = Object.freeze([
  "created",
  "requirements",
  "plan",
  "schematic",
  "pcb",
  "check",
  "export",
]);

export const STAGE_LABELS = Object.freeze({
  created: "建档",
  requirements: "需求账本",
  plan: "选型与计划门",
  schematic: "原理图",
  pcb: "PCB 布局布线",
  check: "DRC 与归因",
  export: "导出交付",
});

export const DEFECT_CATEGORIES = Object.freeze([
  "datasheet",
  "contract",
  "library",
  "wiring",
  "pcb",
  "collision",
  "env",
]);

export const DEFECT_CATEGORY_LABELS = Object.freeze({
  datasheet: "选型/参数越限",
  contract: "模块/接口契约",
  library: "符号/封装/焊盘",
  wiring: "原理图连通/命名",
  pcb: "布局/层叠/电源岛",
  collision: "碰撞/短接/DRC",
  env: "环境/工具缺失",
});

export const PLUGIN_ACTIONS = Object.freeze([
  { id: "highlight_locate", label: "飞检定位" },
  { id: "apply_rules", label: "灌入规则" },
  { id: "fix_microvias", label: "修收费孔" },
  { id: "add_stitch_vias", label: "补缝合地孔" },
  { id: "add_keepout", label: "加禁布区" },
  { id: "fix_silkscreen", label: "扶正丝印" },
  { id: "label_header_pins", label: "排针语义丝印标脚" },
]);

export const PLUGIN_RPC_METHODS = Object.freeze([
  { id: "jlc_search", label: "立创库检索" },
  { id: "jlc_batch_resolve", label: "立创库批量核脚" },
  { id: "canvas_inspect_board", label: "实时查板状态" },
  { id: "canvas_query_signal", label: "画布信号追查" },
  { id: "canvas_highlight_nets", label: "多网分色高亮" },
  { id: "canvas_capture_viewport", label: "视口实时抓图" },
  { id: "canvas_apply_explicit_patch", label: "受控显式补丁" },
]);
