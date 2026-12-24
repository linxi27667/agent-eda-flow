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
    mode: "direct", // "direct" | "proxy"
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

  const SYSTEM_PROMPT = [
    "你是 AgentEDA-Flow，嵌在嘉立创 EDA 专业版内的资深硬件副驾（Author: Jeason Liu / @linxi27667）。",
    "你可以通过工具直接读取、布局、扇出、布线、检查和修复当前激活的 PCB 或原理图。",
    "工作准则：",
    "1. 动手改画布前，先调用 get_board_overview 了解当前文档、板框尺寸(mil)、器件数与飞线数。",
    "2. 若当前未打开 PCB/原理图或无器件，诚实告知用户先打开工程文档，绝不要编造完成结果。",
    "3. 布局优先用 auto_place_by_modules 或 move_components，所有器件必须留在板框内。",
    "4. 短线/电源直连可用 route_traces；大批量信号网布线优先 run_fanout + run_native_autoroute。",
    "5. 修改后尽可能调用 run_drc_and_dfm_audit 复检并简洁汇报（提及位号便于点击定位）。",
  ].join("\n");

  const INTENT_PROMPTS = {
    modular_layout: "请先查看当前 PCB 板况，然后按功能模块化整理布局（接口贴板边、主控居中、电源聚拢、去耦贴脚），改完做一次 DRC 复检并汇报结果。",
    decouple_crystal: "请先查看当前 PCB 板况，然后把去耦电容和晶振自动贴紧对应芯片的电源/时钟引脚，改完复检并汇报移动了哪些器件。",
    fanout_route: "请先查看当前 PCB 板况和未布飞线，识别主控芯片后做免费孔自动扇出，再调用原生自动布线引擎布通网络（忽略 GND 留给铺铜），最后跑 DRC 汇报布通率。",
    audit_and_fix: "请对当前 PCB 做完整 DRC 与 DFM/省费体检，检查收费微孔(<0.30mm)、倒置丝印和板框尺寸；如果有安全可修项，直接修复并汇报前后对比。",
    sch_pins: "请扫描当前原理图网表，检查单端悬空网和网名拼写相似错误，并生成 C11 board_pins.h 引脚定义。",
  };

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

  function updateModelBadge() {
    const dot = el("modelDot");
    const lbl = el("modelBtnLabel");
    if (!dot || !lbl) return;
    if (copilotCfg.mode === "proxy") {
      const ok = Boolean(copilotCfg.studioUrl && copilotCfg.studioToken);
      dot.classList.toggle("ready", ok);
      lbl.textContent = ok ? "本机代理" : "配置代理";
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
    el("verPill").textContent = "AgentEDA v" + String(CATALOG.version || "4.0").split(".").slice(0, 2).join(".") + " · 实时画布副驾";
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
    const rawName = String((info && (info.name || info.title)) || "").trim();
    const rawType = String((info && (info.documentType || info.type)) || "").toUpperCase();
    const isStartOrEmptyName = !rawName || /开始页|start\s*page|home|未打开/i.test(rawName);

    let pcbComps = 0;
    let pcbLines = 0;
    let ratCount = 0;
    let schComps = 0;

    let looksPcb = rawType.includes("PCB");
    let looksSch = rawType.includes("SCH");

    if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
      try {
        const cs = await EDA.pcb_PrimitiveComponent.getAll();
        if (Array.isArray(cs)) pcbComps = cs.length;
      } catch (_e) {}
    }
    if (EDA.pcb_PrimitivePolyline && typeof EDA.pcb_PrimitivePolyline.getAll === "function") {
      try {
        const pls = await EDA.pcb_PrimitivePolyline.getAll(undefined, 11);
        if (Array.isArray(pls)) pcbLines = pls.length;
      } catch (_e) {}
    }
    if (EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.getAll === "function") {
      try {
        const sc = await EDA.sch_PrimitiveComponent.getAll();
        if (Array.isArray(sc)) schComps = sc.length;
      } catch (_e) {}
    }

    let kind = "none";
    if (!isStartOrEmptyName && looksPcb) kind = "pcb";
    else if (!isStartOrEmptyName && looksSch) kind = "sch";
    else if (pcbComps > 0 || pcbLines > 0) kind = "pcb";
    else if (schComps > 0) kind = "sch";
    else kind = "none";

    if (kind === "pcb" && EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
      try {
        const rl = await EDA.pcb_Document.getRatlines({ pageSize: 1 });
        ratCount = Number(rl && rl.total) || (rl && Array.isArray(rl.data) ? rl.data.length : 0);
      } catch (_e) {}
    }

    lastDocState = {
      hasHost: true,
      kind,
      docName: kind === "none" ? "" : (rawName || (kind === "pcb" ? "PCB" : "原理图")),
      compCount: kind === "pcb" ? pcbComps : (kind === "sch" ? schComps : 0),
      ratCount,
      hasGeometry: pcbComps > 0 || pcbLines > 0 || schComps > 0,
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
      modifiedRefs: [],
      describe() {
        const parts = [];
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
          this.createdStringIds.length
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
          const exPts = existing.map((v) => ({ x: Number(safeGet(v, "getState_X", "x", 0)), y: Number(safeGet(v, "getState_Y", "y", 0)) }));
          const plan = Core.planGndStitchVias(
            bbox, { pads: [], vias: exPts },
            { pitchMil: 200, edgeInsetMil: 65, viaHoleMil: 12.1, viaDiamMil: 20.5, clearanceMil: 24, maxVias: 80 }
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
        results.push({ action: act, ok: true, detail: "已在板框四周生成 GND 缝合地孔 " + created + " 个 (12/20mil)" });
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
  // Native Tool Executor (13 Tools, All Guarded)
  // -------------------------------------------------------------------------
  let activeJobId = null;
  let stopRequested = false;

  async function waitAutoJob(jobId, onProgress) {
    activeJobId = jobId;
    const deadline = Date.now() + 90000;
    try {
      while (Date.now() < deadline && !stopRequested) {
        await new Promise((r) => setTimeout(r, 850));
        if (!EDA || !EDA.pcb_Document || typeof EDA.pcb_Document.getAutoJobStatus !== "function") break;
        const st = await EDA.pcb_Document.getAutoJobStatus(jobId);
        let snap = null;
        try { if (typeof EDA.pcb_Document.getAutoJobLog === "function") snap = await EDA.pcb_Document.getAutoJobLog(jobId); } catch (_e) {}
        if (onProgress && snap && snap.progress) {
          const pct = Math.round((Number(snap.progress.progress) || 0) * 100);
          const rb = snap.progress.routabitity != null ? (" · 布通率 " + Math.round(Number(snap.progress.routabitity) * 100) + "%") : "";
          onProgress(pct + "%" + rb);
        }
        const statusStr = String((st && (st.status || st.state)) || "").toLowerCase();
        if (["done", "finished", "completed", "success", "failed", "error", "cancelled", "canceled"].includes(statusStr)) {
          return { status: statusStr, snapshot: snap };
        }
      }
      if (stopRequested && EDA && EDA.pcb_Document && typeof EDA.pcb_Document.cancelAutoJob === "function") {
        await Promise.resolve(EDA.pcb_Document.cancelAutoJob(jobId)).catch(() => undefined);
        return { status: "cancelled", snapshot: null };
      }
      return { status: "timeout", snapshot: null };
    } finally {
      activeJobId = null;
    }
  }

  async function applyComponentMoves(moves, unit, undoEntry) {
    const scale = unit === "mm" ? (1 / 0.0254) : 1;
    const rawComps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
    const byDes = new Map();
    rawComps.forEach((c) => {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
      if (des) byDes.set(des, c);
    });
    let moved = 0;
    const errors = [];
    for (const m of moves || []) {
      const des = String(m.designator || "").trim().toUpperCase();
      const target = byDes.get(des);
      if (!target) { errors.push("未找到 " + des); continue; }
      const prev = serializeComp(target);
      const nextProps = { x: Math.round(Number(m.x) * scale * 10) / 10, y: Math.round(Number(m.y) * scale * 10) / 10 };
      if (Number.isFinite(Number(m.rotation))) nextProps.rotation = Core.normAngle360(Number(m.rotation));
      if (Number(m.layer) === 1 || Number(m.layer) === 2) nextProps.layer = Number(m.layer);
      try {
        await EDA.pcb_PrimitiveComponent.modify(prev.pid, nextProps);
        if (undoEntry) {
          undoEntry.compMoves.push({ pid: prev.pid, x: prev.x, y: prev.y, rotation: prev.rotation, layer: prev.layer });
          undoEntry.modifiedRefs.push(prev.designator);
        }
        moved += 1;
      } catch (err) {
        errors.push(des + ": " + ((err && err.message) || String(err)));
      }
    }
    return { moved, errors: errors.slice(0, 10) };
  }

  async function executeCopilotTool(name, args, undoEntry, onProgress) {
    const a = args && typeof args === "object" ? args : {};
    if (!EDA && name !== "highlight_and_locate") {
      return { ok: false, code: "NO_HOST", error: "当前未接入 EasyEDA Pro 画布，请在嘉立创 EDA 专业版内打开插件。" };
    }

    if (name === "get_board_overview") {
      const st = await detectActiveDocState();
      if (st.kind === "none") {
        return { ok: false, code: "NO_ACTIVE_DOC", error: "当前未打开 PCB 或原理图文档（停留在开始页）。请先打开工程后再试。" };
      }
      if (st.kind === "sch") {
        return { ok: true, doc: st.docName, document_type: "SCH", component_count: st.compCount };
      }
      const { bbox, comps } = await readPcbOutlineAndComps();
      let layers = 2;
      let netCount = 0;
      try { layers = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 2; } catch (_e) {}
      try { netCount = ((await (EDA.pcb_Net.getAllNetsName ? EDA.pcb_Net.getAllNetsName() : EDA.pcb_Net.getAllNetName())) || []).length; } catch (_e) {}
      return {
        ok: true, doc: st.docName, document_type: "PCB", copper_layers: layers,
        component_count: comps.length, net_count: netCount, unrouted_ratlines: st.ratCount,
        bbox_mil: bbox ? {
          minX: Math.round(bbox.minX), maxX: Math.round(bbox.maxX),
          minY: Math.round(bbox.minY), maxY: Math.round(bbox.maxY),
          width_mm: Math.round((bbox.maxX - bbox.minX) * 0.254) / 10,
          height_mm: Math.round((bbox.maxY - bbox.minY) * 0.254) / 10,
        } : null,
      };
    }

    if (name === "inspect_schematic_and_export_pins") {
      return await scanSchematicAndBuildPins(a.export_header !== false);
    }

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

    // All remaining tools require an active PCB with components
    const guard = await requireActivePcb(false);
    if (!guard.ok) return guard;

    if (name === "list_components") {
      const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
      let rows = comps.map(serializeComp);
      if (Array.isArray(a.designators) && a.designators.length) {
        const set = new Set(a.designators.map((d) => String(d).toUpperCase()));
        rows = rows.filter((r) => set.has(r.designator.toUpperCase()));
      }
      if (a.query) {
        const q = String(a.query).toLowerCase();
        rows = rows.filter((r) => (r.designator + " " + r.name + " " + r.footprint).toLowerCase().includes(q));
      }
      if (a.layer === "top") rows = rows.filter((r) => r.layer === 1);
      if (a.layer === "bottom") rows = rows.filter((r) => r.layer === 2);
      return { ok: true, total: rows.length, components: rows.slice(0, Math.max(1, Math.min(200, Number(a.limit) || 60))) };
    }

    if (name === "get_component_pins") {
      const set = new Set((a.designators || []).map((d) => String(d).toUpperCase()));
      const comps = ((await EDA.pcb_PrimitiveComponent.getAll()) || []).filter((c) => set.has(String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase()));
      return { ok: true, pins: await readPinsMapForComps(comps, 40) };
    }

    if (name === "list_unrouted_ratlines") {
      const limit = Math.max(1, Math.min(200, Number(a.limit) || 80));
      const rl = await EDA.pcb_Document.getRatlines({ pageSize: limit });
      let rows = (rl && Array.isArray(rl.data)) ? rl.data : [];
      if (a.net) rows = rows.filter((r) => String(r.net || "").toUpperCase() === String(a.net).toUpperCase());
      return {
        ok: true, total: Number(rl && rl.total) || rows.length,
        ratlines: rows.slice(0, limit).map((r) => ({ net: r.net, x1: Math.round(Number(r.start && r.start.x) || 0), y1: Math.round(Number(r.start && r.start.y) || 0), x2: Math.round(Number(r.end && r.end.x) || 0), y2: Math.round(Number(r.end && r.end.y) || 0), length_mil: Math.round(Number(r.length) || 0) })),
      };
    }

    if (name === "move_components") {
      const res = await applyComponentMoves(a.moves || [], a.unit || "mil", undoEntry);
      return { ok: res.moved > 0 || !res.errors.length, ...res };
    }

    if (name === "auto_place_by_modules") {
      const mode = String(a.mode || "modular_floorplan");
      if (mode === "native_auto_layout") {
        const job = await EDA.pcb_Document.startAutoLayout();
        if (job && job.jobId) {
          if (undoEntry) undoEntry.usesNativeUndo = true;
          const fin = await waitAutoJob(job.jobId, onProgress);
          return { ok: fin.status !== "failed" && fin.status !== "error", mode, status: fin.status };
        }
        return { ok: false, error: "未能启动原生自动布局任务" };
      }
      const { bbox, comps } = await readPcbOutlineAndComps();
      const sComps = comps.map(serializeComp);
      const pinsMap = await readPinsMapForComps(comps, 180);
      const plan = mode === "decouple_and_crystal"
        ? Core.planDecouplingPlacement({ components: sComps, pinsByDesignator: pinsMap, bbox })
        : Core.planModularFloorplan({ components: sComps, pinsByDesignator: pinsMap, bbox, marginMil: Number(a.margin_mil) || 120 });
      if (!plan.moves.length) return { ok: true, mode, moved: 0, note: "未识别出需调整的器件" };
      const res = await applyComponentMoves(plan.moves, "mil", undoEntry);
      try { if (EDA.pcb_Document.startCalculatingRatline) await EDA.pcb_Document.startCalculatingRatline(); } catch (_e) {}
      return { ok: true, mode, ...res, summary: plan.zoneSummary || null, sample_moves: plan.moves.slice(0, 8) };
    }

    if (name === "route_traces") {
      let drawn = 0;
      let viasAdded = 0;
      if (Array.isArray(a.segments)) {
        for (const s of a.segments.slice(0, 120)) {
          try {
            const line = await EDA.pcb_PrimitiveLine.create(String(s.net || ""), Number(s.layer) || 1, Number(s.x1), Number(s.y1), Number(s.x2), Number(s.y2), Number(s.width_mil) || 10);
            const pid = safeGet(line, "getState_PrimitiveId", "primitiveId", "");
            if (pid && undoEntry) undoEntry.createdLineIds.push(pid);
            drawn += 1;
          } catch (_e) {}
        }
      }
      if (Array.isArray(a.vias)) {
        for (const v of a.vias.slice(0, 80)) {
          try {
            const nv = await EDA.pcb_PrimitiveVia.create(String(v.net || ""), Number(v.x), Number(v.y), Number(v.hole_mil) || 12, Number(v.dia_mil) || 20);
            const pid = safeGet(nv, "getState_PrimitiveId", "primitiveId", "");
            if (pid && undoEntry) undoEntry.createdViaIds.push(pid);
            viasAdded += 1;
          } catch (_e) {}
        }
      }
      if (Array.isArray(a.connect_nets) && EDA.pcb_Document.getRatlines) {
        const rl = await EDA.pcb_Document.getRatlines({ pageSize: 200 });
        const rows = (rl && Array.isArray(rl.data)) ? rl.data : [];
        for (const reqNet of a.connect_nets) {
          const tn = String(reqNet.net || "").toUpperCase();
          for (const rat of rows.filter((r) => String(r.net || "").toUpperCase() === tn).slice(0, 20)) {
            for (const sg of Core.planManhattan45Route(rat.start, rat.end, { preferDiagFirst: true })) {
              try {
                const line = await EDA.pcb_PrimitiveLine.create(rat.net, Number(reqNet.layer) || 1, sg.x1, sg.y1, sg.x2, sg.y2, Number(reqNet.width_mil) || 10);
                const pid = safeGet(line, "getState_PrimitiveId", "primitiveId", "");
                if (pid && undoEntry) undoEntry.createdLineIds.push(pid);
                drawn += 1;
              } catch (_e) {}
            }
          }
        }
      }
      return { ok: true, lines_created: drawn, vias_created: viasAdded };
    }

    if (name === "run_native_autoroute") {
      const props = {
        cornerStyle: 0,
        existingPrimitiveMode: a.keep_existing === false ? "remove" : "keep",
        optimization: a.optimization === "faster" ? 0 : 1,
      };
      if (Array.isArray(a.nets) && a.nets.length) props.RoutingNets = a.nets;
      if (Array.isArray(a.ignore_nets) && a.ignore_nets.length) props.ignoreNets = a.ignore_nets;
      if (typeof EDA.pcb_Document.startAutoRouting === "function") {
        const job = await EDA.pcb_Document.startAutoRouting(props);
        if (job && job.jobId) {
          if (undoEntry) undoEntry.usesNativeUndo = true;
          const fin = await waitAutoJob(job.jobId, onProgress);
          const prog = fin.snapshot && fin.snapshot.progress;
          return { ok: fin.status !== "failed" && fin.status !== "error", status: fin.status, routability_pct: prog && prog.routabitity != null ? Math.round(Number(prog.routabitity) * 100) : null };
        }
      }
      const res = await EDA.pcb_Document.autoRouting(props);
      if (undoEntry && res && res.success) undoEntry.usesNativeUndo = true;
      return { ok: Boolean(res && res.success), total_nets: res && res.totalNetsCount, success_nets: res && res.successNetsCount, duration_ms: res && res.duration };
    }

    if (name === "run_fanout") {
      const targets = new Set((a.designators || []).map((d) => String(d).toUpperCase()));
      const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
      const ids = comps.filter((c) => targets.has(String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase())).map((c) => safeGet(c, "getState_PrimitiveId", "primitiveId", "")).filter(Boolean);
      if (!ids.length) return { ok: false, error: "未找到目标器件: " + Array.from(targets).join(", ") };
      const res = await EDA.pcb_Document.fanout({
        componentIds: ids, fanoutType: a.fanout_type || "Outward", operationType: "Add",
        via: { type: "Through", sizeType: "Custom", insideDiameter: Number(a.via_hole_mil) || 12, outsideDiameter: Number(a.via_dia_mil) || 20 },
      });
      if (res && res.accepted && undoEntry) undoEntry.usesNativeUndo = true;
      if (res && res.jobId) {
        const fin = await waitAutoJob(res.jobId, onProgress);
        return { ok: Boolean(res.accepted), status: fin.status, fanout_count: ids.length };
      }
      return { ok: Boolean(res && res.accepted), fanout_count: ids.length };
    }

    if (name === "run_drc_and_dfm_audit") return await runFullPcbAudit(a.include_bom !== false);
    if (name === "apply_safe_fixes") return await applySafeFixActionList(a.actions || [], a.stackup, undoEntry);

    return { ok: false, error: "未知工具: " + name };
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
    card.appendChild(traceDetails);
    card.appendChild(bodyDiv);
    card.appendChild(actionsDiv);
    row.appendChild(card);
    chatStream.appendChild(row);
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;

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
      setActions({ undoEntry, showRetry, showBackHome, showSettings }) {
        actionsDiv.innerHTML = "";
        let any = false;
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
          bs.textContent = "配置大模型 API";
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
    };
  }

  function setRunningState(running) {
    isRunning = running;
    el("btnSendChat").disabled = running;
    el("btnStopRun").classList.toggle("hidden", !running);
  }

  const WRITE_TOOLS = new Set(["move_components", "auto_place_by_modules", "route_traces", "run_native_autoroute", "run_fanout", "apply_safe_fixes"]);

  async function runLocalIntentFallback(intentId, ui) {
    const labelMap = {
      modular_layout: "按功能整理布局",
      decouple_crystal: "去耦电容与晶振贴脚",
      fanout_route: "自动扇出并布线",
      audit_and_fix: "一键查错并修收费项",
      sch_pins: "原理图检查与导出引脚表",
    };
    const undoEntry = await beginTxn(labelMap[intentId] || intentId);
    const hint = !isLlmConfigured() ? "\n\n> 提示：右上角「配置模型」填入 DeepSeek / 本机代理后，可直接说人话指定具体器件坐标与布线规则。" : "";

    try {
      if (intentId === "modular_layout") {
        const s1 = ui.addStep("检查当前 PCB 并按功能分区排布...");
        const res = await executeCopilotTool("auto_place_by_modules", { mode: "modular_floorplan" }, undoEntry);
        if (!res.ok) {
          s1.done(false, res.error || "未打开 PCB 文档");
          ui.setMarkdown("### 暂时无法执行布局\n" + (res.error || "请先在嘉立创 EDA 中打开包含器件的 PCB 文档。"), "warn");
          ui.setActions({ showRetry: true, showBackHome: true });
          return;
        }
        s1.done(true, "已整理布局，移动 " + (res.moved || 0) + " 颗器件");
        const s2 = ui.addStep("执行 DRC 复检...");
        const aud = await executeCopilotTool("run_drc_and_dfm_audit", {}, undoEntry);
        s2.done(aud.ok, aud.ok ? ("DRC 报错 " + aud.drc_errors + " 项 · 评分 " + aud.health_score) : (aud.message || "跳过"));
        await commitTxn(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "已完成模块化分区布局：移动 **" + (res.moved || 0) + "** 颗器件（接口贴边 / 主控居中 / 电源聚拢 / 去耦贴脚）。" +
          (aud.ok ? ("\n\n复检评分 **" + aud.health_score + "**，当前 DRC 报错 **" + aud.drc_errors + "** 项。") : "") + hint
        );
        ui.setActions({ undoEntry, showBackHome: true });
      } else if (intentId === "decouple_crystal") {
        const s1 = ui.addStep("分析芯片电源/时钟脚并贴放电容与晶振...");
        const res = await executeCopilotTool("auto_place_by_modules", { mode: "decouple_and_crystal" }, undoEntry);
        if (!res.ok) {
          s1.done(false, res.error || "未打开 PCB 文档");
          ui.setMarkdown("### 暂时无法执行贴脚\n" + (res.error || "请先在嘉立创 EDA 中打开 PCB 文档。"), "warn");
          ui.setActions({ showRetry: true, showBackHome: true });
          return;
        }
        s1.done(true, "已贴脚移动 " + (res.moved || 0) + " 颗器件");
        await commitTxn(undoEntry);
        ui.collapseTrace();
        const names = (res.sample_moves || []).map((m) => m.designator).join(", ");
        ui.setMarkdown("已处理 **" + (res.moved || 0) + "** 颗去耦电容/晶振" + (names ? ("（如 " + names + "）") : "") + "，可点击位号定位或一键撤回。" + hint);
        ui.setActions({ undoEntry, showBackHome: true });
      } else if (intentId === "fanout_route") {
        const s0 = ui.addStep("检查当前 PCB 与未布飞线...");
        const ov = await executeCopilotTool("get_board_overview", {}, undoEntry);
        if (!ov.ok || ov.document_type !== "PCB") {
          const msg = ov.error || "请先打开包含器件的 PCB 文档。";
          s0.done(false, msg);
          ui.setMarkdown("### 暂时无法执行自动布线\n" + msg, "warn");
          ui.setActions({ showRetry: true, showBackHome: true });
          return;
        }
        s0.done(true, "检测到 " + ov.component_count + " 器件 · " + ov.unrouted_ratlines + " 条飞线");
        const compsRes = await executeCopilotTool("list_components", { query: "U", limit: 12 }, undoEntry);
        const uRefs = (compsRes.components || []).map((c) => c.designator).filter((d) => /^U\d+$/i.test(d)).slice(0, 3);
        let fanNote = "跳过扇出（未找到主控 U*）";
        if (uRefs.length) {
          const sf = ui.addStep("主控 " + uRefs.join(", ") + " 免费孔扇出...");
          const fr = await executeCopilotTool("run_fanout", { designators: uRefs, fanout_type: "Outward" }, undoEntry);
          sf.done(fr.ok, fr.ok ? ("扇出完成 (" + uRefs.join(",") + ")") : (fr.error || "跳过"));
          fanNote = fr.ok ? ("已扇出 " + uRefs.join(", ")) : (fr.error || "扇出跳过");
        }
        const sr = ui.addStep("启动嘉立创原生自动布线（忽略 GND）...");
        const rr = await executeCopilotTool("run_native_autoroute", { ignore_nets: ["GND"], keep_existing: true }, undoEntry, (p) => sr.update("原生自动布线 " + p));
        sr.done(rr.ok, rr.ok ? ("布线完成" + (rr.routability_pct != null ? (" · 布通率 " + rr.routability_pct + "%") : "")) : (rr.error || rr.status));
        const sd = ui.addStep("执行 DRC 复检...");
        const aud = await executeCopilotTool("run_drc_and_dfm_audit", {}, undoEntry);
        sd.done(aud.ok, aud.ok ? ("DRC 报错 " + aud.drc_errors + " 项") : "跳过");
        await commitTxn(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "扇出与原生自动布线已结束：\n- " + fanNote + "\n- 布线状态：**" + (rr.status || (rr.ok ? "完成" : "未启动")) + "**" +
          (rr.routability_pct != null ? ("，布通率 **" + rr.routability_pct + "%**") : "") +
          (aud.ok ? ("\n- 复检 DRC 报错：**" + aud.drc_errors + "** 项") : "") + hint,
          rr.ok ? null : "warn"
        );
        ui.setActions({ undoEntry, showBackHome: true });
      } else if (intentId === "audit_and_fix") {
        const s1 = ui.addStep("执行 DRC / 收费孔 / 倒置丝印 / BOM 体检...");
        const aud = await executeCopilotTool("run_drc_and_dfm_audit", { include_bom: true }, undoEntry);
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
          const fx = await executeCopilotTool("apply_safe_fixes", { actions: fixList }, undoEntry);
          fixDetail = (fx.results || []).map((r) => "- " + r.detail).join("\n");
          s2.done(true, "已安全修复 " + fixList.length + " 类项");
        }
        await commitTxn(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "### 体检结果：**" + aud.health_score + " 分 (" + aud.grade + ")**\n" +
          "- DRC 报错：**" + aud.drc_errors + "** 项\n" +
          "- 收费微孔：**" + aud.paid_vias + "** 个 · 倒置丝印：**" + aud.upside_down_silks + "** 处\n" +
          "- 可换基础库：**" + aud.ext_bom_kinds_savable + "** 种（预计省 **¥" + aud.savings_rmb + "**）\n\n" +
          fixDetail + hint
        );
        ui.setActions({ undoEntry, showBackHome: true });
      } else if (intentId === "sch_pins") {
        const s1 = ui.addStep("扫描原理图网表并生成 board_pins.h...");
        const res = await executeCopilotTool("inspect_schematic_and_export_pins", { export_header: true }, undoEntry);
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
          "\n- 已生成 **" + res.pin_macro_count + "** 条 `board_pins.h` 宏定义（可在「常用工具」页一键复制/导出）。" + hint
        );
        ui.setActions({ showBackHome: true });
      }
    } finally {
      await refreshBoardCtxBar();
    }
  }

  async function runUserPrompt(userText, fallbackIntentId) {
    const text = String(userText || "").trim();
    if (!text || isRunning) return;
    stopRequested = false;
    setRunningState(true);
    appendUserMessage(text);
    const ui = createAssistantCard(() => runUserPrompt(text, fallbackIntentId));

    try {
      if (!isLlmConfigured()) {
        if (fallbackIntentId) {
          await runLocalIntentFallback(fallbackIntentId, ui);
        } else {
          ui.setMarkdown(
            "还没有配置大模型 API，暂时无法自由理解自定义指令。\n\n> 提示：点击右上角「配置模型」填入 DeepSeek / 本机代理即可对话改板，或先点「返回主页」使用 5 张免配置快捷卡。"
          );
          ui.setActions({ showSettings: true, showBackHome: true });
        }
        return;
      }

      const allowWrite = el("chkAutoExec").checked;
      const availableTools = allowWrite
        ? Core.COPILOT_TOOLS
        : Core.COPILOT_TOOLS.filter((t) => !WRITE_TOOLS.has(t.function.name));

      chatHistory.push({ role: "user", content: text });
      if (chatHistory.length > 24) chatHistory = chatHistory.slice(-24);

      const messages = [{ role: "system", content: SYSTEM_PROMPT }].concat(chatHistory);
      const undoEntry = await beginTxn("AI 对话修改");
      let finalContent = "";

      for (let round = 0; round < 8; round += 1) {
        if (stopRequested) { finalContent = "已手动停止当前任务。"; break; }
        const rawResp = await callCopilotLlm(messages, availableTools);
        const parsed = Core.parseLlmResponse(rawResp);
        if (!parsed.toolCalls.length) {
          finalContent = parsed.content || "已完成处理。";
          chatHistory.push({ role: "assistant", content: finalContent });
          break;
        }
        messages.push({
          role: "assistant",
          content: parsed.content || null,
          tool_calls: parsed.toolCalls.map((tc) => ({
            id: tc.id, type: "function", function: { name: tc.name, arguments: JSON.stringify(tc.args || {}) },
          })),
        });
        for (const tc of parsed.toolCalls) {
          if (stopRequested) break;
          const step = ui.addStep("调用 " + tc.name + "...");
          let result;
          try {
            result = (!allowWrite && WRITE_TOOLS.has(tc.name))
              ? { ok: false, error: "当前已关闭「自动改画布」，仅允许只读分析。" }
              : await executeCopilotTool(tc.name, tc.args, undoEntry, (p) => step.update(tc.name + ": " + p));
          } catch (toolErr) {
            result = { ok: false, error: (toolErr && toolErr.message) || String(toolErr) };
          }
          const ok = result && result.ok !== false;
          const shortInfo = result.moved != null ? ("移动 " + result.moved + " 件")
            : (result.drc_errors != null ? ("DRC " + result.drc_errors + " 错")
              : (result.routability_pct != null ? ("布通率 " + result.routability_pct + "%")
                : (result.lines_created != null ? ("画线 " + result.lines_created + " 段")
                  : (ok ? "完成" : String(result.error || result.message || "需处理").slice(0, 56)))));
          step.done(ok, tc.name + " — " + shortInfo);
          messages.push({ role: "tool", tool_call_id: tc.id, content: JSON.stringify(result).slice(0, 6000) });
        }
      }

      await commitTxn(undoEntry);
      ui.collapseTrace();
      ui.setMarkdown(finalContent || "任务已完成，请查看画布结果与上方步骤记录。");
      ui.setActions({ undoEntry, showBackHome: true });
    } catch (err) {
      const msg = formatLlmNetError(err, copilotCfg.mode);
      ui.setMarkdown(msg, "err");
      ui.setActions({
        showRetry: true,
        showSettings: copilotCfg.mode === "direct" && /CORS|跨域|权限/i.test(msg),
        showBackHome: true,
      });
    } finally {
      setRunningState(false);
      await refreshBoardCtxBar();
    }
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
    if (activeJobId && EDA && EDA.pcb_Document && typeof EDA.pcb_Document.cancelAutoJob === "function") {
      try { await EDA.pcb_Document.cancelAutoJob(activeJobId); } catch (_e) {}
    }
    toast("正在停止当前任务...");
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
    el("cfgProxyBaseUrl").value = copilotCfg.proxyBaseUrl || "";
    el("cfgProxyApiKey").value = copilotCfg.proxyApiKey || "";
    el("cfgProxyModel").value = copilotCfg.proxyModel || "";
    el("settingsTestResult").classList.add("hidden");
    el("btnSwitchToProxy").style.display = "none";
    modal.classList.add("open");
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
  el("cfgUseStudioProfile").addEventListener("change", () => { el("proxyOverrideFields").classList.toggle("hidden", el("cfgUseStudioProfile").checked); });
  el("btnModelSettings").addEventListener("click", openSettingsModal);
  el("btnCloseSettings").addEventListener("click", closeSettingsModal);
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
        box.className = "notice ok";
        box.textContent = "本机代理测试通过（Studio v" + ((ping.json && ping.json.studio_version) || "4.0") + "）。";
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
    await saveConfig(readModalConfigDraft());
    closeSettingsModal();
    toast("模型连接设置已保存");
  });

  // Boot
  loadConfig().then(() => {
    renderHistoryPanel();
    refreshBoardCtxBar();
  });
})();
