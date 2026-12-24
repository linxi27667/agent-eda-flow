/* AgentEDA-Flow Floating AI Hardware Copilot Controller (v4.0.0)
 * Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
 * Pure offline vanilla JS, zero external CDNs. External LLM requests fire only when configured & sent by user.
 */
(function () {
  "use strict";

  const CATALOG = window.AGENT_EDA_CATALOG || { version: "4.0.0", stackups: [], basicParts: [] };
  const Core = window.AgentEdaCore;
  const EDA = (typeof window !== "undefined" && (window.eda || (window.parent && window.parent.eda))) || null;

  const CFG_KEY = "aef_copilot_cfg_v4";
  const DEFAULT_CFG = {
    mode: "proxy", // "proxy" (AgentEDA Engine) | "direct" (offline surgical only)
    preset: "deepseek",
    baseUrl: "https://api.deepseek.com/v1",
    apiKey: "",
    model: "deepseek-chat",
    studioUrl: "http://127.0.0.1:18432",
    studioToken: "",
    useStudioProfile: true,
    proxyBaseUrl: "",
    proxyApiKey: "",
    proxyModel: "",
  };

  const LOCAL_SYSTEM_PROMPT = [
    "你是 AgentEDA-Flow 离线微修助手（Author: Jeason Liu / @linxi27667）。",
    "当前未连接本机 53 工具 Python 引擎，仅允许执行局域离线检查与安全微修复（DRC/收费孔/倒置丝印/缝合地孔/排针标脚/原理图引脚导出）。",
    "若用户要求新建原理图、完整布局或全板布线，请提示其开启本机 AgentEDA-Flow 引擎配对，严禁瞎猜坐标或调用原生自动布线。",
  ].join("\n");

  const INTENT_PROMPTS = {
    engine_build_demo: "请严格按 agent-eda-flow 6 阶段流程，从零设计并编译一块名为 AgentEDA_Carbon_Demo 的 2 层演示板（Type-C 5V 输入、AMS1117-3.3 稳压、输入 10uF、输出 10uF + 100nF、1k 限流电阻、LED 电源指示灯、4P 排针 +3V3/5V/GND/LED_A）：1) 先查真实立创料号与物理脚序；2) 用 eda_sch_build（preset='carbon-a4'，带黑色虚线模块框）编译原理图并补右侧红字布局建议面板（eda_sch_panel），跑 eda_sch_audit(strict_opc=true, strict_visual=true)；3) 跑 eda_plan_init + eda_pcb_place(auto_plan=true, auto_resize_board=true, corner_radius_mil=118)；4) 跑 eda_pcb_route(engine='builtin', with_fanout_and_pour=true)；5) 跑 eda_ground_stitch + eda_pcb_silk_align；6) 跑 eda_pcb_audit 与 eda_client_verify(run_sch_drc=true, run_pcb_drc=true, rebuild_pours=true) 并汇报实测结果。严禁调用嘉立创原生自动布局或自动布线。",
    engine_pcb_pipeline: "对当前原理图/工程运行确定性 4 层规则 PCB 流水线（eda_plan_init → eda_pcb_place → eda_pcb_route → eda_ground_stitch → eda_pcb_silk_align → eda_pcb_audit）并自动导回 PCB。",
    engine_deep_audit: "导出当前板卡 .epro2 至本机 AgentEDA-Flow 引擎，执行 P1–P15 PCB 工业审计、IPC-2152 电源完整性、原理图 10 门禁、芯片电源图规则与 PinMux 深度体检。",
    engine_reroute: "请对当前已上传的 active_board_path 板卡执行规则驱动重排与重布（禁止重跑 eda_sch_build、禁止调用嘉立创原生自动布线）：先跑 eda_plan_init + eda_pcb_audit 诊断现状，再用 eda_pcb_place(auto_plan=true) + eda_pcb_route(engine='builtin', with_fanout_and_pour=true) + eda_ground_stitch + eda_pcb_silk_align，最后跑 eda_pcb_audit 与 eda_client_verify 汇报结果并输出至 project_dir 内新路径。",
    audit_and_fix: "请对当前 PCB 做完整 DRC 与 DFM/省费体检，检查收费微孔(<0.30mm)、倒置丝印和板框尺寸；如果有安全可修项，直接修复并汇报前后对比。",
    sch_pins: "请扫描当前原理图网表，检查单端悬空网和网名拼写相似错误，并生成 C11 board_pins.h 引脚定义。",
  };

  let engineProjectId = "";
  let engineProjectName = "";
  let engineLastEventId = 0;
  let engineCopilotMode = "free";
  let engineExportable = false;
  let lastImportedBoardInfo = null;
  let proxyActiveModel = "";
  let proxyActiveProfileId = "";

  function el(id) { return document.getElementById(id); }
  function safeGet(o, m, p, fb) { return Core.safeGet(o, m, p, fb); }

  function nowTimeStr() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg) {
    try {
      if (EDA && EDA.sys_ToastMessage && typeof EDA.sys_ToastMessage.showMessage === "function") {
        EDA.sys_ToastMessage.showMessage(msg);
      }
    } catch (_e) {}
  }

  async function copyText(text, okMsg) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        toast(okMsg || "已复制到剪贴板");
        return true;
      }
    } catch (_e) {}
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      toast(okMsg || "已复制到剪贴板");
      return true;
    } catch (_e) {
      toast("复制失败，请手动选中复制");
      return false;
    }
  }

  async function saveTextFile(content, fileName, mimeType) {
    const blob = new Blob([content], { type: mimeType || "text/plain;charset=utf-8" });
    try {
      if (EDA && EDA.sys_FileSystem && typeof EDA.sys_FileSystem.saveFile === "function") {
        await EDA.sys_FileSystem.saveFile(blob, fileName);
        toast("已保存: " + fileName);
        return;
      }
    } catch (_e) {}
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fileName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast("已导出: " + fileName);
  }

  // -------------------------------------------------------------------------
  // Config Storage
  // -------------------------------------------------------------------------
  let copilotCfg = Object.assign({}, DEFAULT_CFG);

  async function loadConfig() {
    let raw = null;
    try {
      if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.getExtensionUserConfig === "function") {
        raw = await Promise.resolve(EDA.sys_Storage.getExtensionUserConfig(CFG_KEY));
      }
    } catch (_e) {}
    if (!raw) {
      try {
        const ls = localStorage.getItem(CFG_KEY);
        if (ls) raw = JSON.parse(ls);
      } catch (_e) {}
    }
    if (raw && typeof raw === "object") {
      copilotCfg = Object.assign({}, DEFAULT_CFG, raw);
    }
    updateModelBadge();
  }

  async function saveConfig(nextCfg) {
    copilotCfg = Object.assign({}, DEFAULT_CFG, nextCfg);
    try {
      if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.setExtensionUserConfig === "function") {
        await Promise.resolve(EDA.sys_Storage.setExtensionUserConfig(CFG_KEY, copilotCfg));
      }
    } catch (_e) {}
    try {
      localStorage.setItem(CFG_KEY, JSON.stringify(copilotCfg));
    } catch (_e) {}
    updateModelBadge();
  }

  function isLlmConfigured() {
    if (copilotCfg.mode === "proxy") {
      return Boolean(copilotCfg.studioUrl && copilotCfg.studioToken);
    }
    return Boolean(copilotCfg.baseUrl && copilotCfg.model && copilotCfg.apiKey);
  }

  function formatShortModelLabel(rawModel) {
    const clean = String(rawModel || "").trim().replace(/^[a-z]{2,4}:/i, "");
    if (!clean) return "本机代理";
    const mDsVer = clean.match(/^deepseek[-_]?v(\d+(?:\.\d+)?)/i);
    if (mDsVer) return "DS-V" + mDsVer[1];
    if (/^deepseek[-_]?(chat|reasoner)/i.test(clean)) return "DeepSeek";
    if (/^qwen/i.test(clean)) return clean.replace(/^qwen[-_]?/i, "Qwen ").trim().slice(0, 9);
    return clean.slice(0, 9);
  }

  function isEngineConnected() {
    return copilotCfg.mode === "proxy" && Boolean(copilotCfg.studioUrl && copilotCfg.studioToken);
  }

  function updateModelBadge() {
    const dot = el("modelDot");
    const lbl = el("modelBtnLabel");
    if (!dot || !lbl) return;
    if (copilotCfg.mode === "proxy") {
      const ok = Boolean(copilotCfg.studioUrl && copilotCfg.studioToken);
      dot.classList.toggle("ready", ok);
      if (!ok) {
        lbl.textContent = "配对引擎";
      } else {
        const effModel = String(copilotCfg.proxyModel || proxyActiveModel || "").trim();
        lbl.textContent = formatShortModelLabel(effModel);
      }
      return;
    }
    const ok = isLlmConfigured();
    dot.classList.toggle("ready", ok);
    if (!ok) {
      lbl.textContent = "配置模型";
      return;
    }
    const preset = (Core.LLM_PRESETS || []).find((p) => p.id === copilotCfg.preset);
    const shortName = preset && preset.id !== "custom"
      ? preset.label.split(" ")[0].replace(/阿里云|智谱|Moonshot/g, "").trim() || copilotCfg.model
      : (copilotCfg.model || "直连");
    lbl.textContent = shortName.slice(0, 10);
  }

  // -------------------------------------------------------------------------
  // Header & 3-Tab Navigation (`copilot`, `tools`, `history`)
  // -------------------------------------------------------------------------
  if (el("verPill")) {
    el("verPill").textContent = "AgentEDA v" + String(CATALOG.version || "4.0").split(".").slice(0, 2).join(".") + " · 53 工具真引擎客户端";
  }
  if (el("impCardSub")) {
    el("impCardSub").textContent = (CATALOG.stackupCount || (CATALOG.stackups || []).length) + " 套嘉立创真实叠层单源同步";
  }

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const panels = Array.from(document.querySelectorAll(".panel"));

  function switchTab(tabId) {
    const target = (tabId === "tools" || tabId === "history") ? tabId : "copilot";
    tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === target));
    panels.forEach((p) => p.classList.toggle("active", p.id === "panel-" + target));
    if (target === "history") renderHistoryPanel();
  }

  tabBtns.forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  const urlTab = new URLSearchParams(window.location.search).get("tab");
  if (urlTab === "tools" || urlTab === "history" || urlTab === "copilot") {
    switchTab(urlTab);
  } else if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.getExtensionUserConfig === "function") {
    Promise.resolve(EDA.sys_Storage.getExtensionUserConfig("aef_initial_tab"))
      .then((saved) => {
        if (saved === "tools" || saved === "history" || saved === "copilot") switchTab(saved);
      })
      .catch(() => undefined);
  }

  // -------------------------------------------------------------------------
  // HTTP Helper & LLM Transport
  // -------------------------------------------------------------------------
  async function httpJsonRequest(url, method, bodyObj, headers) {
    const hdrs = Object.assign({ "Content-Type": "application/json" }, headers || {});
    const bodyStr = bodyObj != null ? JSON.stringify(bodyObj) : undefined;
    if (EDA && EDA.sys_ClientUrl && typeof EDA.sys_ClientUrl.request === "function") {
      const resp = await EDA.sys_ClientUrl.request(url, method || "POST", bodyStr, { headers: hdrs });
      const text = await resp.text();
      let json = null;
      try { json = JSON.parse(text); } catch (_e) {}
      return { ok: resp.ok, status: resp.status, text, json };
    }
    const resp = await fetch(url, { method: method || "POST", headers: hdrs, body: bodyStr });
    const text = await resp.text();
    let json = null;
    try { json = JSON.parse(text); } catch (_e) {}
    return { ok: resp.ok, status: resp.status, text, json };
  }

  function formatLlmNetError(err, mode) {
    const msg = String((err && err.message) || err || "未知网络错误");
    if (/外部交互|external/i.test(msg)) {
      return "尚未开启外部交互权限。请打开「高级 → 扩展管理 → 已安装 → AgentEDA-Flow → 配置」，勾选「允许外部交互」后重试。";
    }
    if (mode === "direct" && /failed to fetch|cors|network|typeerror/i.test(msg)) {
      return "直连请求被浏览器跨域 (CORS) 或网络拦截。可点击「切到本机代理」，通过本机 Studio 转发（通吃华龙/中转站/Ollama）。";
    }
    return "请求失败: " + msg.slice(0, 260);
  }

  async function callCopilotLlm(messages, tools) {
    if (copilotCfg.mode === "proxy") {
      const chk = Core.validateLoopbackStudioUrl(copilotCfg.studioUrl);
      if (!chk.ok) throw new Error(chk.error);
      const token = String(copilotCfg.studioToken || "").trim();
      if (!token) throw new Error("请先填写本机 Studio 配对令牌 (X-AEF-Token)。");
      const reqBody = {
        use_studio_profile: Boolean(copilotCfg.useStudioProfile),
        messages,
        tools,
        temperature: 0.2,
      };
      if (!copilotCfg.useStudioProfile) {
        if (copilotCfg.proxyBaseUrl) reqBody.base_url = copilotCfg.proxyBaseUrl.trim();
        if (copilotCfg.proxyApiKey) reqBody.api_key = copilotCfg.proxyApiKey.trim();
        if (copilotCfg.proxyModel) reqBody.model = copilotCfg.proxyModel.trim();
      } else if (copilotCfg.proxyModel) {
        reqBody.model = copilotCfg.proxyModel.trim();
      }
      const res = await httpJsonRequest(
        chk.url + "/api/plugin/llm_proxy",
        "POST",
        reqBody,
        { "X-AEF-Token": token }
      );
      if (!res.ok) {
        const errTxt = (res.json && (res.json.error || res.json.message)) || res.text || ("HTTP " + res.status);
        throw new Error("本机代理错误 (" + res.status + "): " + String(errTxt).slice(0, 220));
      }
      if (!res.json || res.json.ok !== true) {
        throw new Error((res.json && res.json.error) || "上游模型返回异常");
      }
      return res.json.response;
    }

    const ep = Core.buildLlmEndpointUrl(copilotCfg.baseUrl);
    if (!ep.ok) throw new Error(ep.reason);
    const key = String(copilotCfg.apiKey || "").trim();
    if (!key) throw new Error("请先填写 API Key。");
    const model = String(copilotCfg.model || "").trim();
    if (!model) throw new Error("请先填写模型名 (Model)。");

    const payload = { model, messages, temperature: 0.2 };
    if (Array.isArray(tools) && tools.length) {
      payload.tools = tools;
      payload.tool_choice = "auto";
    }
    const res = await httpJsonRequest(ep.url, "POST", payload, {
      Authorization: "Bearer " + key,
    });
    if (!res.ok) {
      const errTxt = (res.json && res.json.error && res.json.error.message) || res.text || ("HTTP " + res.status);
      throw new Error("模型接口报错 (" + res.status + "): " + String(errTxt).slice(0, 240));
    }
    if (!res.json) throw new Error("模型返回非 JSON 内容");
    return res.json;
  }

  // -------------------------------------------------------------------------
  // Strict Active Document Detection (NO fake scores on empty Start Page!)
  // -------------------------------------------------------------------------
  let lastDocState = { hasHost: Boolean(EDA), kind: "none", docName: "", compCount: 0, ratCount: 0 };

  async function getCurrentDocInfo() {
    if (!EDA) return null;
    try {
      if (EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.getCurrentDocumentInfo === "function") {
        return await EDA.dmt_SelectControl.getCurrentDocumentInfo();
      }
    } catch (_e) {}
    return null;
  }

  async function detectActiveDocState() {
    if (!EDA) {
      lastDocState = { hasHost: false, kind: "none", docName: "离线预览", compCount: 0, ratCount: 0, hasGeometry: false };
      return lastDocState;
    }
    const info = await getCurrentDocInfo();
    const rawDocType = info && info.documentType !== undefined ? info.documentType : (info && info.type);
    const docTypeNum = (rawDocType !== undefined && rawDocType !== null && rawDocType !== "") ? Number(rawDocType) : NaN;
    const rawTypeStr = String(rawDocType || "").toUpperCase();

    // EasyEDA Pro V4.1.128 EDMT_EditorDocumentType: HOME=-1, BLANK=0, SCHEMATIC_PAGE=1, PCB=3, PROJECT=5
    let kind = "none";
    if (!Number.isNaN(docTypeNum)) {
      if (docTypeNum === 3) kind = "pcb";
      else if (docTypeNum === 1) kind = "sch";
      else kind = "none";
    } else if (rawTypeStr.includes("PCB")) {
      kind = "pcb";
    } else if (rawTypeStr.includes("SCH")) {
      kind = "sch";
    }

    let docName = String((info && (info.name || info.title)) || "").trim();
    let compCount = 0;
    let pcbLines = 0;
    let ratCount = 0;

    if (kind === "pcb") {
      try {
        if (!docName && EDA.dmt_Pcb && typeof EDA.dmt_Pcb.getCurrentPcbInfo === "function") {
          const pi = await Promise.resolve(EDA.dmt_Pcb.getCurrentPcbInfo()).catch(() => null);
          if (pi && pi.name) docName = String(pi.name);
        }
      } catch (_e) {}
      if (!docName) docName = "PCB1";
      try {
        if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
          const cs = await EDA.pcb_PrimitiveComponent.getAll();
          if (Array.isArray(cs)) compCount = cs.length;
        }
      } catch (_e) {}
      try {
        if (EDA.pcb_PrimitivePolyline && typeof EDA.pcb_PrimitivePolyline.getAll === "function") {
          const pls = await EDA.pcb_PrimitivePolyline.getAll(undefined, 11);
          if (Array.isArray(pls)) pcbLines = pls.length;
        }
      } catch (_e) {}
      try {
        if (EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
          const rl = await EDA.pcb_Document.getRatlines({ pageSize: 1 });
          ratCount = Number(rl && rl.total) || (rl && Array.isArray(rl.data) ? rl.data.length : 0);
        }
      } catch (_e) {}
    } else if (kind === "sch") {
      try {
        if (!docName && EDA.dmt_Schematic && typeof EDA.dmt_Schematic.getCurrentSchematicPageInfo === "function") {
          const si = await Promise.resolve(EDA.dmt_Schematic.getCurrentSchematicPageInfo()).catch(() => null);
          if (si && si.name) docName = String(si.name);
        }
      } catch (_e) {}
      if (!docName) docName = "P1";
      try {
        if (EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.getAll === "function") {
          const sc = await EDA.sch_PrimitiveComponent.getAll();
          if (Array.isArray(sc)) compCount = sc.length;
        }
      } catch (_e) {}
    }

    lastDocState = {
      hasHost: true,
      kind,
      docName: kind === "none" ? "" : docName,
      compCount,
      ratCount,
      hasGeometry: compCount > 0 || pcbLines > 0,
    };
    return lastDocState;
  }

  async function refreshBoardCtxBar() {
    const dot = el("boardDocDot");
    const titleEl = el("boardDocTitle");
    const metaEl = el("boardDocMeta");
    const st = await detectActiveDocState();
    if (!dot || !titleEl || !metaEl) return st;

    dot.className = "tele-dot " + (st.kind === "pcb" ? "pcb" : (st.kind === "sch" ? "sch" : "none"));
    if (!st.hasHost) {
      titleEl.textContent = "离线预览模式";
      metaEl.textContent = "请在嘉立创 EDA 专业版内打开插件";
    } else if (st.kind === "pcb") {
      titleEl.textContent = "PCB · " + st.docName;
      metaEl.textContent = st.compCount + " 器件 · " + st.ratCount + " 条未布飞线";
    } else if (st.kind === "sch") {
      titleEl.textContent = "原理图 · " + st.docName;
      metaEl.textContent = st.compCount + " 器件";
    } else {
      titleEl.textContent = "未打开电路文档";
      metaEl.textContent = "请先在嘉立创打开任意工程的 PCB 或原理图";
    }
    updateRollbackButtons();
    return st;
  }

  el("btnRefreshCtx").addEventListener("click", async () => {
    await refreshBoardCtxBar();
    toast("已刷新当前画布状态");
  });

  // -------------------------------------------------------------------------
  // Complete Checkpoint Rollback & Native Undo Engine
  // -------------------------------------------------------------------------
  const undoStack = [];
  let cpSeq = 1;

  function createUndoEntry(label) {
    return {
      id: cpSeq++,
      timeStr: nowTimeStr(),
      label: label || "画布修改",
      groupId: null,
      usesNativeUndo: false,
      compMoves: [],
      viaEdits: [],
      silkEdits: [],
      createdLineIds: [],
      createdViaIds: [],
      createdRegionIds: [],
      createdStringIds: [],
      createdSchCompIds: [],
      createdSchWireIds: [],
      createdPolylineIds: [],
      createdPourIds: [],
      modifiedRefs: [],
      describe() {
        const parts = [];
        if (this.createdSchCompIds.length) parts.push("放置原理图器件 " + this.createdSchCompIds.length + " 件");
        if (this.createdSchWireIds.length) parts.push("原理图连线 " + this.createdSchWireIds.length + " 段");
        if (this.createdPolylineIds.length) parts.push("板框/折线 " + this.createdPolylineIds.length + " 条");
        if (this.createdPourIds.length) parts.push("覆铜区 " + this.createdPourIds.length + " 个");
        if (this.compMoves.length) parts.push("移动 " + this.compMoves.length + " 件");
        if (this.createdLineIds.length) parts.push("画线 " + this.createdLineIds.length + " 段");
        if (this.createdViaIds.length) parts.push("新增过孔 " + this.createdViaIds.length + " 个");
        if (this.viaEdits.length) parts.push("调整微孔 " + this.viaEdits.length + " 个");
        if (this.silkEdits.length) parts.push("扶正丝印 " + this.silkEdits.length + " 处");
        if (this.createdRegionIds.length) parts.push("禁铺区 " + this.createdRegionIds.length + " 个");
        if (this.createdStringIds.length) parts.push("标脚丝印 " + this.createdStringIds.length + " 个");
        if (this.usesNativeUndo) parts.push("原生引擎动作");
        const refs = Array.from(new Set(this.modifiedRefs)).slice(0, 6);
        if (refs.length) parts.push("涉及 " + refs.join(", "));
        return parts.join(" · ") || "画布快照";
      },
      hasChanges() {
        return Boolean(
          this.usesNativeUndo ||
          this.compMoves.length ||
          this.viaEdits.length ||
          this.silkEdits.length ||
          this.createdLineIds.length ||
          this.createdViaIds.length ||
          this.createdRegionIds.length ||
          this.createdStringIds.length ||
          this.createdSchCompIds.length ||
          this.createdSchWireIds.length ||
          this.createdPolylineIds.length ||
          this.createdPourIds.length
        );
      },
    };
  }

  function updateRollbackButtons() {
    const cnt = undoStack.length;
    const badge = el("historyTabCount");
    if (badge) {
      badge.textContent = String(cnt);
      badge.classList.toggle("has-items", cnt > 0);
    }
    const canNative = Boolean(EDA && lastDocState.kind === "pcb" && EDA.pcb_Document && typeof EDA.pcb_Document.undoLastCommandGroup === "function");
    const topUndo = el("btnUndoLast");
    const topTxt = el("undoBtnText");
    if (topUndo && topTxt) {
      topUndo.disabled = cnt === 0 && !canNative;
      topTxt.textContent = cnt > 0 ? ("撤回上步 (" + cnt + ")") : "撤回上步";
    }
    if (el("btnHistUndoLast")) el("btnHistUndoLast").disabled = cnt === 0;
    if (el("btnHistRevertAll")) el("btnHistRevertAll").disabled = cnt === 0;
    if (el("btnHistNativeUndo")) el("btnHistNativeUndo").disabled = !canNative;
  }

  async function beginTxn(label) {
    const entry = createUndoEntry(label);
    try {
      if (EDA && EDA.pcb_Document && typeof EDA.pcb_Document.beginCommandGroup === "function") {
        const res = await EDA.pcb_Document.beginCommandGroup("AgentEDA: " + label);
        if (res && res.groupId) entry.groupId = res.groupId;
      }
    } catch (_e) {}
    return entry;
  }

  async function commitTxn(entry) {
    if (entry && entry.groupId && EDA && EDA.pcb_Document && typeof EDA.pcb_Document.commitCommandGroup === "function") {
      try { await EDA.pcb_Document.commitCommandGroup(entry.groupId); } catch (_e) {}
    }
    if (entry && entry.hasChanges()) {
      undoStack.push(entry);
      if (undoStack.length > 30) undoStack.shift();
      renderHistoryPanel();
    }
    updateRollbackButtons();
  }

  async function revertUndoEntry(entry) {
    if (!entry || !EDA) return { ok: false, message: "无可撤回记录或未接入画布" };
    let restored = 0;
    try {
      if (entry.createdLineIds.length && EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.delete === "function") {
        await EDA.pcb_PrimitiveLine.delete(entry.createdLineIds);
        restored += entry.createdLineIds.length;
      }
      if (entry.createdViaIds.length && EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.delete === "function") {
        await EDA.pcb_PrimitiveVia.delete(entry.createdViaIds);
        restored += entry.createdViaIds.length;
      }
      if (entry.createdRegionIds.length && EDA.pcb_PrimitiveRegion && typeof EDA.pcb_PrimitiveRegion.delete === "function") {
        await EDA.pcb_PrimitiveRegion.delete(entry.createdRegionIds);
        restored += entry.createdRegionIds.length;
      }
      if (entry.createdStringIds.length && EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.delete === "function") {
        await EDA.pcb_PrimitiveString.delete(entry.createdStringIds);
        restored += entry.createdStringIds.length;
      }
      if (entry.createdPourIds.length && EDA.pcb_PrimitivePour && typeof EDA.pcb_PrimitivePour.delete === "function") {
        await EDA.pcb_PrimitivePour.delete(entry.createdPourIds);
        restored += entry.createdPourIds.length;
        try { if (typeof EDA.pcb_PrimitivePour.rebuildAllCopperRegions === "function") await EDA.pcb_PrimitivePour.rebuildAllCopperRegions(); } catch (_e) {}
      }
      if (entry.createdPolylineIds.length && EDA.pcb_PrimitivePolyline && typeof EDA.pcb_PrimitivePolyline.delete === "function") {
        await EDA.pcb_PrimitivePolyline.delete(entry.createdPolylineIds);
        restored += entry.createdPolylineIds.length;
      }
      if (entry.createdSchWireIds.length && EDA.sch_PrimitiveWire && typeof EDA.sch_PrimitiveWire.delete === "function") {
        await EDA.sch_PrimitiveWire.delete(entry.createdSchWireIds);
        restored += entry.createdSchWireIds.length;
      }
      if (entry.createdSchCompIds.length && EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.delete === "function") {
        await EDA.sch_PrimitiveComponent.delete(entry.createdSchCompIds);
        restored += entry.createdSchCompIds.length;
      }
      if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.modify === "function") {
        for (const m of entry.compMoves) {
          await EDA.pcb_PrimitiveComponent.modify(m.pid, {
            x: m.x, y: m.y, rotation: m.rotation, layer: m.layer,
          });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.modify === "function") {
        for (const v of entry.viaEdits) {
          await EDA.pcb_PrimitiveVia.modify(v.pid, { holeDiameter: v.holeDiameter, diameter: v.diameter });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.modify === "function") {
        for (const s of entry.silkEdits) {
          await EDA.pcb_PrimitiveString.modify(s.pid, { x: s.x, y: s.y, rotation: s.rotation, mirror: s.mirror });
          restored += 1;
        }
      }
      if (entry.usesNativeUndo && EDA.pcb_Document && typeof EDA.pcb_Document.undoLastCommandGroup === "function") {
        await EDA.pcb_Document.undoLastCommandGroup();
        restored += 1;
      }
      const idx = undoStack.indexOf(entry);
      if (idx >= 0) undoStack.splice(idx, 1);
      renderHistoryPanel();
      await refreshBoardCtxBar();
      return { ok: true, restored };
    } catch (err) {
      return { ok: false, message: (err && err.message) || String(err) };
    }
  }

  async function revertToBeforeIndex(targetIdx) {
    let totalRestored = 0;
    let steps = 0;
    while (undoStack.length > targetIdx) {
      const top = undoStack[undoStack.length - 1];
      const r = await revertUndoEntry(top);
      if (!r.ok) return { ok: false, message: r.message };
      totalRestored += r.restored;
      steps += 1;
    }
    return { ok: true, steps, restored: totalRestored };
  }

  async function triggerNativeUndo() {
    if (!EDA || !EDA.pcb_Document || typeof EDA.pcb_Document.undoLastCommandGroup !== "function") {
      return { ok: false, message: "当前未打开 PCB 或不支持原生撤回" };
    }
    try {
      const ok = await EDA.pcb_Document.undoLastCommandGroup();
      await refreshBoardCtxBar();
      return { ok: ok !== false, message: ok !== false ? "已执行嘉立创原生撤回 (Ctrl+Z)" : "当前没有可撤回的原生操作" };
    } catch (err) {
      return { ok: false, message: "原生撤回失败: " + ((err && err.message) || String(err)) };
    }
  }

  function renderHistoryPanel() {
    updateRollbackButtons();
    const list = el("historyList");
    if (!list) return;
    if (!undoStack.length) {
      list.innerHTML =
        '<div class="history-empty">' +
        '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<circle cx="12" cy="12" r="9"></circle><polyline points="12 7 12 12 15 15"></polyline></svg>' +
        "<div>暂无画布修改记录</div>" +
        '<div style="font-size:11px;color:var(--aef-ink-4);">当你执行布局、去耦贴脚、扇出、布线或工艺修复后，每一步都会自动出现在这里支持回退。</div>' +
        "</div>";
      return;
    }
    list.innerHTML = undoStack.slice().reverse().map((cp, revIdx) => {
      const realIdx = undoStack.length - 1 - revIdx;
      return (
        '<div class="checkpoint-card">' +
        '<span class="cp-badge num">#' + cp.id + "</span>" +
        '<div class="cp-main">' +
        '<div class="cp-title">' + esc(cp.label) + "</div>" +
        '<div class="cp-meta">' + esc(cp.describe()) + "</div>" +
        '<div class="cp-time">' + esc(cp.timeStr) + "</div>" +
        "</div>" +
        '<button class="mini-btn" type="button" data-revert-idx="' + realIdx + '">回退到此步前</button>' +
        "</div>"
      );
    }).join("");
    list.querySelectorAll("[data-revert-idx]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.revertIdx);
        const r = await revertToBeforeIndex(idx);
        const box = el("historyNotice");
        box.classList.remove("hidden");
        box.className = "notice " + (r.ok ? "ok" : "err");
        box.textContent = r.ok ? ("已回退 " + r.steps + " 步操作，共还原 " + r.restored + " 项画布改动。") : ("回退失败：" + r.message);
        toast(r.ok ? ("已回退 " + r.steps + " 步") : r.message);
      });
    });
  }

  el("btnUndoLast").addEventListener("click", async () => {
    if (undoStack.length > 0) {
      const entry = undoStack[undoStack.length - 1];
      const r = await revertUndoEntry(entry);
      toast(r.ok ? ("已撤回「" + entry.label + "」，还原 " + r.restored + " 项") : ("撤回失败: " + r.message));
      return;
    }
    const nr = await triggerNativeUndo();
    toast(nr.message);
  });

  el("btnHistUndoLast").addEventListener("click", async () => {
    if (!undoStack.length) return;
    const entry = undoStack[undoStack.length - 1];
    const r = await revertUndoEntry(entry);
    const box = el("historyNotice");
    box.classList.remove("hidden");
    box.className = "notice " + (r.ok ? "ok" : "err");
    box.textContent = r.ok ? ("已撤回「" + entry.label + "」，还原 " + r.restored + " 项。") : ("撤回失败：" + r.message);
  });

  el("btnHistRevertAll").addEventListener("click", async () => {
    if (!undoStack.length) return;
    const r = await revertToBeforeIndex(0);
    const box = el("historyNotice");
    box.classList.remove("hidden");
    box.className = "notice " + (r.ok ? "ok" : "err");
    box.textContent = r.ok ? ("已全部恢复初始状态（回退 " + r.steps + " 步，还原 " + r.restored + " 项）。") : ("回退失败：" + r.message);
  });

  el("btnHistNativeUndo").addEventListener("click", async () => {
    const r = await triggerNativeUndo();
    const box = el("historyNotice");
    box.classList.remove("hidden");
    box.className = "notice " + (r.ok ? "ok" : "warn");
    box.textContent = r.message;
  });

  // -------------------------------------------------------------------------
  // Canvas Read & Locate Helpers
  // -------------------------------------------------------------------------
  async function readPcbOutlineAndComps() {
    let polylines = [];
    let comps = [];
    if (!EDA) return { bbox: null, polylines, comps };
    try {
      if (EDA.pcb_PrimitivePolyline && typeof EDA.pcb_PrimitivePolyline.getAll === "function") {
        polylines = (await EDA.pcb_PrimitivePolyline.getAll(undefined, 11)) || [];
        if (!polylines.length) {
          const allPl = (await EDA.pcb_PrimitivePolyline.getAll()) || [];
          polylines = allPl.filter((pl) => Number(safeGet(pl, "getState_Layer", "layer", 0)) === 11);
        }
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
        comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
      }
    } catch (_e) {}
    const fallbackBoxes = comps.map((c) => ({
      x: Number(safeGet(c, "getState_X", "x", NaN)),
      y: Number(safeGet(c, "getState_Y", "y", NaN)),
      r: 80,
    }));
    const bbox = Core.extractOutlineBBox(polylines, fallbackBoxes);
    return { bbox, polylines, comps };
  }

  function serializeComp(c) {
    return {
      pid: String(safeGet(c, "getState_PrimitiveId", "primitiveId", "") || ""),
      designator: String(safeGet(c, "getState_Designator", "designator", "") || "").trim(),
      name: String(safeGet(c, "getState_Name", "name", "") || ""),
      value: String(safeGet(c, "getState_Name", "name", "") || ""),
      footprint: String(safeGet(c, "getState_FootprintName", "footprintName", "") || ""),
      layer: Number(safeGet(c, "getState_Layer", "layer", 1)),
      x: Math.round(Number(safeGet(c, "getState_X", "x", 0)) * 10) / 10,
      y: Math.round(Number(safeGet(c, "getState_Y", "y", 0)) * 10) / 10,
      rotation: Math.round(Core.normAngle360(safeGet(c, "getState_Rotation", "rotation", 0)) * 10) / 10,
      supplierId: String(safeGet(c, "getState_SupplierId", "supplierId", "") || "").toUpperCase(),
    };
  }

  async function readPinsMapForComps(rawComps, limitCount) {
    const out = {};
    if (!EDA || !EDA.pcb_PrimitiveComponent || typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId !== "function") return out;
    const targets = rawComps.slice(0, limitCount || 180);
    for (let i = 0; i < targets.length; i += 20) {
      const chunk = targets.slice(i, i + 20);
      await Promise.all(chunk.map(async (c) => {
        const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
        if (!pid || !des) return;
        try {
          const pins = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
          out[des] = pins.map((p) => ({
            number: String(safeGet(p, "getState_PadNumber", "padNumber", "") || ""),
            net: String(safeGet(p, "getState_Net", "net", "") || ""),
            x: Math.round(Number(safeGet(p, "getState_X", "x", 0)) * 10) / 10,
            y: Math.round(Number(safeGet(p, "getState_Y", "y", 0)) * 10) / 10,
          }));
        } catch (_e) {}
      }));
    }
    return out;
  }

  async function locateDesignatorsOnCanvas(refList) {
    if (!EDA || !refList || !refList.length) {
      toast("未检测到 EasyEDA 画布或无可定位位号");
      return false;
    }
    const targets = new Set(refList.map((r) => String(r).toUpperCase()));
    for (const ctx of [
      { api: EDA.pcb_PrimitiveComponent, sel: EDA.pcb_SelectControl, name: "PCB" },
      { api: EDA.sch_PrimitiveComponent, sel: EDA.sch_SelectControl, name: "SCH" },
    ]) {
      if (!ctx.api || typeof ctx.api.getAll !== "function" || !ctx.sel) continue;
      try {
        const comps = (await ctx.api.getAll()) || [];
        const ids = [];
        const markers = [];
        for (const c of comps) {
          const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
          if (des && targets.has(des)) {
            const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
            if (pid) ids.push(pid);
            const cx = Number(safeGet(c, "getState_X", "x", NaN));
            const cy = Number(safeGet(c, "getState_Y", "y", NaN));
            if (Number.isFinite(cx) && Number.isFinite(cy)) markers.push({ type: "circle", x: cx, y: cy, radius: 60 });
          }
        }
        if (ids.length) {
          if (typeof ctx.sel.clearSelected === "function") await ctx.sel.clearSelected();
          await ctx.sel.doSelectPrimitives(ids);
          if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
            await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
          }
          if (markers.length && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.generateIndicatorMarkers === "function") {
            await Promise.resolve(EDA.dmt_EditorControl.generateIndicatorMarkers(markers, { r: 214, g: 0, b: 0, alpha: 0.9 })).catch(() => undefined);
          }
          toast("已在 " + ctx.name + " 定位: " + refList.slice(0, 6).join(", "));
          return true;
        }
      } catch (_e) {}
    }
    toast("未在当前画布找到: " + refList.join(", "));
    return false;
  }

  // -------------------------------------------------------------------------
  // Guarded PCB Audit, Fixes, Rules & Schematic Helpers
  // -------------------------------------------------------------------------
  let lastAuditState = null;
  let lastPinsHeader = "";

  async function requireActivePcb(allowEmptyComps) {
    const st = await detectActiveDocState();
    if (!st.hasHost) {
      return { ok: false, code: "NO_HOST", error: "当前为离线预览模式，请在嘉立创 EDA 专业版中打开任意工程的 PCB 标签页后再试。" };
    }
    if (st.kind !== "pcb" || (!allowEmptyComps && st.compCount === 0)) {
      return { ok: false, code: "NO_ACTIVE_PCB", error: "当前未打开包含器件的 PCB 文档（可能停留在开始页或原理图页）。请先打开 PCB 标签页，再点击「重试」。" };
    }
    return { ok: true, state: st };
  }

  async function runFullPcbAudit(includeBom) {
    const guard = await requireActivePcb(false);
    if (!guard.ok) return { ok: false, code: guard.code, message: guard.error, error: guard.error };

    const { bbox, comps } = await readPcbOutlineAndComps();
    let drcErrors = [];
    let paidVias = [];
    let totalVias = 0;
    let upsideDownSilks = [];
    let layers = 2;

    try { layers = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 2; } catch (_e) {}
    try {
      if (EDA.pcb_Drc && typeof EDA.pcb_Drc.check === "function") {
        const res = await EDA.pcb_Drc.check(false, false, true);
        if (Array.isArray(res)) drcErrors = res;
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function") {
        const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
        totalVias = vias.length;
        for (const v of vias) {
          const hd = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", 12));
          if (Number.isFinite(hd) && hd > 0 && hd < 11.7) {
            paidVias.push({
              pid: safeGet(v, "getState_PrimitiveId", "primitiveId", ""),
              x: Number(safeGet(v, "getState_X", "x", 0)),
              y: Number(safeGet(v, "getState_Y", "y", 0)),
              holeMil: Math.round(hd * 10) / 10,
              diaMil: Math.round(Number(safeGet(v, "getState_Diameter", "diameter", 20)) * 10) / 10,
            });
          }
        }
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function") {
        const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
        upsideDownSilks = strs
          .filter((s) => {
            const ly = Number(safeGet(s, "getState_Layer", "layer", 0));
            return ly === 3 || ly === 4;
          })
          .map((s) => ({
            pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
            text: String(safeGet(s, "getState_Text", "text", "") || ""),
            x: Number(safeGet(s, "getState_X", "x", 0)),
            y: Number(safeGet(s, "getState_Y", "y", 0)),
            rotation: Number(safeGet(s, "getState_Rotation", "rotation", 0)),
          }))
          .filter((s) => Core.isUpsideDownAngle(s.rotation));
      }
    } catch (_e) {}

    const basicLcscs = new Set((CATALOG.basicParts || []).map((p) => String(p.lcsc || "").toUpperCase()));
    const extKinds = new Set();
    if (includeBom !== false) {
      for (const c of comps) {
        const sid = String(safeGet(c, "getState_SupplierId", "supplierId", "") || "").toUpperCase();
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase();
        if (sid && /^(R|C|D)\d+/.test(des) && !basicLcscs.has(sid)) extKinds.add(sid);
      }
    }

    const wMm = bbox ? Math.round(((bbox.maxX - bbox.minX) * 0.0254) * 10) / 10 : 0;
    const hMm = bbox ? Math.round(((bbox.maxY - bbox.minY) * 0.0254) * 10) / 10 : 0;
    const overFreeSize = wMm > 100.5 || hMm > 100.5;
    const health = Core.computeBoardHealthScore({
      dfmErrors: drcErrors.length,
      paidViaCount: paidVias.length,
      upsideDownSilkCount: upsideDownSilks.length,
      bomSavableKinds: extKinds.size,
      overFreeSize,
    });

    const findings = [];
    for (const e of drcErrors.slice(0, 20)) {
      findings.push({
        sev: "ERROR", dim: "DRC",
        target: String((e && (e.name || e.rule || e.type)) || "DRC"),
        msg: String((e && (e.errorString || e.message || e.detail)) || "设计规则报错").slice(0, 110),
        x: e && Number(e.x), y: e && Number(e.y),
      });
    }
    if (paidVias.length) {
      findings.push({
        sev: "WARN", dim: "成本", target: paidVias.length + " 个收费孔",
        msg: "检测到孔径 < 11.8mil (0.30mm) 微孔，扩至 12/20mil 可省微孔费 ¥50",
        x: paidVias[0].x, y: paidVias[0].y,
      });
    }
    if (upsideDownSilks.length) {
      findings.push({
        sev: "WARN", dim: "丝印", target: upsideDownSilks.length + " 处倒置",
        msg: "丝印旋转角倒置，建议一键扶正",
        x: upsideDownSilks[0].x, y: upsideDownSilks[0].y,
      });
    }
    if (overFreeSize) findings.push({ sev: "WARN", dim: "打样", target: wMm + "×" + hMm + "mm", msg: "板框超出 100×100mm 免费打样范围" });
    if (extKinds.size) findings.push({ sev: "WARN", dim: "BOM", target: extKinds.size + " 种扩展库", msg: "阻容/二极管可考虑换立创基础库，预计可省约 ¥" + (extKinds.size * 20) });

    lastAuditState = {
      docName: guard.state.docName, layers,
      outlineMm: wMm && hMm ? (wMm + "×" + hMm + "mm") : "未知",
      componentCount: comps.length, totalVias, paidVias, upsideDownSilks,
      drcCount: drcErrors.length, extBomKinds: extKinds.size, overFreeSize, health, findings,
    };
    renderToolsAuditUi(lastAuditState);
    return {
      ok: true, doc: guard.state.docName, layers, outline_mm: lastAuditState.outlineMm,
      component_count: comps.length, drc_errors: drcErrors.length, paid_vias: paidVias.length,
      upside_down_silks: upsideDownSilks.length, ext_bom_kinds_savable: extKinds.size,
      health_score: health.score, grade: health.grade, savings_rmb: health.savings.totalRmb,
      findings: findings.slice(0, 12),
    };
  }

  async function applySafeFixActionList(actions, stackupCode, undoEntry) {
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, message: guard.error, error: guard.error };
    const acts = Array.isArray(actions) ? actions : [];
    const results = [];

    for (const act of acts) {
      if (act === "fix_microvias") {
        let fixed = 0;
        if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function" && typeof EDA.pcb_PrimitiveVia.modify === "function") {
          const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
          for (const v of vias) {
            const hd = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", 12));
            const dia = Number(safeGet(v, "getState_Diameter", "diameter", 20));
            const pid = safeGet(v, "getState_PrimitiveId", "primitiveId", "");
            if (pid && Number.isFinite(hd) && hd > 0 && hd < 11.7) {
              await EDA.pcb_PrimitiveVia.modify(pid, { holeDiameter: 12, diameter: Math.max(dia || 0, 20) });
              if (undoEntry) undoEntry.viaEdits.push({ pid, holeDiameter: hd, diameter: dia });
              fixed += 1;
            }
          }
        }
        results.push({ action: act, ok: true, detail: "已放大收费微孔 " + fixed + " 个至 12/20mil" });
      } else if (act === "fix_silkscreen") {
        let fixed = 0;
        if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function" && typeof EDA.pcb_PrimitiveString.modify === "function") {
          const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
          for (const s of strs) {
            const ly = Number(safeGet(s, "getState_Layer", "layer", 0));
            if (ly !== 3 && ly !== 4) continue;
            const rot = Number(safeGet(s, "getState_Rotation", "rotation", 0));
            if (!Core.isUpsideDownAngle(rot)) continue;
            const pid = safeGet(s, "getState_PrimitiveId", "primitiveId", "");
            if (pid) {
              await EDA.pcb_PrimitiveString.modify(pid, { rotation: Core.suggestUprightAngle(rot) });
              if (undoEntry) {
                undoEntry.silkEdits.push({
                  pid, x: Number(safeGet(s, "getState_X", "x", 0)),
                  y: Number(safeGet(s, "getState_Y", "y", 0)),
                  rotation: rot, mirror: Boolean(safeGet(s, "getState_Mirror", "mirror", false)),
                });
              }
              fixed += 1;
            }
          }
        }
        results.push({ action: act, ok: true, detail: "已扶正倒置丝印 " + fixed + " 处" });
      } else if (act === "add_stitch_vias") {
        let created = 0;
        const { bbox } = await readPcbOutlineAndComps();
        if (bbox && EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.create === "function") {
          const existing = (await EDA.pcb_PrimitiveVia.getAll()) || [];
          const exPts = existing.map((v) => ({
            x: Number(safeGet(v, "getState_X", "x", 0)),
            y: Number(safeGet(v, "getState_Y", "y", 0)),
            r: Math.max(12, Number(safeGet(v, "getState_Diameter", "diameter", 20)) * 0.5),
          }));
          const padObs = [];
          try {
            if (EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
              const allPads = (await EDA.pcb_PrimitivePad.getAll()) || [];
              for (const pd of allPads) {
                const px = Number(safeGet(pd, "getState_X", "x", NaN));
                const py = Number(safeGet(pd, "getState_Y", "y", NaN));
                if (!Number.isFinite(px) || !Number.isFinite(py)) continue;
                const pw = Number(safeGet(pd, "getState_PadWidth", "padWidth", 0))
                  || Number(safeGet(pd, "getState_Width", "width", 40));
                const ph = Number(safeGet(pd, "getState_PadHeight", "padHeight", 0))
                  || Number(safeGet(pd, "getState_Height", "height", 40));
                const rot = Core.normAngle360(safeGet(pd, "getState_Rotation", "rotation", 0));
                const swap = Math.abs((rot % 180) - 90) < 15;
                const hw = Math.max(16, (swap ? ph : pw) * 0.5);
                const hh = Math.max(16, (swap ? pw : ph) * 0.5);
                padObs.push({ x: px, y: py, hw, hh, r: Math.hypot(hw, hh) });
              }
            }
          } catch (_e) {}
          const lineObs = [];
          try {
            if (EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
              const allLines = (await EDA.pcb_PrimitiveLine.getAll()) || [];
              for (const ln of allLines.slice(0, 600)) {
                const x1 = Number(safeGet(ln, "getState_StartX", "startX", NaN));
                const y1 = Number(safeGet(ln, "getState_StartY", "startY", NaN));
                const x2 = Number(safeGet(ln, "getState_EndX", "endX", NaN));
                const y2 = Number(safeGet(ln, "getState_EndY", "endY", NaN));
                const lw = Number(safeGet(ln, "getState_LineWidth", "lineWidth", 10));
                if ([x1, y1, x2, y2].every(Number.isFinite)) {
                  lineObs.push({ x1, y1, x2, y2, hw: Math.max(4, lw * 0.5) });
                }
              }
            }
          } catch (_e) {}
          if (!padObs.length && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
            const { comps } = await readPcbOutlineAndComps();
            const pm = await readPinsMapForComps(comps, 120);
            for (const des of Object.keys(pm)) {
              for (const p of pm[des]) {
                padObs.push({ x: p.x, y: p.y, hw: 28, hh: 28, r: 40 });
              }
            }
          }
          const plan = Core.planGndStitchVias(
            bbox, { pads: padObs, vias: exPts, lines: lineObs },
            { pitchMil: 200, edgeInsetMil: 65, viaHoleMil: 12.1, viaDiamMil: 20.5, clearanceMil: 30, maxVias: 80 }
          );
          for (const pt of (plan.vias || [])) {
            try {
              const nv = await EDA.pcb_PrimitiveVia.create("GND", pt.x, pt.y, 12, 20);
              const npid = safeGet(nv, "getState_PrimitiveId", "primitiveId", "");
              if (npid && undoEntry) undoEntry.createdViaIds.push(npid);
              created += 1;
            } catch (_e) {}
          }
        }
        results.push({ action: act, ok: true, detail: "已在板框四周生成避障 GND 缝合地孔 " + created + " 个 (12/20mil)" });
      } else if (act === "add_keepout") {
        let created = 0;
        const { comps } = await readPcbOutlineAndComps();
        if (EDA.pcb_PrimitiveRegion && typeof EDA.pcb_PrimitiveRegion.create === "function" && EDA.pcb_MathPolygon && typeof EDA.pcb_MathPolygon.createPolygon === "function") {
          for (const c of comps) {
            const des = String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase();
            if (!/^(Y|X|L)\d+/.test(des)) continue;
            const cx = Number(safeGet(c, "getState_X", "x", NaN));
            const cy = Number(safeGet(c, "getState_Y", "y", NaN));
            if (!Number.isFinite(cx) || !Number.isFinite(cy)) continue;
            const half = /^L\d+/.test(des) ? 140 : 120;
            try {
              const poly = EDA.pcb_MathPolygon.createPolygon([cx - half, cy - half, "L", cx + half, cy - half, cx + half, cy + half, cx - half, cy + half]);
              const reg = await EDA.pcb_PrimitiveRegion.create(1, poly, [3], "AEF_KP_" + des);
              const rpid = safeGet(reg, "getState_PrimitiveId", "primitiveId", "");
              if (rpid && undoEntry) undoEntry.createdRegionIds.push(rpid);
              created += 1;
            } catch (_e) {}
          }
        }
        results.push({ action: act, ok: true, detail: "已为晶振/电感添加顶层禁铺区 " + created + " 个" });
      } else if (act === "label_header_pins") {
        let created = 0;
        const { comps } = await readPcbOutlineAndComps();
        const hdrs = comps.filter((c) => /^(J|CN|JP|P|TB)\d+/i.test(String(safeGet(c, "getState_Designator", "designator", "") || "")));
        const pinsMap = await readPinsMapForComps(hdrs, 40);
        const existingStrs = (EDA.pcb_PrimitiveString && await EDA.pcb_PrimitiveString.getAll()) || [];
        const plan = Core.planHeaderPinSemanticSilk(
          hdrs.map((c) => { const s = serializeComp(c); return { designator: s.designator, layer: s.layer, pins: pinsMap[s.designator.toUpperCase()] || [] }; }),
          existingStrs.map((s) => ({ layer: Number(safeGet(s, "getState_Layer", "layer", 3)), text: String(safeGet(s, "getState_Text", "text", "") || ""), x: Number(safeGet(s, "getState_X", "x", 0)), y: Number(safeGet(s, "getState_Y", "y", 0)) })),
          { fontSizeMil: 32, lineWidthMil: 5.2, offsetMil: 52, layer: 3 }
        );
        if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.create === "function") {
          for (const lb of plan.labels || []) {
            try {
              const ns = await EDA.pcb_PrimitiveString.create(lb.layer, lb.x, lb.y, lb.text, "default", lb.fontSize, lb.lineWidth, 0, lb.rotation, false, 0, false, false);
              const spid = safeGet(ns, "getState_PrimitiveId", "primitiveId", "");
              if (spid && undoEntry) undoEntry.createdStringIds.push(spid);
              created += 1;
            } catch (_e) {}
          }
        }
        results.push({ action: act, ok: true, detail: "已添加排针语义丝印 " + created + " 个" });
      } else if (act === "inject_impedance_rules") {
        const res = await injectImpedanceRulesForStackup(stackupCode || el("stackupSelect").value);
        results.push({ action: act, ok: res.ok, detail: res.message });
      }
    }
    return { ok: true, results };
  }

  async function injectImpedanceRulesForStackup(stackupCode) {
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, message: guard.error };
    let nets = [];
    try {
      nets = (await (EDA.pcb_Net.getAllNetsName ? EDA.pcb_Net.getAllNetsName() : EDA.pcb_Net.getAllNetName())) || [];
    } catch (err) {
      return { ok: false, message: "读取 PCB 网络失败: " + ((err && err.message) || String(err)) };
    }
    const cls = Core.classifyNetsForRules(nets);
    const existingDiff = new Set();
    const existingCls = new Set();
    const existingEq = new Set();
    try { ((await EDA.pcb_Drc.getAllDifferentialPairs()) || []).forEach((d) => existingDiff.add(String(d.name || d.differentialPairName || "").toUpperCase())); } catch (_e) {}
    try { ((await EDA.pcb_Drc.getAllNetClasses()) || []).forEach((c) => existingCls.add(String(c.name || c.netClassName || "").toUpperCase())); } catch (_e) {}
    try { ((await EDA.pcb_Drc.getAllEqualLengthNetGroups()) || []).forEach((e) => existingEq.add(String(e.name || e.equalLengthNetGroupName || "").toUpperCase())); } catch (_e) {}

    let created = 0;
    let skipped = 0;
    for (const p of (cls.usb90Pairs || []).concat(cls.diff100Pairs || [])) {
      if (existingDiff.has(p.name.toUpperCase())) { skipped += 1; continue; }
      try { if ((await EDA.pcb_Drc.createDifferentialPair(p.name, p.pos, p.neg)) !== false) created += 1; } catch (_e) {}
    }
    if (cls.rf50Nets && cls.rf50Nets.length && !existingCls.has("AEF_RF_50OHM")) {
      try { await EDA.pcb_Drc.createNetClass("AEF_RF_50OHM", cls.rf50Nets, { r: 180, g: 35, b: 24, alpha: 1 }); created += 1; } catch (_e) {}
    }
    if (cls.powerNets && cls.powerNets.length && !existingCls.has("AEF_POWER_RAILS")) {
      try { await EDA.pcb_Drc.createNetClass("AEF_POWER_RAILS", cls.powerNets, { r: 154, g: 91, b: 19, alpha: 1 }); created += 1; } catch (_e) {}
    }
    for (const grp of (cls.eqGroups || [])) {
      if (existingEq.has(grp.name.toUpperCase())) { skipped += 1; continue; }
      try { await EDA.pcb_Drc.createEqualLengthNetGroup(grp.name, grp.nets, { r: 14, g: 107, b: 71, alpha: 1 }); created += 1; } catch (_e) {}
    }
    return { ok: true, created, skipped, stackup: stackupCode, message: "已扫描 " + cls.totalNets + " 个网络，新建 " + created + " 项规则，跳过已存在 " + skipped + " 项。" };
  }

  async function scanSchematicAndBuildPins(exportHeader) {
    const st = await detectActiveDocState();
    if (!st.hasHost) return { ok: false, code: "NO_HOST", message: "当前为离线预览模式，请在嘉立创 EDA 专业版原理图中执行扫描。" };
    if (st.kind !== "sch") {
      return { ok: false, code: "NO_ACTIVE_SCH", message: "当前未打开原理图文档。请先切换到原理图标签页，再点击「重试」。" };
    }
    try {
      const rawNet = await EDA.sch_Netlist.getNetlist();
      const parsed = Core.parseEasyEdaNetlistJson(rawNet);
      if (!parsed || !parsed.length) {
        return { ok: false, code: "EMPTY_NETLIST", message: "当前原理图网表为空，请确认页面中包含已放置的器件。" };
      }
      const analysis = Core.analyzeSchematicData(parsed);
      let primaryMcu = null;
      for (const comp of parsed) {
        if (!/^U\d+$/i.test(String(comp.designator || ""))) continue;
        if (!primaryMcu || (comp.pins || []).length > (primaryMcu.pins || []).length) primaryMcu = comp;
      }
      const pins = (exportHeader !== false && primaryMcu)
        ? Core.generateBoardPinsArtifacts(primaryMcu.designator, primaryMcu.name || primaryMcu.value || "MCU", primaryMcu.pins || [])
        : null;
      if (pins && pins.headerCode) {
        lastPinsHeader = pins.headerCode;
        el("pinsPreview").textContent = pins.headerCode.slice(0, 2000);
        el("pinsPreview").classList.remove("hidden");
        el("btnCopyPins").disabled = false;
        el("btnExportPins").disabled = false;
      }
      return {
        ok: true,
        single_pin_nets: (analysis.singlePinNets || []).slice(0, 12).map((x) => typeof x === "string" ? x : (x.net || String(x))),
        typo_warnings: (analysis.suspectedTypos || []).slice(0, 12),
        pin_macro_count: pins ? (pins.signalCount || 0) : 0,
        mcu: primaryMcu ? primaryMcu.designator : null,
      };
    } catch (err) {
      return { ok: false, message: "扫描原理图失败: " + ((err && err.message) || String(err)) };
    }
  }

  // -------------------------------------------------------------------------
  // Bidirectional .epro2 Bridge & Engine Client (ZERO Native Autoroute / Blind Draw!)
  // -------------------------------------------------------------------------
  let stopRequested = false;

  const STAGE_LABEL_MAP = {
    created: "建档",
    requirements: "需求",
    plan: "方案",
    schematic: "原理图",
    pcb: "PCB",
    check: "体检",
    export: "导出",
  };

  function updateEngineStageUi(stage, label) {
    const pill = el("engineStagePill");
    if (!pill) return;
    const txt = label || STAGE_LABEL_MAP[stage] || stage || "需求";
    pill.textContent = "阶段：" + txt;
  }

  function syncEngineModeUi(mode) {
    engineCopilotMode = mode === "strict" ? "strict" : "free";
    document.querySelectorAll("[data-engine-mode]").forEach((b) => {
      b.classList.toggle("active", b.dataset.engineMode === engineCopilotMode);
    });
  }

  function bytesToBase64Chunked(bytes) {
    let bin = "";
    const CH = 0x8000;
    for (let i = 0; i < bytes.length; i += CH) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CH));
    }
    return btoa(bin);
  }

  function base64ToBytes(b64) {
    const rawStr = atob(b64);
    const bytes = new Uint8Array(rawStr.length);
    for (let i = 0; i < rawStr.length; i += 1) bytes[i] = rawStr.charCodeAt(i);
    return bytes;
  }

  function engineStudioUrlCheck() {
    const chk = Core.validateLoopbackStudioUrl(copilotCfg.studioUrl);
    if (!chk.ok) throw new Error(chk.error || "Studio 地址无效");
    const token = String(copilotCfg.studioToken || "").trim();
    if (!token) throw new Error("请先填写本机 Studio 配对令牌 (X-AEF-Token)。");
    return { baseUrl: chk.url, token };
  }

  async function engineRequest(path, method, bodyObj) {
    const { baseUrl, token } = engineStudioUrlCheck();
    const res = await httpJsonRequest(baseUrl + path, method || "POST", bodyObj, { "X-AEF-Token": token });
    if (!res.ok) {
      const errTxt = (res.json && (res.json.error || res.json.message)) || res.text || ("HTTP " + res.status);
      throw new Error("引擎接口错误 (" + res.status + "): " + String(errTxt).slice(0, 240));
    }
    return res.json || {};
  }

  async function exportActiveProjectToBase64(friendlyName) {
    if (!EDA || !EDA.sys_FileManager || typeof EDA.sys_FileManager.getProjectFile !== "function") {
      return { ok: false, error: "当前 EasyEDA 环境不支持 sys_FileManager.getProjectFile" };
    }
    try {
      let baseName = String(friendlyName || "").trim();
      if (!baseName && EDA.dmt_Project && typeof EDA.dmt_Project.getCurrentProjectInfo === "function") {
        const info = await Promise.resolve(EDA.dmt_Project.getCurrentProjectInfo()).catch(() => null);
        baseName = String((info && (info.friendlyName || info.name)) || "").trim();
      }
      if (!baseName) baseName = "EasyEDA_Board";
      let file = await EDA.sys_FileManager.getProjectFile(baseName, undefined, "epro2");
      if (!file || !file.size) {
        await new Promise((r) => setTimeout(r, 800));
        file = await EDA.sys_FileManager.getProjectFile(baseName, undefined, "epro2");
      }
      if (!file || !file.size) return { ok: false, error: "getProjectFile 返回空 .epro2 文件" };
      const bytes = new Uint8Array(await file.arrayBuffer());
      return {
        ok: true,
        name: file.name || (baseName + ".epro2"),
        friendlyName: baseName,
        size: file.size,
        base64: bytesToBase64Chunked(bytes),
      };
    } catch (err) {
      return { ok: false, error: "导出 .epro2 失败: " + ((err && err.message) || String(err)) };
    }
  }

  async function uploadActiveBoardToEngine(targetPid) {
    const st = await detectActiveDocState();
    if (st.kind === "none") return { ok: false, error: "当前未打开工程文档（停留在开始页）。" };
    const exp = await exportActiveProjectToBase64(st.docName || "EasyEDA_Board");
    if (!exp.ok) return exp;
    const up = await engineRequest("/api/plugin/epro2/upload", "POST", {
      project_id: targetPid || engineProjectId || undefined,
      name: exp.friendlyName,
      filename: exp.name,
      base64: exp.base64,
      canvas_snapshot: Core.buildStudioCanvasSnapshot({
        doc: st.docName,
        componentCount: st.compCount,
      }),
    });
    if (up && up.ok) {
      engineProjectId = up.project_id || engineProjectId;
      engineProjectName = up.project_name || engineProjectName;
      engineExportable = true;
    }
    return up;
  }

  async function findOrCreatePersonalFolder(teamHint, folderHint) {
    if (!EDA || !EDA.dmt_Workspace || typeof EDA.dmt_Workspace.getWorkspaceTree !== "function") {
      return { teamUuid: "", folderUuid: undefined };
    }
    const wantedTeam = String(teamHint || "Personal").trim().toLowerCase();
    const wantedFolder = String(folderHint || "Agent测试").trim().toLowerCase();
    let tree = await Promise.resolve(EDA.dmt_Workspace.getWorkspaceTree()).catch(() => null);
    let teams = (tree && tree.teams) || [];
    let team = teams.find((t) => String(t.name || "").trim().toLowerCase() === wantedTeam || String(t.uuid || "").toLowerCase() === wantedTeam) || teams[0] || null;
    if (!team) return { teamUuid: "", folderUuid: undefined };
    const findFolder = (nodes) => {
      for (const f of (nodes || [])) {
        if (String(f.name || "").trim().toLowerCase() === wantedFolder) return f;
        const sub = findFolder(f.childrenFolders || []);
        if (sub) return sub;
      }
      return null;
    };
    let folder = findFolder(team.folders || []);
    if (!folder && folderHint && EDA.dmt_Folder && typeof EDA.dmt_Folder.createFolder === "function") {
      try {
        await EDA.dmt_Folder.createFolder(folderHint, team.uuid);
        await new Promise((r) => setTimeout(r, 900));
        tree = await Promise.resolve(EDA.dmt_Workspace.getWorkspaceTree()).catch(() => null);
        teams = (tree && tree.teams) || [];
        team = teams.find((t) => String(t.uuid || "").toLowerCase() === String(team.uuid).toLowerCase()) || team;
        folder = findFolder(team.folders || []);
      } catch (_e) {}
    }
    return { teamUuid: team.uuid || "", folderUuid: folder ? folder.uuid : undefined };
  }

  async function openProjectDoc(projectUuid, docKind) {
    if (!EDA || !EDA.dmt_EditorControl) return { ok: false, error: "不支持文档切换接口" };
    if (projectUuid && EDA.dmt_Project && typeof EDA.dmt_Project.openProject === "function") {
      try {
        const cur = await Promise.resolve(EDA.dmt_Project.getCurrentProjectInfo()).catch(() => null);
        if (!cur || cur.uuid !== projectUuid) {
          await EDA.dmt_Project.openProject(projectUuid);
          if (typeof EDA.dmt_Project.waitForReady === "function") {
            await Promise.resolve(EDA.dmt_Project.waitForReady(projectUuid, 15000)).catch(() => undefined);
          }
          await new Promise((r) => setTimeout(r, 900));
        }
      } catch (_e) {}
    }
    try {
      let effKind = docKind || "auto";
      const maxAttempts = 5;
      for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
        let curKind = effKind;
        if (curKind === "auto") {
          const pcbsAuto = (EDA.dmt_Pcb && await Promise.resolve(EDA.dmt_Pcb.getAllPcbsInfo()).catch(() => [])) || [];
          const pagesAuto = (EDA.dmt_Schematic && await Promise.resolve(EDA.dmt_Schematic.getAllSchematicPagesInfo()).catch(() => [])) || [];
          if (pcbsAuto.length) curKind = "pcb";
          else if (pagesAuto.length) curKind = "sch";
        }
        if (curKind === "sch") {
          const pages = (EDA.dmt_Schematic && await Promise.resolve(EDA.dmt_Schematic.getAllSchematicPagesInfo()).catch(() => [])) || [];
          if (pages.length) {
            await EDA.dmt_EditorControl.openDocument(pages[0].uuid);
            await new Promise((r) => setTimeout(r, 400));
            await refreshBoardCtxBar();
            return { ok: true, doc: pages[0].name || "Schematic1", kind: "sch" };
          }
        } else if (curKind === "pcb") {
          const pcbs = (EDA.dmt_Pcb && await Promise.resolve(EDA.dmt_Pcb.getAllPcbsInfo()).catch(() => [])) || [];
          if (pcbs.length) {
            await EDA.dmt_EditorControl.openDocument(pcbs[0].uuid);
            await new Promise((r) => setTimeout(r, 400));
            await refreshBoardCtxBar();
            return { ok: true, doc: pcbs[0].name || "PCB1", kind: "pcb" };
          }
        }
        if (attempt < maxAttempts - 1) {
          await new Promise((r) => setTimeout(r, 800));
        }
      }
      return { ok: false, error: "工程中暂未找到 " + (effKind === "sch" ? "原理图页" : "PCB 文档") };
    } catch (err) {
      return { ok: false, error: (err && err.message) || String(err) };
    }
  }

  async function importBase64Epro2ToEasyEda({ base64, friendlyName, fileName, team, folder, openDoc }) {
    if (!EDA || !EDA.sys_FileManager || typeof EDA.sys_FileManager.importProjectByProjectFile !== "function") {
      return { ok: false, error: "当前 EasyEDA 环境不支持 sys_FileManager.importProjectByProjectFile" };
    }
    try {
      const bytes = base64ToBytes(base64);
      let baseFriendly = String(friendlyName || "").trim();
      if ((!baseFriendly || /^(AgentEDA_Board|EasyEDA_Board|PCB1|P1)$/i.test(baseFriendly)) && EDA.dmt_Project && typeof EDA.dmt_Project.getCurrentProjectInfo === "function") {
        const curInfo = await Promise.resolve(EDA.dmt_Project.getCurrentProjectInfo()).catch(() => null);
        const curName = String((curInfo && (curInfo.friendlyName || curInfo.name)) || "").trim();
        if (curName) baseFriendly = curName;
      }
      if (!baseFriendly) baseFriendly = "AgentEDA_Board";
      const fname = fileName || (baseFriendly + ".epro2");
      const file = new File([bytes], fname, { type: "application/octet-stream" });
      const target = await findOrCreatePersonalFolder(team || "Personal", folder || "Agent测试");
      const stamp = new Date();
      const hh = String(stamp.getHours()).padStart(2, "0");
      const mm = String(stamp.getMinutes()).padStart(2, "0");
      const saveName = baseFriendly + "_" + hh + mm;
      const saveTo = {
        operation: "New Project",
        newProjectFriendlyName: saveName,
        newProjectDescription: "Compiled by AgentEDA-Flow 53-tool Engine (@linxi27667)",
      };
      if (target.teamUuid) saveTo.newProjectOwnerTeamUuid = target.teamUuid;
      if (target.folderUuid) saveTo.newProjectOwnerFolderUuid = target.folderUuid;

      const importOpts = { importOption: "ImportDocument", associateFootprint: true, associate3DModel: true };
      let imported = null;
      try {
        imported = await EDA.sys_FileManager.importProjectByProjectFile(
          file,
          "JLCEDA Pro",
          importOpts,
          saveTo
        );
      } catch (_e) {
        imported = null;
      }
      if ((!imported || !imported.uuid) && (saveTo.newProjectOwnerTeamUuid || saveTo.newProjectOwnerFolderUuid)) {
        const minSaveTo = {
          operation: "New Project",
          newProjectFriendlyName: saveName,
          newProjectDescription: saveTo.newProjectDescription,
        };
        try {
          imported = await EDA.sys_FileManager.importProjectByProjectFile(
            file,
            "JLCEDA Pro",
            importOpts,
            minSaveTo
          );
        } catch (_e) {
          imported = null;
        }
      }
      if (!imported || !imported.uuid) {
        if (EDA.sys_FileSystem && typeof EDA.sys_FileSystem.saveFile === "function") {
          try {
            await EDA.sys_FileSystem.saveFile(file, fname);
            return {
              ok: false,
              saved_local: true,
              file_name: fname,
              error: "当前嘉立创可能处于半离线状态，自动云端导入未返回工程 UUID，已触发 .epro2 本地保存，可手动导入该文件。",
            };
          } catch (_e) {}
        }
        return { ok: false, error: "importProjectByProjectFile 未返回新工程 UUID（请确认嘉立创处于全在线状态）" };
      }
      lastImportedBoardInfo = { uuid: imported.uuid, name: imported.friendlyName || saveName };
      const reqKind = openDoc || "auto";
      let opened = await openProjectDoc(imported.uuid, reqKind);
      if (!opened.ok && reqKind === "pcb") {
        opened = await openProjectDoc(imported.uuid, "sch");
      }
      return {
        ok: true,
        project_uuid: imported.uuid,
        friendly_name: imported.friendlyName || saveName,
        opened_doc: opened.ok ? opened.doc : null,
        opened_kind: opened.ok ? opened.kind : null,
        open_note: opened.ok ? "" : opened.error,
      };
    } catch (err) {
      return { ok: false, error: "导入 .epro2 失败: " + ((err && err.message) || String(err)) };
    }
  }

  async function pullAndImportEngineBoard(openDoc, stepUi) {
    if (stepUi) stepUi.update("正在从 AgentEDA 引擎导出 .epro2...");
    const exp = await engineRequest("/api/plugin/engine/export_epro2", "POST", {
      project_id: engineProjectId,
      friendly_name: engineProjectName || "AgentEDA_Board",
      rebuild_pours: true,
    });
    if (!exp || !exp.ok || !exp.base64) {
      return { ok: false, error: (exp && exp.error) || "引擎暂无可导出的 .epro2 工程" };
    }
    if (stepUi) stepUi.update("正在导入嘉立创 EDA 工作区（" + Math.round((exp.size || 0) / 1024) + " KB）...");
    return await importBase64Epro2ToEasyEda({
      base64: exp.base64,
      friendlyName: exp.project_name || engineProjectName || "AgentEDA_Board",
      fileName: exp.name,
      team: "Personal",
      folder: "Agent测试",
      openDoc: openDoc || "pcb",
    });
  }

  async function executeLocalSurgicalTool(name, args, undoEntry) {
    const a = args && typeof args === "object" ? args : {};
    if (name === "highlight_and_locate") {
      if (Array.isArray(a.designators) && a.designators.length) {
        const ok = await locateDesignatorsOnCanvas(a.designators);
        return { ok, located: a.designators };
      }
      if (a.net && EDA && EDA.pcb_Net) {
        if (typeof EDA.pcb_Net.unhighlightAllNets === "function") await EDA.pcb_Net.unhighlightAllNets();
        if (typeof EDA.pcb_Net.highlightNet === "function") await EDA.pcb_Net.highlightNet(String(a.net));
        if (typeof EDA.pcb_Net.selectNet === "function") await EDA.pcb_Net.selectNet(String(a.net));
        if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
        return { ok: true, net: a.net };
      }
      if (Number.isFinite(Number(a.x_mil)) && Number.isFinite(Number(a.y_mil)) && EDA && EDA.pcb_Document) {
        await EDA.pcb_Document.navigateToCoordinates(Number(a.x_mil), Number(a.y_mil));
        return { ok: true, x: Number(a.x_mil), y: Number(a.y_mil) };
      }
      return { ok: false, error: "未提供可定位的位号/网络/坐标" };
    }
    if (name === "inspect_schematic_and_export_pins") return await scanSchematicAndBuildPins(a.export_header !== false);
    if (name === "run_drc_and_dfm_audit") return await runFullPcbAudit(a.include_bom !== false);
    if (name === "apply_safe_fixes") return await applySafeFixActionList(a.actions || [], a.stackup, undoEntry);
    if (name === "sync_epro2_to_engine") return await uploadActiveBoardToEngine();
    if (name === "import_epro2_from_engine") return await pullAndImportEngineBoard(a.open_doc || "pcb");
    return { ok: false, error: "离线模式不支持该工具: " + name + "（请连接本机 AgentEDA-Flow 引擎）" };
  }

  // -------------------------------------------------------------------------
  // Chat Navigation (Back Home / Resume / New Chat) & Rendering
  // -------------------------------------------------------------------------
  const chatStream = el("chatStream");
  const welcomeBox = el("welcomeBox");
  const chatNavBar = el("chatNavBar");
  const resumeChatBar = el("resumeChatBar");
  let chatHistory = [];
  let isRunning = false;
  let viewingHome = true;

  function countMessageRows() {
    return chatStream.querySelectorAll(".msg-row").length;
  }

  function syncChatNavUi() {
    const rows = Array.from(chatStream.querySelectorAll(".msg-row"));
    const hasMsgs = rows.length > 0;
    if (viewingHome) {
      welcomeBox.classList.remove("hidden");
      rows.forEach((r) => r.classList.add("hidden"));
      chatNavBar.classList.add("hidden");
      resumeChatBar.classList.toggle("hidden", !hasMsgs);
      if (hasMsgs) el("resumeChatText").textContent = "有进行中的对话（" + rows.length + " 条）";
    } else {
      welcomeBox.classList.add("hidden");
      rows.forEach((r) => r.classList.remove("hidden"));
      chatNavBar.classList.toggle("hidden", !hasMsgs);
      resumeChatBar.classList.add("hidden");
      if (el("chatTurnBadge")) el("chatTurnBadge").textContent = rows.length + " 条消息";
    }
  }

  function showWelcomeHome() {
    viewingHome = true;
    syncChatNavUi();
    chatStream.scrollTop = 0;
  }

  function resumeConversation() {
    viewingHome = false;
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;
  }

  function resetConversation() {
    chatHistory = [];
    engineProjectId = "";
    engineProjectName = "";
    engineLastEventId = 0;
    engineExportable = false;
    updateEngineStageUi("requirements", "需求");
    Array.from(chatStream.querySelectorAll(".msg-row")).forEach((n) => n.remove());
    viewingHome = true;
    syncChatNavUi();
  }

  el("btnBackHome").addEventListener("click", showWelcomeHome);
  el("btnResumeChat").addEventListener("click", resumeConversation);
  el("btnNewChat").addEventListener("click", resetConversation);

  function appendUserMessage(text) {
    viewingHome = false;
    const row = document.createElement("div");
    row.className = "msg-row user";
    row.innerHTML = '<div class="msg-user-card"><div class="msg-role-tag">我</div><div class="msg-user-text">' + esc(text) + "</div></div>";
    chatStream.appendChild(row);
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;
  }

  function createAssistantCard(retryFn) {
    viewingHome = false;
    const row = document.createElement("div");
    row.className = "msg-row assistant";
    const card = document.createElement("div");
    card.className = "msg-asst-card";

    const head = document.createElement("div");
    head.className = "msg-asst-head";
    head.innerHTML = '<span class="msg-asst-name">AgentEDA 副驾</span><span class="num">' + nowTimeStr() + "</span>";

    const thinkDetails = document.createElement("details");
    thinkDetails.className = "thinking-box hidden";
    thinkDetails.open = true;
    const thinkSummary = document.createElement("summary");
    thinkSummary.className = "thinking-head";
    thinkSummary.innerHTML =
      '<span class="think-head-left"><span class="think-dot"></span><span class="think-sum-txt">准备思考...</span></span>' +
      '<span class="think-meta">展开/折叠</span>';
    const thinkBody = document.createElement("div");
    thinkBody.className = "thinking-body";
    thinkDetails.appendChild(thinkSummary);
    thinkDetails.appendChild(thinkBody);

    const traceDetails = document.createElement("details");
    traceDetails.className = "tool-trace hidden";
    traceDetails.open = true;
    const summary = document.createElement("summary");
    summary.innerHTML = '<span class="trace-sum-txt">准备执行...</span><span class="mono" style="font-size:10px;color:var(--aef-ink-4);">展开/折叠</span>';
    const stepsDiv = document.createElement("div");
    stepsDiv.className = "trace-steps";
    traceDetails.appendChild(summary);
    traceDetails.appendChild(stepsDiv);

    const bodyDiv = document.createElement("div");
    bodyDiv.className = "msg-asst-body";
    bodyDiv.innerHTML = '<p class="chat-p" style="color:var(--aef-ink-3);">正在处理...</p>';

    const actionsDiv = document.createElement("div");
    actionsDiv.className = "msg-actions hidden";

    card.appendChild(head);
    card.appendChild(thinkDetails);
    card.appendChild(traceDetails);
    card.appendChild(bodyDiv);
    card.appendChild(actionsDiv);
    row.appendChild(card);
    chatStream.appendChild(row);
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;

    let thinkRound = 0;
    let thinkActive = false;
    let thinkChars = 0;
    let thinkStartMs = 0;
    let thinkTimer = null;
    let thinkLabel = "";
    let streamBuf = "";

    function updateThinkHeader() {
      const sumTxt = thinkSummary.querySelector(".think-sum-txt");
      const meta = thinkSummary.querySelector(".think-meta");
      const dot = thinkSummary.querySelector(".think-dot");
      const elapsedS = thinkStartMs ? Math.max(0, (Date.now() - thinkStartMs) / 1000) : 0;
      if (thinkActive) {
        dot.classList.remove("done");
        sumTxt.textContent = "正在思考" + (thinkLabel ? ("（" + thinkLabel + " · " + Math.floor(elapsedS) + "s）") : ("（" + Math.floor(elapsedS) + "s）")) + "...";
        meta.textContent = thinkChars > 0 ? (thinkChars + " 字") : "等待首包";
      } else {
        dot.classList.add("done");
        sumTxt.textContent = thinkChars > 0
          ? ("已思考 " + Math.max(1, thinkRound) + " 轮 · " + thinkChars + " 字")
          : ("已推理 " + Math.max(1, thinkRound) + " 轮");
        meta.textContent = elapsedS > 0 ? (elapsedS.toFixed(1) + "s") : "展开/折叠";
      }
    }

    const stepNodes = [];
    function updateSummary() {
      const done = stepNodes.filter((n) => n.state === "ok").length;
      const fail = stepNodes.filter((n) => n.state === "fail").length;
      const running = stepNodes.filter((n) => n.state === "run").length;
      const sTxt = summary.querySelector(".trace-sum-txt");
      if (running) sTxt.textContent = "执行中 (" + done + "/" + stepNodes.length + " 步)...";
      else if (fail) sTxt.textContent = "完成 " + done + " 步，" + fail + " 步需处理";
      else sTxt.textContent = "已完成 " + done + " 个画布步骤";
    }

    return {
      card,
      startThinking(modelName) {
        thinkRound += 1;
        thinkActive = true;
        thinkLabel = formatShortModelLabel(modelName || "");
        if (!thinkStartMs) thinkStartMs = Date.now();
        thinkDetails.classList.remove("hidden");
        thinkDetails.open = true;
        if (thinkRound > 1 && thinkBody.textContent.length > 0) {
          thinkBody.textContent += "\n\n── 第 " + thinkRound + " 轮思考 ──\n";
        }
        updateThinkHeader();
        if (!thinkTimer) {
          thinkTimer = setInterval(() => {
            if (thinkActive) updateThinkHeader();
          }, 1000);
        }
        chatStream.scrollTop = chatStream.scrollHeight;
      },
      appendThinking(delta) {
        const piece = String(delta || "");
        if (!piece) return;
        if (thinkDetails.classList.contains("hidden")) {
          thinkRound = Math.max(1, thinkRound);
          thinkActive = true;
          if (!thinkStartMs) thinkStartMs = Date.now();
          thinkDetails.classList.remove("hidden");
          thinkDetails.open = true;
        }
        thinkChars += piece.length;
        thinkBody.textContent += piece;
        thinkBody.scrollTop = thinkBody.scrollHeight;
        updateThinkHeader();
        chatStream.scrollTop = chatStream.scrollHeight;
      },
      finishThinking(collapse) {
        thinkActive = false;
        if (thinkTimer) {
          clearInterval(thinkTimer);
          thinkTimer = null;
        }
        if (thinkRound > 0 || thinkChars > 0) {
          updateThinkHeader();
          if (collapse) thinkDetails.open = false;
        }
      },
      appendStreamMarkdown(delta) {
        const piece = String(delta || "");
        if (!piece) return;
        streamBuf += piece;
        bodyDiv.innerHTML = Core.renderSafeMarkdownLite(streamBuf);
        bodyDiv.querySelectorAll(".ref-chip").forEach((chip) => {
          chip.addEventListener("click", () => { if (chip.dataset.ref) locateDesignatorsOnCanvas([chip.dataset.ref]); });
        });
        chatStream.scrollTop = chatStream.scrollHeight;
      },
      resetStreamBuffer() { streamBuf = ""; },
      addStep(label) {
        traceDetails.classList.remove("hidden");
        const item = document.createElement("div");
        item.className = "trace-item";
        item.innerHTML = '<span class="trace-icon run">·</span><span class="trace-txt">' + esc(label) + "</span>";
        stepsDiv.appendChild(item);
        const rec = { el: item, state: "run" };
        stepNodes.push(rec);
        updateSummary();
        chatStream.scrollTop = chatStream.scrollHeight;
        return {
          update(t) { item.querySelector(".trace-txt").textContent = t; chatStream.scrollTop = chatStream.scrollHeight; },
          done(ok, t) {
            rec.state = ok ? "ok" : "fail";
            const ic = item.querySelector(".trace-icon");
            ic.className = "trace-icon " + (ok ? "ok" : "fail");
            ic.textContent = ok ? "✓" : "!";
            if (t) item.querySelector(".trace-txt").textContent = t;
            updateSummary();
            chatStream.scrollTop = chatStream.scrollHeight;
          },
        };
      },
      collapseTrace() { traceDetails.open = false; },
      setMarkdown(md, tone) {
        card.classList.remove("warn", "err");
        if (tone === "warn" || tone === true) card.classList.add("warn");
        if (tone === "err") card.classList.add("err");
        bodyDiv.innerHTML = Core.renderSafeMarkdownLite(md || "");
        bodyDiv.querySelectorAll(".ref-chip").forEach((chip) => {
          chip.addEventListener("click", () => { if (chip.dataset.ref) locateDesignatorsOnCanvas([chip.dataset.ref]); });
        });
        chatStream.scrollTop = chatStream.scrollHeight;
      },
      setActions({ undoEntry, showRetry, showBackHome, showSettings, customButtons }) {
        actionsDiv.innerHTML = "";
        let any = false;
        if (Array.isArray(customButtons)) {
          customButtons.forEach((cb) => {
            any = true;
            const bc = document.createElement("button");
            bc.className = "mini-btn" + (cb.primary ? " primary" : "");
            bc.type = "button";
            bc.textContent = cb.label;
            bc.addEventListener("click", () => cb.onClick && cb.onClick(bc));
            actionsDiv.appendChild(bc);
          });
        }
        if (undoEntry && undoEntry.hasChanges()) {
          any = true;
          const b = document.createElement("button");
          b.className = "mini-btn";
          b.type = "button";
          b.textContent = "撤回这一步";
          b.addEventListener("click", async () => {
            b.disabled = true;
            const r = await revertUndoEntry(undoEntry);
            b.textContent = r.ok ? "已撤回" : "撤回失败";
            toast(r.ok ? ("已还原 " + r.restored + " 项改动") : r.message);
          });
          actionsDiv.appendChild(b);

          if (undoEntry.modifiedRefs.length) {
            const uniq = Array.from(new Set(undoEntry.modifiedRefs)).slice(0, 12);
            const bl = document.createElement("button");
            bl.className = "mini-btn";
            bl.type = "button";
            bl.textContent = "定位改动器件 (" + uniq.length + ")";
            bl.addEventListener("click", () => locateDesignatorsOnCanvas(uniq));
            actionsDiv.appendChild(bl);
          }
        }
        if (showRetry && typeof retryFn === "function") {
          any = true;
          const br = document.createElement("button");
          br.className = "mini-btn primary";
          br.type = "button";
          br.textContent = "重试";
          br.addEventListener("click", retryFn);
          actionsDiv.appendChild(br);
        }
        if (showSettings) {
          any = true;
          const bs = document.createElement("button");
          bs.className = "mini-btn primary";
          bs.type = "button";
          bs.textContent = "配对 AgentEDA 引擎";
          bs.addEventListener("click", openSettingsModal);
          actionsDiv.appendChild(bs);
        }
        if (showBackHome) {
          any = true;
          const bh = document.createElement("button");
          bh.className = "mini-btn";
          bh.type = "button";
          bh.textContent = "← 返回主页";
          bh.addEventListener("click", showWelcomeHome);
          actionsDiv.appendChild(bh);
        }
        actionsDiv.classList.toggle("hidden", !any);
      },
      setGateCard(gate, onDecide) {
        let box = card.querySelector(".gate-card");
        if (!gate || gate.status !== "WAITING_CONFIRMATION") {
          if (box) box.remove();
          return;
        }
        if (!box) {
          box = document.createElement("div");
          box.className = "gate-card";
          card.insertBefore(box, actionsDiv);
        }
        box.innerHTML =
          '<div class="gate-title">方案计划门等待批准（' + esc(gate.plan_hash || "") + "）</div>" +
          "<div>" + esc(gate.summary || "请确认当前方案后继续进入原理图编译与 PCB 实现。") + "</div>" +
          '<div class="btn-row">' +
          '<button class="mini-btn primary" type="button" data-gate="approve">批准并继续</button>' +
          '<button class="mini-btn" type="button" data-gate="revise">局部修订</button>' +
          '<button class="mini-btn" type="button" data-gate="reject">驳回</button>' +
          "</div>";
        box.querySelectorAll("[data-gate]").forEach((btn) => {
          btn.addEventListener("click", () => onDecide && onDecide(btn.dataset.gate, gate, box));
        });
        chatStream.scrollTop = chatStream.scrollHeight;
      },
      setQuestionCard(qcard, onAnswer) {
        let box = card.querySelector(".q-card");
        if (!qcard) {
          if (box) box.remove();
          return;
        }
        if (!box) {
          box = document.createElement("div");
          box.className = "gate-card q-card";
          card.insertBefore(box, actionsDiv);
        }
        const opts = Array.isArray(qcard.options) ? qcard.options : [];
        box.innerHTML =
          '<div class="gate-title">' + esc(qcard.title || "需要你确认的设计边界") + "</div>" +
          "<div>" + esc(qcard.question || "") + "</div>" +
          (opts.length ? '<div class="question-opts">' + opts.map((o) => '<button class="mini-btn" type="button" data-qopt="' + esc(o) + '">' + esc(o) + "</button>").join("") + "</div>" : "");
        box.querySelectorAll("[data-qopt]").forEach((btn) => {
          btn.addEventListener("click", () => {
            box.remove();
            if (onAnswer) onAnswer(btn.dataset.qopt);
          });
        });
        chatStream.scrollTop = chatStream.scrollHeight;
      },
    };
  }

  function setRunningState(running) {
    isRunning = running;
    el("btnSendChat").disabled = running;
    el("btnStopRun").classList.toggle("hidden", !running);
  }

  const ENGINE_START_CMD = "uv run agent-eda-flow studio --host 127.0.0.1 --port 18432";

  async function runOfflineIntentFallback(intentId, ui) {
    const labelMap = {
      audit_and_fix: "一键查错并修收费孔/丝印",
      sch_pins: "原理图检查与导出引脚表",
    };
    const undoEntry = await beginTxn(labelMap[intentId] || intentId);
    try {
      if (intentId === "audit_and_fix") {
        const s1 = ui.addStep("执行 DRC / 收费孔 / 倒置丝印 / BOM 体检...");
        const aud = await executeLocalSurgicalTool("run_drc_and_dfm_audit", { include_bom: true }, undoEntry);
        if (!aud.ok) {
          s1.done(false, aud.message || "未打开 PCB 文档");
          ui.setMarkdown("### 暂时无法执行体检\n" + (aud.message || "请先在嘉立创 EDA 中打开 PCB 文档。"), "warn");
          ui.setActions({ showRetry: true, showBackHome: true });
          return;
        }
        s1.done(true, "评分 " + aud.health_score + " (" + aud.grade + ") · 可省 ¥" + aud.savings_rmb);
        const fixList = [];
        if (aud.paid_vias > 0) fixList.push("fix_microvias");
        if (aud.upside_down_silks > 0) fixList.push("fix_silkscreen");
        let fixDetail = "无收费微孔或倒置丝印需要修复。";
        if (fixList.length) {
          const s2 = ui.addStep("执行安全修复：" + fixList.join(", "));
          const fx = await executeLocalSurgicalTool("apply_safe_fixes", { actions: fixList }, undoEntry);
          fixDetail = (fx.results || []).map((r) => "- " + r.detail).join("\n");
          s2.done(true, "已安全修复 " + fixList.length + " 类项");
        }
        await commitTxn(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "### 离线体检结果：**" + aud.health_score + " 分 (" + aud.grade + ")**\n" +
          "- DRC 报错：**" + aud.drc_errors + "** 项\n" +
          "- 收费微孔：**" + aud.paid_vias + "** 个 · 倒置丝印：**" + aud.upside_down_silks + "** 处\n" +
          "- 可换基础库：**" + aud.ext_bom_kinds_savable + "** 种（预计省 **¥" + aud.savings_rmb + "**）\n\n" +
          fixDetail
        );
        ui.setActions({ undoEntry, showBackHome: true });
      } else if (intentId === "sch_pins") {
        const s1 = ui.addStep("扫描原理图网表并生成 board_pins.h...");
        const res = await executeLocalSurgicalTool("inspect_schematic_and_export_pins", { export_header: true }, undoEntry);
        if (!res.ok) {
          s1.done(false, res.message || "未打开原理图文档");
          ui.setMarkdown("### 暂时无法扫描原理图\n" + (res.message || "请先切换到原理图标签页。"), "warn");
          ui.setActions({ showRetry: true, showBackHome: true });
          return;
        }
        s1.done(true, "单端网 " + res.single_pin_nets.length + " 个 · 宏 " + res.pin_macro_count + " 条");
        ui.collapseTrace();
        const singleTxt = res.single_pin_nets.length ? res.single_pin_nets.slice(0, 8).join(", ") : "无";
        const typoTxt = res.typo_warnings.length ? res.typo_warnings.slice(0, 5).map((t) => (t.a || "") + " ~ " + (t.b || "")).join("; ") : "无";
        ui.setMarkdown(
          "### 原理图检查完成\n- 单端悬空网：" + singleTxt + "\n- 相似网名疑点：" + typoTxt +
          "\n- 已生成 **" + res.pin_macro_count + "** 条 `board_pins.h` 宏定义（可在「常用工具」页一键复制/导出）。"
        );
        ui.setActions({ showBackHome: true });
      }
    } finally {
      await refreshBoardCtxBar();
    }
  }

  async function runEngineDeepAudit(ui) {
    const s1 = engineProjectId
      ? ui.addStep("同步当前工程（如已在 Studio 编译可直接体检）...")
      : ui.addStep("正在导出当前工程 .epro2 并上传至 AgentEDA 引擎...");
    let targetPid = engineProjectId;
    let targetBoardPath = "";
    let targetName = engineProjectName;
    if (!targetPid) {
      const up = await uploadActiveBoardToEngine();
      if (!up || !up.ok) {
        s1.done(false, (up && up.error) || "导出/上传失败");
        ui.setMarkdown("### 无法上传当前板卡\n" + ((up && up.error) || "请先在嘉立创 EDA 打开工程文档，或点击顶部「拉取工程」绑定 Studio 工程。"), "warn");
        ui.setActions({ showRetry: true, showBackHome: true });
        return;
      }
      targetPid = up.project_id;
      targetBoardPath = up.board_path || "";
      targetName = up.project_name || targetName;
      s1.done(true, "已上传 " + Math.round((up.size_bytes || 0) / 1024) + " KB -> " + targetName);
    } else {
      s1.done(true, "复用已绑定工程 -> " + (targetName || targetPid));
    }

    const s2 = ui.addStep("运行 P1–P15 PCB 审计、IPC-2152、原理图 10 门禁、电源图规则与 PinMux...");
    const aud = await engineRequest("/api/plugin/engine/audit_board", "POST", {
      project_id: targetPid,
      board_path: targetBoardPath || undefined,
    });
    if (!aud || !aud.ok) {
      s2.done(false, (aud && aud.error) || "审计失败");
      ui.setMarkdown("### 深度体检失败\n" + ((aud && aud.error) || "未知错误"), "err");
      ui.setActions({ showRetry: true, showBackHome: true });
      return;
    }
    const pcb = aud.pcb_audit || {};
    const pi = aud.power_integrity || {};
    const sch = aud.schematic_audit || {};
    const schSum = sch.summary || {};
    const pg = aud.power_graph || {};
    const pm = aud.pinmux || {};
    s2.done(
      pcb.verdict !== "FAIL" && sch.verdict !== "FAIL" && pg.verdict !== "FAIL",
      "SCH=" + (sch.verdict || "UNMEASURED") + " · PG=" + (pg.verdict || "UNMEASURED") + " · PCB=" + (pcb.verdict || "UNMEASURED")
    );
    ui.collapseTrace();

    const schDetail = schSum.error_count != null
      ? ("（错误 " + schSum.error_count + " / 标志压线 " + (schSum.total_flag_collisions || 0) + " / 引脚区交叉 " + (schSum.total_pin_zone_wire_crossings || 0) + "）")
      : "";
    const pgDetail = pg.rules_evaluated != null
      ? ("（核查 " + pg.rules_evaluated + " 规则 / 问题 " + ((pg.findings || []).length) + "）")
      : "";
    const lines = [
      "### AgentEDA 53 工具引擎深度体检",
      "- **原理图 10 门禁**：**" + (sch.verdict || "UNMEASURED") + "**" + schDetail + (sch.delivery_ready ? " · 可交付" : ""),
      "- **芯片电源图规则（power_graph）**：**" + (pg.verdict || "UNMEASURED") + "**" + pgDetail,
      "- **PCB 15 门禁**：**" + (pcb.verdict || "UNMEASURED") + "**" + (pcb.error_count != null ? ("（错误 " + pcb.error_count + " / 告警 " + (pcb.warning_count || 0) + "）") : ""),
      "- **IPC-2152 电源完整性**：**" + (pi.verdict || "UNMEASURED") + "**" + (pi.rails_count != null ? ("（核查 " + pi.rails_count + " 轨）") : ""),
      "- **MCU PinMux**：**" + (pm.verdict || "UNMEASURED") + "**",
    ];
    const topFindings = Array.isArray(pcb.findings) ? pcb.findings.slice(0, 8) : [];
    if (topFindings.length) {
      lines.push("", "**重点待修项**：");
      topFindings.forEach((f) => {
        const fTxt = String(f.message || f.msg || f.detail || "").slice(0, 90);
        const fRef = String(f.target || f.ref || f.designator || "");
        lines.push("- `[" + (f.gate || f.code || "CHECK") + "]` " + fRef + (fTxt ? (" " + fTxt) : ""));
      });
    }
    if (Array.isArray(aud.refs) && aud.refs.length) {
      lines.push("", "点击位号高亮定位：" + aud.refs.slice(0, 10).join(" "));
    }
    const anyFail = pcb.verdict === "FAIL" || sch.verdict === "FAIL" || pg.verdict === "FAIL";
    ui.setMarkdown(lines.join("\n"), anyFail ? "warn" : null);
    ui.setActions({
      showBackHome: true,
      customButtons: (Array.isArray(aud.refs) && aud.refs.length)
        ? [{ label: "标红问题器件 (" + Math.min(10, aud.refs.length) + ")", onClick: () => locateDesignatorsOnCanvas(aud.refs.slice(0, 10)) }]
        : [],
    });
  }

  async function pollEngineTurn(projectId, startAfterId, ui) {
    let cursor = startAfterId || 0;
    const stepByCall = new Map();
    let finalMd = "";
    let hasError = false;
    let lastSnap = null;
    const deadline = Date.now() + 20 * 60 * 1000;

    while (Date.now() < deadline) {
      if (stopRequested) {
        try { await engineRequest("/api/plugin/engine/cancel", "POST", { project_id: projectId }); } catch (_e) {}
      }
      await new Promise((r) => setTimeout(r, 450));
      let data;
      try {
        data = await engineRequest("/api/plugin/engine/poll?project_id=" + encodeURIComponent(projectId) + "&after_id=" + cursor, "GET", null);
      } catch (_e) {
        continue;
      }
      if (!data || !data.ok) break;
      cursor = Number(data.last_event_id) || cursor;
      engineLastEventId = cursor;
      lastSnap = data.snapshot || lastSnap;

      const events = Array.isArray(data.events) ? data.events : [];
      for (const ev of events) {
        const d = ev.data || {};
        if (ev.type === "stage_changed") {
          updateEngineStageUi(d.stage, d.label);
        } else if (ev.type === "thinking_start") {
          ui.startThinking(d.model);
        } else if (ev.type === "thinking_delta") {
          ui.appendThinking(d.delta);
        } else if (ev.type === "thinking_end") {
          ui.finishThinking(false);
        } else if (ev.type === "assistant_delta") {
          ui.appendStreamMarkdown(d.delta);
        } else if (ev.type === "tool_start") {
          ui.finishThinking(true);
          const lbl = Core.formatEngineToolLabel(d.name);
          const s = ui.addStep("执行 " + lbl + " (" + d.name + ")...");
          stepByCall.set(d.call_id, { step: s, label: lbl, name: d.name });
        } else if (ev.type === "tool_end") {
          const rec = stepByCall.get(d.call_id);
          const ok = String(d.verdict || "").toUpperCase() !== "FAIL";
          const txt = Core.formatEngineToolLabel(d.name) + " — " + (d.summary || d.verdict || "完成") + (d.duration_ms != null ? (" (" + d.duration_ms + "ms)") : "");
          if (rec) rec.step.done(ok, txt);
          else ui.addStep(txt).done(ok, txt);
        } else if (ev.type === "assistant_message" && d.content) {
          ui.resetStreamBuffer();
          finalMd = String(d.content);
          hasError = false;
          ui.setMarkdown(finalMd);
        } else if (ev.type === "usage_update") {
          const headTime = ui.card.querySelector(".msg-asst-head .num");
          const badge = Core.formatUsageBadge(d);
          if (headTime && badge) headTime.textContent = nowTimeStr() + " · " + badge;
        } else if (ev.type === "error") {
          ui.finishThinking(true);
          hasError = true;
          finalMd = "### 引擎执行报错\n" + String(d.message || d.code || "未知错误");
          if (/502|503|504|429/.test(finalMd)) {
            finalMd += "\n\n> 上游模型网关临时故障，请稍后重试，或点击右上角切换模型配置。你也可以直接使用「一键跑 4 层规则 PCB」「深度体检」等零 LLM 依赖能力。";
          }
          ui.setMarkdown(finalMd, "err");
        } else if (ev.type === "brake_triggered") {
          ui.finishThinking(true);
          finalMd = "### 引擎已自动刹车（" + esc(d.kind || "brake") + "）\n" + String(d.message || "") + (d.suggestion ? ("\n\n> " + d.suggestion) : "");
          ui.setMarkdown(finalMd, "warn");
        }
      }

      if (lastSnap) {
        updateEngineStageUi(lastSnap.stage, lastSnap.stage_label);
        engineExportable = Boolean(lastSnap.has_exportable_board);
        if (lastSnap.plan_gate && lastSnap.plan_gate.status === "WAITING_CONFIRMATION") {
          ui.setGateCard(lastSnap.plan_gate, async (action, gate, box) => {
            box.innerHTML = "<div>正在提交计划门决策：" + esc(action) + "...</div>";
            await engineRequest("/api/plugin/engine/gate", "POST", {
              project_id: projectId,
              action,
              plan_hash: gate.plan_hash,
              auto_continue: action === "approve",
            });
            box.remove();
            if (action === "approve") {
              const cont = await pollEngineTurn(projectId, cursor, ui);
              if (cont.snap && cont.snap.has_exportable_board && el("chkAutoImport") && el("chkAutoImport").checked) {
                const sImpG = ui.addStep("计划门已通过，正在自动导回 .epro2 至嘉立创 EDA...");
                const impG = await pullAndImportEngineBoard("auto", sImpG);
                sImpG.done(Boolean(impG && impG.ok), impG && impG.ok ? ("已打开 " + (impG.opened_doc || impG.friendly_name)) : ((impG && impG.error) || "导回失败"));
              }
            }
          });
        }
        if (lastSnap.pending_question) {
          ui.setQuestionCard(lastSnap.pending_question, (answer) => {
            runUserPrompt(answer, null);
          });
        }
        if (!lastSnap.busy) {
          ui.finishThinking(true);
          break;
        }
      }
    }
    ui.finishThinking(true);
    return { finalMd, hasError, snap: lastSnap, lastEventId: cursor };
  }

  async function runEnginePcbPipeline(ui) {
    let targetPid = engineProjectId;
    let uploaded = null;
    if (!targetPid) {
      const sUp = ui.addStep("导出当前工程 .epro2 上传至 AgentEDA 引擎...");
      uploaded = await uploadActiveBoardToEngine();
      if (!uploaded || !uploaded.ok) {
        sUp.done(false, (uploaded && uploaded.error) || "导出/上传失败");
        ui.setMarkdown("### 无法启动 4 层规则 PCB 流水线\n" + ((uploaded && uploaded.error) || "请先打开工程或点击顶部「拉取工程」绑定 Studio 工程。"), "warn");
        ui.setActions({ showRetry: true, showBackHome: true });
        return;
      }
      targetPid = uploaded.project_id;
      sUp.done(true, "已上传 " + Math.round((uploaded.size_bytes || 0) / 1024) + " KB");
    }
    const sStart = ui.addStep("启动确定性 4 层规则 PCB 流水线（零 LLM 依赖）...");
    const startRes = await engineRequest("/api/plugin/engine/run_pcb_pipeline", "POST", {
      project_id: targetPid,
      board_path: (uploaded && uploaded.board_path) || undefined,
      layer_count: 4,
      stackup: "JLC04161H-7628",
      corner_radius_mil: 118,
      route_engine: "auto",
    });
    if (!startRes || !startRes.ok) {
      sStart.done(false, (startRes && startRes.error) || "启动失败");
      ui.setMarkdown("### 启动 4 层规则 PCB 失败\n" + ((startRes && startRes.error) || "未知错误"), "err");
      ui.setActions({ showRetry: true, showBackHome: true });
      return;
    }
    engineProjectId = startRes.project_id;
    engineProjectName = startRes.project_name || engineProjectName;
    sStart.done(true, "工程 " + engineProjectName + " · JLC04161H-7628");
    const polled = await pollEngineTurn(engineProjectId, Number(startRes.last_event_id) || 0, ui);
    ui.collapseTrace();
    const customButtons = [];
    if (!polled.hasError && el("chkAutoImport") && el("chkAutoImport").checked && !stopRequested) {
      const sImp = ui.addStep("正在自动导回布好的 4 层 .epro2 至嘉立创 EDA...");
      const imp = await pullAndImportEngineBoard("pcb", sImp);
      if (imp && imp.ok) {
        sImp.done(true, "已导入 " + imp.friendly_name + (imp.opened_doc ? (" · 已打开 " + imp.opened_doc) : ""));
        customButtons.push(
          { label: "切到原理图", onClick: () => openProjectDoc(imp.project_uuid, "sch") },
          { label: "切到 PCB", primary: true, onClick: () => openProjectDoc(imp.project_uuid, "pcb") }
        );
      } else {
        sImp.done(false, (imp && imp.error) || "导回失败");
        customButtons.push({
          label: "重试导回 PCB",
          primary: true,
          onClick: async (btn) => { btn.disabled = true; await pullAndImportEngineBoard("pcb"); btn.disabled = false; },
        });
      }
    }
    if (polled.finalMd) ui.setMarkdown(polled.finalMd, polled.hasError ? "err" : null);
    ui.setActions({ showRetry: polled.hasError, showBackHome: true, customButtons });
  }

  async function bindAndImportStudioProject(chosen) {
    if (isRunning || !chosen) return;
    stopRequested = false;
    setRunningState(true);
    appendUserMessage("拉取 Studio 工程：" + (chosen.name || chosen.project_id));
    const ui = createAssistantCard(() => bindAndImportStudioProject(chosen));
    try {
      engineProjectId = chosen.project_id;
      engineProjectName = chosen.name;
      engineExportable = Boolean(chosen.has_exportable_board);
      updateEngineStageUi(chosen.stage, chosen.stage_label);
      const s2 = ui.addStep("正在导出并导入 .epro2 至嘉立创 EDA：" + chosen.name + "...");
      const imp = await pullAndImportEngineBoard("auto", s2);
      if (imp && imp.ok) {
        s2.done(true, "已打开 " + (imp.opened_doc || imp.friendly_name));
        ui.collapseTrace();
        ui.setMarkdown(
          "### 已从 Studio 拉取并打开：**" + esc(imp.friendly_name) + "**\n" +
          "- 已绑定工程 ID：`" + esc(engineProjectId) + "`\n" +
          "- 打开文档：**" + esc(imp.opened_doc || "未自动打开") + "**\n\n" +
          "下一步可直接点 **「当前板 15 门禁 + PI 深度体检」** 或 **「从当前原理图一键跑 4 层规则 PCB」**。"
        );
        ui.setActions({
          showBackHome: true,
          customButtons: [
            { label: "切到原理图", onClick: () => openProjectDoc(imp.project_uuid, "sch") },
            { label: "切到 PCB", primary: true, onClick: () => openProjectDoc(imp.project_uuid, "pcb") },
          ],
        });
      } else {
        s2.done(false, (imp && imp.error) || "导回失败");
        ui.setMarkdown("### 拉取 .epro2 失败\n" + ((imp && imp.error) || "未知错误"), "err");
        ui.setActions({ showRetry: true, showBackHome: true });
      }
    } catch (err) {
      ui.setMarkdown(formatLlmNetError(err, copilotCfg.mode), "err");
      ui.setActions({ showRetry: true, showBackHome: true });
    } finally {
      setRunningState(false);
      await refreshBoardCtxBar();
    }
  }

  async function pullLatestStudioProjectToEasyEda() {
    if (isRunning) return;
    if (!isEngineConnected()) {
      toast("请先配对本机 AgentEDA 引擎");
      openSettingsModal();
      return;
    }
    stopRequested = false;
    setRunningState(true);
    appendUserMessage("从本机 Studio 拉取工程并打开");
    const ui = createAssistantCard(() => pullLatestStudioProjectToEasyEda());
    try {
      const s1 = ui.addStep("正在读取 Studio 工程列表...");
      const listRes = await engineRequest("/api/plugin/engine/projects", "GET", null);
      const projs = (listRes && Array.isArray(listRes.projects)) ? listRes.projects : [];
      if (!projs.length) {
        s1.done(false, "Studio 暂无工程");
        ui.setMarkdown("### 暂无可拉取工程\n请先在 Studio 或插件内新建工程。", "warn");
        ui.setActions({ showBackHome: true });
        return;
      }
      if (projs.length > 1) {
        s1.done(true, "发现 " + projs.length + " 个工程，请选择要绑定的目标");
        ui.collapseTrace();
        ui.setMarkdown("### 请选择要从 Studio 拉取的工程\n点击右侧按钮即可绑定并在嘉立创 EDA 中打开。");
        const listDiv = document.createElement("div");
        listDiv.className = "proj-picker-list";
        projs.slice().reverse().forEach((p) => {
          const row = document.createElement("div");
          row.className = "proj-picker-row";
          const main = document.createElement("div");
          main.className = "proj-picker-main";
          const nm = document.createElement("div");
          nm.className = "proj-picker-name";
          nm.textContent = p.name || p.project_id;
          const meta = document.createElement("div");
          meta.className = "proj-picker-meta";
          meta.textContent = (p.stage_label || p.stage || "-") + " · " + (p.has_exportable_board ? "可导出板卡" : "暂无板卡");
          main.appendChild(nm);
          main.appendChild(meta);
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "mini-btn" + (p.has_exportable_board ? " primary" : "");
          btn.textContent = "绑定并导入";
          btn.disabled = !p.has_exportable_board;
          btn.addEventListener("click", () => bindAndImportStudioProject(p));
          row.appendChild(main);
          row.appendChild(btn);
          listDiv.appendChild(row);
        });
        ui.card.appendChild(listDiv);
        ui.setActions({ showBackHome: true });
        return;
      }
      const chosen = projs[0];
      engineProjectId = chosen.project_id;
      engineProjectName = chosen.name;
      engineExportable = Boolean(chosen.has_exportable_board);
      updateEngineStageUi(chosen.stage, chosen.stage_label);
      s1.done(true, "已绑定：" + chosen.name);
      const s2 = ui.addStep("正在导出并导入 .epro2 至嘉立创 EDA...");
      const imp = await pullAndImportEngineBoard("auto", s2);
      if (imp && imp.ok) {
        s2.done(true, "已打开 " + (imp.opened_doc || imp.friendly_name));
        ui.collapseTrace();
        ui.setMarkdown(
          "### 已从 Studio 拉取并打开：**" + esc(imp.friendly_name) + "**\n" +
          "- 已绑定工程 ID：`" + esc(engineProjectId) + "`\n" +
          "- 打开文档：**" + esc(imp.opened_doc || "未自动打开") + "**\n\n" +
          "下一步可直接点 **「当前板 15 门禁 + PI 深度体检」** 或 **「从当前原理图一键跑 4 层规则 PCB」**。"
        );
        ui.setActions({
          showBackHome: true,
          customButtons: [
            { label: "切到原理图", onClick: () => openProjectDoc(imp.project_uuid, "sch") },
            { label: "切到 PCB", primary: true, onClick: () => openProjectDoc(imp.project_uuid, "pcb") },
          ],
        });
      } else {
        s2.done(false, (imp && imp.error) || "导回失败");
        ui.setMarkdown("### 拉取 .epro2 失败\n" + ((imp && imp.error) || "未知错误"), "err");
        ui.setActions({ showRetry: true, showBackHome: true });
      }
    } catch (err) {
      ui.setMarkdown(formatLlmNetError(err, copilotCfg.mode), "err");
      ui.setActions({ showRetry: true, showBackHome: true });
    } finally {
      setRunningState(false);
      await refreshBoardCtxBar();
    }
  }

  async function runEnginePrompt(text, intentId, ui) {
    const isFromScratch = Core.shouldStartNewEngineProject(text, intentId, engineProjectId);
    let uploaded = null;
    if (!isFromScratch) {
      const st = await detectActiveDocState();
      if (st.kind !== "none" && (!engineProjectId || intentId === "engine_reroute")) {
        const sUp = ui.addStep("导出当前工程 .epro2 同步给 AgentEDA 引擎...");
        uploaded = await uploadActiveBoardToEngine(engineProjectId || undefined);
        if (!uploaded || !uploaded.ok) {
          sUp.done(false, (uploaded && uploaded.error) || "跳过同步");
        } else {
          sUp.done(true, "已同步 " + Math.round((uploaded.size_bytes || 0) / 1024) + " KB");
        }
      }
    }

    const stNow = await detectActiveDocState();
    let realProjName = "";
    try {
      if (EDA && EDA.dmt_Project && typeof EDA.dmt_Project.getCurrentProjectInfo === "function") {
        const curP = await Promise.resolve(EDA.dmt_Project.getCurrentProjectInfo()).catch(() => null);
        realProjName = String((curP && (curP.friendlyName || curP.name)) || "").trim();
      }
    } catch (_e) {}
    const reqProjName = intentId === "engine_build_demo"
      ? "AgentEDA_Carbon_Demo"
      : (realProjName || undefined);
    const sStart = ui.addStep("提交任务至本机 AgentEDA 53 工具引擎...");
    const startRes = await engineRequest("/api/plugin/engine/chat", "POST", {
      project_id: isFromScratch ? undefined : (engineProjectId || undefined),
      new_project: isFromScratch,
      project_name: reqProjName,
      message: text,
      mode: engineCopilotMode,
      board_path: (uploaded && uploaded.board_path) || undefined,
      canvas_snapshot: Core.buildStudioCanvasSnapshot({
        doc: realProjName || stNow.docName,
        componentCount: stNow.compCount,
      }),
    });
    engineProjectId = startRes.project_id;
    engineProjectName = startRes.project_name || engineProjectName;
    updateEngineStageUi(startRes.stage);
    sStart.done(true, "工程 " + engineProjectName + " · " + (engineCopilotMode === "free" ? "自由协驾" : "严审把关"));

    const polled = await pollEngineTurn(engineProjectId, Number(startRes.last_event_id) || 0, ui);
    ui.collapseTrace();
    const finalizeEngineTurn = async (curPolled) => {
      const snap = curPolled.snap || {};
      const stillBusy = Boolean(snap.busy);
      const customButtons = [];

      if (stillBusy) {
        const busyMsg = "### 引擎后台仍在执行中\n已超过单次轮询窗口，后台任务未被中断，暂不自动导回半成品 `.epro2`。点击下方按钮可继续跟踪并在完成后自动导回。";
        ui.setMarkdown(curPolled.finalMd ? (curPolled.finalMd + "\n\n---\n" + busyMsg) : busyMsg, "warn");
        customButtons.push({
          label: "继续跟踪后台任务",
          primary: true,
          onClick: async (btn) => {
            if (isRunning) return;
            btn.disabled = true;
            stopRequested = false;
            setRunningState(true);
            try {
              const nextPolled = await pollEngineTurn(engineProjectId, curPolled.lastEventId, ui);
              ui.collapseTrace();
              await finalizeEngineTurn(nextPolled);
            } finally {
              setRunningState(false);
              await refreshBoardCtxBar();
            }
          },
        });
        ui.setActions({ showBackHome: true, customButtons });
        return;
      }

      if (snap.has_exportable_board && !curPolled.hasError) {
        const autoImp = el("chkAutoImport") && el("chkAutoImport").checked;
        if (autoImp && !stopRequested && snap.status !== "WAITING_CONFIRMATION" && snap.status !== "WAITING_USER") {
          const sImp = ui.addStep("准备导回 .epro2 至嘉立创 EDA...");
          const imp = await pullAndImportEngineBoard("auto", sImp);
          if (imp && imp.ok) {
            sImp.done(true, "已导入 " + imp.friendly_name + (imp.opened_doc ? (" · 已打开 " + imp.opened_doc) : ""));
            customButtons.push(
              { label: "切到原理图", onClick: () => openProjectDoc(imp.project_uuid, "sch") },
              { label: "切到 PCB", primary: true, onClick: () => openProjectDoc(imp.project_uuid, "pcb") }
            );
          } else {
            sImp.done(false, (imp && imp.error) || "自动导回失败");
            customButtons.push({
              label: "重试导回 PCB",
              primary: true,
              onClick: async (btn) => { btn.disabled = true; await pullAndImportEngineBoard("pcb"); btn.disabled = false; },
            });
          }
        } else {
          customButtons.push(
            { label: "导回打开 PCB", primary: true, onClick: async (btn) => { btn.disabled = true; await pullAndImportEngineBoard("pcb"); btn.disabled = false; } },
            { label: "导回打开原理图", onClick: async (btn) => { btn.disabled = true; await pullAndImportEngineBoard("sch"); btn.disabled = false; } }
          );
        }
      }

      if (curPolled.finalMd) ui.setMarkdown(curPolled.finalMd, curPolled.hasError ? "err" : null);
      else ui.setMarkdown("引擎本轮已结束（状态：**" + (snap.status || "IDLE") + "**）。");
      ui.setActions({ showRetry: curPolled.hasError, showSettings: curPolled.hasError, showBackHome: true, customButtons });
    };
    await finalizeEngineTurn(polled);
  }

  async function runUserPrompt(userText, fallbackIntentId) {
    const text = String(userText || "").trim();
    if (!text || isRunning) return;
    stopRequested = false;
    setRunningState(true);
    appendUserMessage(text);
    const ui = createAssistantCard(() => runUserPrompt(text, fallbackIntentId));

    try {
      // Offline surgical quick actions work 100% locally even without Studio
      if (fallbackIntentId === "audit_and_fix" || fallbackIntentId === "sch_pins") {
        await runOfflineIntentFallback(fallbackIntentId, ui);
        return;
      }

      if (!isEngineConnected()) {
        ui.setMarkdown(
          "### 需要连接本机 AgentEDA-Flow 53 工具引擎\n" +
          "为保证严格遵循 **Carbon-A4 虚线原理图 → 规则布局 → 45°/Freerouting 布线 → 零压盘丝印 → 原生 DRC** 规范，全流程设计已全部交由本机 Python 引擎执行（彻底禁用盲猜手绘与原生自动布线）。\n\n" +
          "启动命令：\n```bash\n" + ENGINE_START_CMD + "\n```\n\n" +
          "> 提示：启动后将终端打印的 `Pairing Token` 填入右上角「配对引擎」。离线模式下仍可使用「一键查错并修收费孔/倒置丝印」「原理图审计 & board_pins.h」及「常用工具」。",
          "warn"
        );
        ui.setActions({
          showSettings: true,
          showBackHome: true,
          customButtons: [{ label: "复制启动命令", onClick: () => copyText(ENGINE_START_CMD, "已复制引擎启动命令") }],
        });
        return;
      }

      if (fallbackIntentId === "engine_deep_audit") {
        await runEngineDeepAudit(ui);
        return;
      }
      if (fallbackIntentId === "engine_pcb_pipeline") {
        await runEnginePcbPipeline(ui);
        return;
      }

      await runEnginePrompt(text, fallbackIntentId, ui);
    } catch (err) {
      const msg = formatLlmNetError(err, copilotCfg.mode);
      ui.setMarkdown(msg, "err");
      ui.setActions({ showRetry: true, showSettings: true, showBackHome: true });
    } finally {
      setRunningState(false);
      await refreshBoardCtxBar();
    }
  }

  document.querySelectorAll("[data-engine-mode]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mode = btn.dataset.engineMode || "free";
      syncEngineModeUi(mode);
      if (isEngineConnected() && engineProjectId) {
        try { await engineRequest("/api/plugin/engine/mode", "POST", { project_id: engineProjectId, mode }); } catch (_e) {}
      }
      toast("已切换为" + (mode === "free" ? "自由协驾" : "严审把关") + "模式");
    });
  });

  if (el("btnPullStudioProj")) {
    el("btnPullStudioProj").addEventListener("click", pullLatestStudioProjectToEasyEda);
  }
  document.querySelectorAll(".intent-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      const intentId = btn.dataset.intent;
      if (intentId && INTENT_PROMPTS[intentId]) runUserPrompt(INTENT_PROMPTS[intentId], intentId);
    });
  });

  el("btnSendChat").addEventListener("click", () => {
    const val = el("chatInput").value.trim();
    if (!val) return;
    el("chatInput").value = "";
    runUserPrompt(val, null);
  });
  el("chatInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      const val = el("chatInput").value.trim();
      if (!val) return;
      el("chatInput").value = "";
      runUserPrompt(val, null);
    }
  });
  el("btnStopRun").addEventListener("click", async () => {
    stopRequested = true;
    if (isEngineConnected() && engineProjectId) {
      try { await engineRequest("/api/plugin/engine/cancel", "POST", { project_id: engineProjectId }); } catch (_e) {}
    }
    toast("正在停止当前引擎任务...");
  });

  // -------------------------------------------------------------------------
  // Panel 2: Practical 4-in-1 Tools + Apple-Health Circular Score Ring
  // -------------------------------------------------------------------------
  const RING_CIRC = 2 * Math.PI * 20; // 125.66

  function renderToolsAuditUi(st) {
    const radar = el("toolRadarWrap");
    const ring = el("toolRingProgress");
    const ringTxt = el("toolRingText");
    if (!st) {
      el("toolScore").textContent = "-";
      el("toolSavings").textContent = "-";
      el("toolIssues").textContent = "-";
      if (ring) { ring.setAttribute("stroke-dashoffset", RING_CIRC.toFixed(2)); ring.setAttribute("stroke", "#CBD5E1"); }
      if (ringTxt) { ringTxt.textContent = "-"; ringTxt.style.color = "var(--aef-ink-3)"; }
      if (radar) radar.innerHTML = Core.renderHealthRadarSvg(null);
      return;
    }
    const score = Math.max(0, Math.min(100, Number(st.health.score) || 0));
    const colorHex = score >= 85 ? "#059669" : (score >= 65 ? "#D97706" : "#DC2626");
    const cls = score >= 85 ? "pass" : (score >= 65 ? "warn" : "err");
    if (ring) {
      ring.setAttribute("stroke", colorHex);
      ring.setAttribute("stroke-dashoffset", (RING_CIRC * (1 - score / 100)).toFixed(2));
    }
    if (ringTxt) { ringTxt.textContent = String(score); ringTxt.style.color = colorHex; }
    el("toolScore").textContent = st.health.grade;
    el("toolScore").className = "kpi-val " + cls;
    el("toolSavings").textContent = "¥" + st.health.savings.totalRmb;
    el("toolIssues").textContent = String(st.drcCount + st.paidVias.length + st.upsideDownSilks.length);
    if (radar) radar.innerHTML = Core.renderHealthRadarSvg(st.health);

    const list = el("toolFindingsList");
    if (!st.findings.length) {
      list.innerHTML = '<div class="finding-row"><span><span class="sev-tag sev-pass">PASS</span>未发现 DRC / 收费微孔 / 倒置丝印问题。</span></div>';
    } else {
      list.innerHTML = st.findings.map((f, idx) => {
        const tagCls = f.sev === "ERROR" ? "sev-error" : (f.sev === "WARN" ? "sev-warn" : "sev-pass");
        const canLoc = Number.isFinite(Number(f.x)) && Number.isFinite(Number(f.y));
        return '<div class="finding-row"><span><span class="sev-tag ' + tagCls + '">' + esc(f.dim) + "</span>" + esc(f.target + " · " + f.msg) + "</span>" +
          (canLoc ? '<button class="mini-btn" type="button" data-loc-idx="' + idx + '">定位</button>' : "") + "</div>";
      }).join("");
      list.querySelectorAll("[data-loc-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const f = st.findings[Number(btn.dataset.locIdx)];
          if (f && EDA && EDA.pcb_Document) EDA.pcb_Document.navigateToCoordinates(Number(f.x), Number(f.y));
        });
      });
    }
  }
  renderToolsAuditUi(null);

  el("btnToolAudit").addEventListener("click", async () => {
    const n = el("toolAuditNotice");
    n.className = "notice"; n.textContent = "正在体检当前 PCB..."; n.classList.remove("hidden");
    const res = await runFullPcbAudit(true);
    if (!res.ok) { n.className = "notice warn"; n.textContent = res.message || "请先打开 PCB 文档。"; return; }
    n.className = "notice " + (res.drc_errors ? "warn" : "ok");
    n.textContent = "体检完成：评分 " + res.health_score + " (" + res.grade + ")，DRC 报错 " + res.drc_errors + " 项，收费孔 " + res.paid_vias + " 个，倒置丝印 " + res.upside_down_silks + " 处。";
    await refreshBoardCtxBar();
  });

  el("btnToolFixSafe").addEventListener("click", async () => {
    const n = el("toolAuditNotice");
    const entry = await beginTxn("一键修收费孔与丝印");
    const res = await applySafeFixActionList(["fix_microvias", "fix_silkscreen"], null, entry);
    await commitTxn(entry);
    n.classList.remove("hidden");
    if (!res.ok) { n.className = "notice warn"; n.textContent = res.message; return; }
    n.className = "notice ok"; n.textContent = res.results.map((r) => r.detail).join("；");
  });

  el("btnToolExportHtml").addEventListener("click", async () => {
    if (!lastAuditState) { toast("请先点击「一键体检」"); return; }
    const html = Core.generateHealthReportHtml({
      docName: lastAuditState.docName, health: lastAuditState.health,
      boardSummary: { outline: lastAuditState.outlineMm, layers: lastAuditState.layers, components: lastAuditState.componentCount },
      findings: lastAuditState.findings,
    });
    await saveTextFile(html, (lastAuditState.docName || "board") + "_health_report.html", "text/html;charset=utf-8");
  });

  el("btnToolClearMark").addEventListener("click", async () => {
    if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
      await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers()).catch(() => undefined);
    }
    toast("已清除画布标红");
  });

  // Card 2: Impedance quick calc & rule injection
  const stackupSelect = el("stackupSelect");
  (CATALOG.stackups || []).forEach((st) => {
    const opt = document.createElement("option");
    opt.value = st.stackup; opt.textContent = st.stackup + " (" + st.layers + "L)";
    stackupSelect.appendChild(opt);
  });
  let simMode = "cpwg";
  function currentStackup() { return (CATALOG.stackups || []).find((x) => x.stackup === stackupSelect.value) || (CATALOG.stackups || [])[0] || {}; }
  function renderImpCard(resetSlider) {
    const st = currentStackup();
    if (!st.stackup) return;
    const ref = st.rf_50ohm_cpwg_12mil_gap || {};
    const hMil = Number(ref.prepreg_h_mil) || 8.28;
    const er = Number(ref.er) || 4.4;
    const cuOz = String(st.stackup || "").includes("2OZ") ? 2.0 : 1.0;
    let optW = Number(ref.solved_width_mil || 13.1), gapMil = 12.0, targetZ = 50;
    if (simMode === "diff90") { optW = Number((st.usb_90ohm_diff_7mil_space && st.usb_90ohm_diff_7mil_space.solved_width_mil) || 11.9); gapMil = 7.0; targetZ = 90; }
    else if (simMode === "diff100") { optW = Number((st.eth_can_100ohm_diff_8mil_space && st.eth_can_100ohm_diff_8mil_space.solved_width_mil) || 9.8); gapMil = 8.0; targetZ = 100; }
    const sl = el("simWidthSlider");
    if (resetSlider) { sl.max = String(Math.max(40, Math.ceil(optW * 1.8))); sl.value = String(Math.max(3.5, optW)); }
    const wMil = Number(sl.value) || optW;
    const zVal = simMode === "cpwg" ? Core.calcCpwgZ0(wMil, gapMil, hMil, er, cuOz).z0 : Core.calcDiffMicrostripZdiff(wMil, gapMil, hMil, er, cuOz).zDiff;
    el("simWidthVal").textContent = wMil.toFixed(1) + " mil";
    el("impWidthMil").textContent = wMil.toFixed(2) + " mil";
    el("impWidthMeta").textContent = (wMil * 0.0254).toFixed(3) + " mm · " + zVal.toFixed(1) + " Ω";
    el("stackupSvgWrap").innerHTML = Core.renderStackupCrossSectionSvg(st, { mode: simMode, widthMil: wMil, gapMil, cuOz, computedZ: zVal, targetZ });
  }
  document.querySelectorAll("#impModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#impModeGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      simMode = btn.dataset.simMode || "cpwg"; renderImpCard(true);
    });
  });
  stackupSelect.addEventListener("change", () => renderImpCard(true));
  el("simWidthSlider").addEventListener("input", () => renderImpCard(false));
  renderImpCard(true);

  el("btnInjectRules").addEventListener("click", async () => {
    const n = el("impNotice");
    const res = await injectImpedanceRulesForStackup(stackupSelect.value);
    n.classList.remove("hidden"); n.className = "notice " + (res.ok ? "ok" : "warn"); n.textContent = res.message;
  });

  async function runQuickCraft(actionId, label) {
    const n = el("craftNotice");
    n.classList.remove("hidden"); n.className = "notice"; n.textContent = "正在执行" + label + "...";
    const entry = await beginTxn(label);
    const res = await applySafeFixActionList([actionId], stackupSelect.value, entry);
    await commitTxn(entry);
    if (!res.ok) { n.className = "notice warn"; n.textContent = res.message; return; }
    n.className = "notice ok"; n.textContent = (res.results && res.results[0] && res.results[0].detail) || "执行完成";
  }
  el("btnQuickStitch").addEventListener("click", () => runQuickCraft("add_stitch_vias", "生成缝合地孔"));
  el("btnQuickKeepout").addEventListener("click", () => runQuickCraft("add_keepout", "晶振电感禁铺区"));
  el("btnQuickHeaderSilk").addEventListener("click", () => runQuickCraft("label_header_pins", "排针语义丝印"));

  el("btnToolScanSch").addEventListener("click", async () => {
    const n = el("schNotice");
    n.classList.remove("hidden"); n.className = "notice"; n.textContent = "正在扫描当前原理图网表...";
    const res = await scanSchematicAndBuildPins(true);
    if (!res.ok) { n.className = "notice warn"; n.textContent = res.message; return; }
    n.className = "notice ok";
    n.textContent = "扫描完成：单端网 " + res.single_pin_nets.length + " 个，拼写疑点 " + res.typo_warnings.length + " 处，生成宏 " + res.pin_macro_count + " 条。";
  });
  el("btnCopyPins").addEventListener("click", () => { if (lastPinsHeader) copyText(lastPinsHeader, "已复制 board_pins.h"); });
  el("btnExportPins").addEventListener("click", () => { if (lastPinsHeader) saveTextFile(lastPinsHeader, "board_pins.h", "text/x-c;charset=utf-8"); });

  // -------------------------------------------------------------------------
  // Settings Modal
  // -------------------------------------------------------------------------
  const modal = el("settingsModal");
  const cfgPreset = el("cfgPreset");
  (Core.LLM_PRESETS || []).forEach((p) => {
    const opt = document.createElement("option"); opt.value = p.id; opt.textContent = p.label; cfgPreset.appendChild(opt);
  });
  let editingMode = "direct";

  function syncSettingsModeUi(mode) {
    editingMode = mode === "proxy" ? "proxy" : "direct";
    document.querySelectorAll(".mode-opt").forEach((b) => b.classList.toggle("active", b.dataset.connMode === editingMode));
    el("directFields").classList.toggle("hidden", editingMode !== "direct");
    el("proxyFields").classList.toggle("hidden", editingMode !== "proxy");
    el("btnSwitchToProxy").style.display = "none";
  }

  async function loadStudioProfilesIntoSelect(studioUrl, studioToken) {
    const sel = el("cfgStudioProfileSelect");
    if (!sel) return;
    const chk = Core.validateLoopbackStudioUrl(studioUrl || copilotCfg.studioUrl);
    const tok = String(studioToken || copilotCfg.studioToken || "").trim();
    if (!chk.ok || !tok) {
      sel.innerHTML = '<option value="">填写地址与令牌后自动加载...</option>';
      return;
    }
    try {
      const res = await httpJsonRequest(chk.url + "/api/plugin/profiles", "GET", null, { "X-AEF-Token": tok });
      const profs = (res.ok && res.json && Array.isArray(res.json.profiles)) ? res.json.profiles : [];
      if (!profs.length) {
        sel.innerHTML = '<option value="">Studio 暂无可用模型档位</option>';
        return;
      }
      const activeId = String((res.json && res.json.architect_profile_id) || proxyActiveProfileId || profs[0].id || "");
      proxyActiveProfileId = activeId;
      sel.innerHTML = profs.map((p) => {
        const pid = String(p.id || "");
        const lbl = Core.formatProfileOptionLabel(p);
        return '<option value="' + esc(pid) + '"' + (pid === activeId ? " selected" : "") + ">" + esc(lbl) + "</option>";
      }).join("");
    } catch (_e) {
      sel.innerHTML = '<option value="">无法读取 Studio 档位列表</option>';
    }
  }

  function openSettingsModal() {
    syncSettingsModeUi(copilotCfg.mode);
    cfgPreset.value = copilotCfg.preset || "deepseek";
    el("cfgBaseUrl").value = copilotCfg.baseUrl || "";
    el("cfgApiKey").value = copilotCfg.apiKey || "";
    el("cfgModel").value = copilotCfg.model || "";
    el("cfgStudioUrl").value = copilotCfg.studioUrl || "http://127.0.0.1:18432";
    el("cfgStudioToken").value = copilotCfg.studioToken || "";
    el("cfgUseStudioProfile").checked = copilotCfg.useStudioProfile !== false;
    el("proxyOverrideFields").classList.toggle("hidden", el("cfgUseStudioProfile").checked);
    if (el("studioProfileSelectWrap")) {
      el("studioProfileSelectWrap").classList.toggle("hidden", !el("cfgUseStudioProfile").checked);
    }
    el("cfgProxyBaseUrl").value = copilotCfg.proxyBaseUrl || "";
    el("cfgProxyApiKey").value = copilotCfg.proxyApiKey || "";
    el("cfgProxyModel").value = copilotCfg.proxyModel || "";
    el("settingsTestResult").classList.add("hidden");
    el("btnSwitchToProxy").style.display = "none";
    modal.classList.add("open");
    if (editingMode === "proxy") {
      loadStudioProfilesIntoSelect(el("cfgStudioUrl").value.trim(), el("cfgStudioToken").value.trim());
    }
  }
  function closeSettingsModal() { modal.classList.remove("open"); }
  function readModalConfigDraft() {
    return {
      mode: editingMode, preset: cfgPreset.value,
      baseUrl: el("cfgBaseUrl").value.trim(), apiKey: el("cfgApiKey").value.trim(), model: el("cfgModel").value.trim(),
      studioUrl: el("cfgStudioUrl").value.trim(), studioToken: el("cfgStudioToken").value.trim(),
      useStudioProfile: el("cfgUseStudioProfile").checked,
      proxyBaseUrl: el("cfgProxyBaseUrl").value.trim(), proxyApiKey: el("cfgProxyApiKey").value.trim(), proxyModel: el("cfgProxyModel").value.trim(),
    };
  }

  document.querySelectorAll(".mode-opt").forEach((b) => b.addEventListener("click", () => syncSettingsModeUi(b.dataset.connMode)));
  cfgPreset.addEventListener("change", () => {
    const p = (Core.LLM_PRESETS || []).find((x) => x.id === cfgPreset.value);
    if (p && p.id !== "custom") { el("cfgBaseUrl").value = p.baseUrl; el("cfgModel").value = p.model; }
  });
  el("cfgUseStudioProfile").addEventListener("change", () => {
    const useProf = el("cfgUseStudioProfile").checked;
    el("proxyOverrideFields").classList.toggle("hidden", useProf);
    if (el("studioProfileSelectWrap")) el("studioProfileSelectWrap").classList.toggle("hidden", !useProf);
  });
  el("btnModelSettings").addEventListener("click", openSettingsModal);
  el("btnCloseSettings").addEventListener("click", closeSettingsModal);
  if (el("btnCopyEngineCmd")) {
    el("btnCopyEngineCmd").addEventListener("click", () => copyText(ENGINE_START_CMD, "已复制引擎启动命令"));
  }
  modal.addEventListener("click", (ev) => { if (ev.target === modal) closeSettingsModal(); });
  el("btnSwitchToProxy").addEventListener("click", () => { syncSettingsModeUi("proxy"); el("settingsTestResult").classList.add("hidden"); });

  el("btnTestConn").addEventListener("click", async () => {
    const box = el("settingsTestResult");
    const btnSwitch = el("btnSwitchToProxy");
    btnSwitch.style.display = "none";
    box.classList.remove("hidden"); box.className = "notice"; box.textContent = "正在测试连接...";
    const prev = Object.assign({}, copilotCfg);
    copilotCfg = readModalConfigDraft();
    try {
      if (copilotCfg.mode === "proxy") {
        const chk = Core.validateLoopbackStudioUrl(copilotCfg.studioUrl);
        if (!chk.ok) throw new Error(chk.error);
        const ping = await httpJsonRequest(chk.url + "/api/plugin/ping", "GET", null, { "X-AEF-Token": copilotCfg.studioToken });
        if (!ping.ok) throw new Error("本机 Studio 校验失败 (" + ping.status + ")");
        if (ping.json && ping.json.active_model) proxyActiveModel = String(ping.json.active_model);
        if (ping.json && ping.json.active_profile_id) proxyActiveProfileId = String(ping.json.active_profile_id);
        await loadStudioProfilesIntoSelect(chk.url, copilotCfg.studioToken);
        box.className = "notice ok";
        box.textContent = "本机代理测试通过（Studio v" + ((ping.json && ping.json.studio_version) || "4.0") + (proxyActiveModel ? (" · " + proxyActiveModel) : "") + "）。";
      } else {
        const resp = await callCopilotLlm([{ role: "user", content: "Reply OK" }], []);
        const parsed = Core.parseLlmResponse(resp);
        box.className = "notice ok";
        box.textContent = "直连模型测试通过：" + (parsed.content || "OK").slice(0, 60);
      }
    } catch (err) {
      const msg = formatLlmNetError(err, copilotCfg.mode);
      box.className = "notice err"; box.textContent = msg;
      if (copilotCfg.mode === "direct" && /CORS|跨域/i.test(msg)) btnSwitch.style.display = "inline-flex";
    } finally {
      copilotCfg = prev;
    }
  });

  el("btnSaveSettings").addEventListener("click", async () => {
    const draft = readModalConfigDraft();
    const sel = el("cfgStudioProfileSelect");
    const chosenPid = sel && sel.value ? String(sel.value).trim() : "";
    if (draft.mode === "proxy" && draft.useStudioProfile && chosenPid) {
      const chk = Core.validateLoopbackStudioUrl(draft.studioUrl);
      if (chk.ok && draft.studioToken) {
        try {
          const sw = await httpJsonRequest(
            chk.url + "/api/plugin/profiles/select",
            "POST",
            { profile_id: chosenPid, role: "both" },
            { "X-AEF-Token": draft.studioToken }
          );
          if (sw.ok && sw.json && sw.json.ok) {
            proxyActiveProfileId = String(sw.json.active_profile_id || chosenPid);
            proxyActiveModel = String(sw.json.active_model || proxyActiveModel);
          }
        } catch (_e) {}
      }
    }
    await saveConfig(draft);
    closeSettingsModal();
    toast("模型连接设置已保存");
  });

  // Boot
  loadConfig().then(async () => {
    renderHistoryPanel();
    await refreshBoardCtxBar();
    if (copilotCfg.mode === "proxy" && copilotCfg.studioUrl && copilotCfg.studioToken) {
      const chk = Core.validateLoopbackStudioUrl(copilotCfg.studioUrl);
      if (chk.ok) {
        httpJsonRequest(chk.url + "/api/plugin/ping", "GET", null, { "X-AEF-Token": copilotCfg.studioToken })
          .then((ping) => {
            if (ping.ok && ping.json && ping.json.active_model) {
              proxyActiveModel = String(ping.json.active_model);
              updateModelBadge();
            }
          })
          .catch(() => undefined);
      }
    }
  });
})();
