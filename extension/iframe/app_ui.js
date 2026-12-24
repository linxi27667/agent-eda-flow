/* AgentEDA-Flow Floating Cursor-Style AI Copilot Controller (v4.0.0)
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
    "你是 AgentEDA-Flow，嵌在嘉立创 EDA 专业版右侧的资深硬件副驾（Author: Jeason Liu / @linxi27667）。",
    "你可以通过工具直接读取、布局、扇出、布线、检查和修复当前激活的 PCB 或原理图。",
    "工作准则：",
    "1. 动手改画布前，先调用 get_board_overview 了解当前文档、板框尺寸(mil)、器件数与飞线数。",
    "2. 布局优先用 auto_place_by_modules（modular_floorplan / decouple_and_crystal）或精确 move_components，所有器件必须留在板框内。",
    "3. 短线/电源直连可用 route_traces（支持 45° 倒角 connect_nets）；大批量信号网布线优先 run_fanout + run_native_autoroute，绝不要手编几十上百条长走线坐标。",
    "4. 修改后尽可能调用 run_drc_and_dfm_audit 复检并如实汇报前后变化（报错数、布通率、省费项）。",
    "5. 用简洁清晰的中文回复，提及位号（如 U1、C12、Y1）便于用户点击在画布直接定位。",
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
  // Config Storage (eda.sys_Storage + localStorage fallback)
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
  // Header & Tab Navigation
  // -------------------------------------------------------------------------
  el("verPill").textContent = "v" + String(CATALOG.version || "4.0").split(".").slice(0, 2).join(".");
  if (el("impCardSub")) {
    el("impCardSub").textContent = (CATALOG.stackupCount || (CATALOG.stackups || []).length) + " 套嘉立创真实叠层单源同步";
  }

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const panels = Array.from(document.querySelectorAll(".panel"));

  function switchTab(tabId) {
    const target = tabId === "tools" ? "tools" : "copilot";
    tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === target));
    panels.forEach((p) => p.classList.toggle("active", p.id === "panel-" + target));
  }

  tabBtns.forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

  const urlTab = new URLSearchParams(window.location.search).get("tab");
  if (urlTab === "tools" || urlTab === "copilot") {
    switchTab(urlTab);
  } else if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.getExtensionUserConfig === "function") {
    Promise.resolve(EDA.sys_Storage.getExtensionUserConfig("aef_initial_tab"))
      .then((saved) => {
        if (saved === "tools" || saved === "copilot") switchTab(saved);
      })
      .catch(() => undefined);
  }

  // -------------------------------------------------------------------------
  // EasyEDA Pro HTTP Helper (sys_ClientUrl bypasses iframe quirks when permitted)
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

    const payload = {
      model,
      messages,
      temperature: 0.2,
    };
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
  // Undo Stack & Atomic EasyEDA Command Groups
  // -------------------------------------------------------------------------
  const undoStack = [];

  function updateUndoButton() {
    const btn = el("btnUndoLast");
    if (!btn) return;
    btn.disabled = undoStack.length === 0;
    btn.textContent = undoStack.length ? ("撤回上步 (" + undoStack.length + ")") : "撤回上步";
  }

  function createUndoEntry(label) {
    return {
      label: label || "AI 操作",
      groupId: null,
      compMoves: [], // { pid, x, y, rotation, layer }
      viaEdits: [],  // { pid, holeDiameter, diameter }
      silkEdits: [], // { pid, x, y, rotation, mirror }
      createdLineIds: [],
      createdViaIds: [],
      createdRegionIds: [],
      createdStringIds: [],
      modifiedRefs: [],
      hasChanges() {
        return Boolean(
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
      if (undoStack.length > 20) undoStack.shift();
      updateUndoButton();
    }
  }

  async function revertUndoEntry(entry) {
    if (!entry || !EDA) return { ok: false, message: "无可撤回记录" };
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
            x: m.x,
            y: m.y,
            rotation: m.rotation,
            layer: m.layer,
          });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.modify === "function") {
        for (const v of entry.viaEdits) {
          await EDA.pcb_PrimitiveVia.modify(v.pid, {
            holeDiameter: v.holeDiameter,
            diameter: v.diameter,
          });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.modify === "function") {
        for (const s of entry.silkEdits) {
          await EDA.pcb_PrimitiveString.modify(s.pid, {
            x: s.x,
            y: s.y,
            rotation: s.rotation,
            mirror: s.mirror,
          });
          restored += 1;
        }
      }
      const idx = undoStack.indexOf(entry);
      if (idx >= 0) undoStack.splice(idx, 1);
      updateUndoButton();
      refreshBoardCtxBar();
      return { ok: true, restored };
    } catch (err) {
      return { ok: false, message: (err && err.message) || String(err) };
    }
  }

  el("btnUndoLast").addEventListener("click", async () => {
    if (!undoStack.length) return;
    const entry = undoStack[undoStack.length - 1];
    const r = await revertUndoEntry(entry);
    toast(r.ok ? ("已撤回「" + entry.label + "」，还原 " + r.restored + " 项") : ("撤回失败: " + r.message));
  });

  // -------------------------------------------------------------------------
  // EasyEDA Canvas Read & Locate Helpers
  // -------------------------------------------------------------------------
  async function getCurrentDocInfo() {
    if (!EDA) return null;
    try {
      if (EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.getCurrentDocumentInfo === "function") {
        return await EDA.dmt_SelectControl.getCurrentDocumentInfo();
      }
    } catch (_e) {}
    return null;
  }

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
    if (!EDA || !EDA.pcb_PrimitiveComponent || typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId !== "function") {
      return out;
    }
    const targets = rawComps.slice(0, limitCount || 180);
    const batch = 20;
    for (let i = 0; i < targets.length; i += batch) {
      const chunk = targets.slice(i, i + batch);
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
    const tryList = [
      { api: EDA.pcb_PrimitiveComponent, sel: EDA.pcb_SelectControl, name: "PCB" },
      { api: EDA.sch_PrimitiveComponent, sel: EDA.sch_SelectControl, name: "SCH" },
    ];
    for (const ctx of tryList) {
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
            if (Number.isFinite(cx) && Number.isFinite(cy)) {
              markers.push({ type: "circle", x: cx, y: cy, radius: 60 });
            }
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

  async function refreshBoardCtxBar() {
    const bar = el("boardCtxBar");
    if (!bar) return;
    if (!EDA) {
      bar.textContent = "独立浏览器预览模式（未接入 EasyEDA 宿主）";
      return;
    }
    try {
      const info = await getCurrentDocInfo();
      const docName = (info && (info.name || info.title)) || "未打开文档";
      const docType = String((info && (info.documentType || info.type)) || "").toUpperCase();
      let isPcb = docType.includes("PCB");
      let isSch = docType.includes("SCH");
      if (!isPcb && !isSch && EDA.pcb_PrimitiveComponent) {
        try {
          const test = await EDA.pcb_PrimitiveComponent.getAll();
          if (Array.isArray(test)) isPcb = true;
        } catch (_e) {}
      }
      if (isPcb) {
        let compCount = 0;
        let ratCount = "-";
        try {
          const cs = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
          compCount = cs.length;
        } catch (_e) {}
        try {
          if (EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
            const rl = await EDA.pcb_Document.getRatlines({ pageSize: 1 });
            if (rl && Number.isFinite(Number(rl.total))) ratCount = String(rl.total);
            else if (rl && Array.isArray(rl.data)) ratCount = String(rl.data.length);
          }
        } catch (_e) {}
        bar.textContent = "PCB · " + docName + " · " + compCount + "件 · " + ratCount + "飞线";
      } else if (isSch) {
        let compCount = 0;
        try {
          const cs = (await EDA.sch_PrimitiveComponent.getAll()) || [];
          compCount = cs.length;
        } catch (_e) {}
        bar.textContent = "原理图 · " + docName + " · " + compCount + "件";
      } else {
        bar.textContent = docName;
      }
    } catch (_e) {
      bar.textContent = "EasyEDA 宿主就绪（请打开 PCB 或原理图）";
    }
  }

  el("btnRefreshCtx").addEventListener("click", () => {
    refreshBoardCtxBar();
    toast("已刷新当前画布状态");
  });

  // -------------------------------------------------------------------------
  // Shared Audit, Fix, Rule Injection & Schematic Functions
  // -------------------------------------------------------------------------
  let lastAuditState = null;
  let lastPinsHeader = "";

  async function runFullPcbAudit(includeBom) {
    if (!EDA) {
      return {
        ok: false,
        message: "当前为独立预览模式，请在嘉立创 EDA 专业版 PCB 页执行体检。",
      };
    }
    const info = await getCurrentDocInfo();
    const docName = (info && (info.name || info.title)) || "PCB";
    const { bbox, comps } = await readPcbOutlineAndComps();
    let drcErrors = [];
    let paidVias = [];
    let totalVias = 0;
    let upsideDownSilks = [];
    let layers = 2;

    try {
      if (EDA.pcb_Layer && typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
        layers = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 2;
      }
    } catch (_e) {}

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
              net: String(safeGet(v, "getState_Net", "net", "") || ""),
            });
          }
        }
      }
    } catch (_e) {}

    try {
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function") {
        const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
        const silkItems = strs
          .filter((s) => {
            const ly = Number(safeGet(s, "getState_Layer", "layer", 0));
            return ly === 3 || ly === 4;
          })
          .map((s) => ({
            pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
            text: String(safeGet(s, "getState_Text", "text", "") || ""),
            layer: Number(safeGet(s, "getState_Layer", "layer", 3)),
            x: Number(safeGet(s, "getState_X", "x", 0)),
            y: Number(safeGet(s, "getState_Y", "y", 0)),
            rotation: Number(safeGet(s, "getState_Rotation", "rotation", 0)),
            fontSize: Number(safeGet(s, "getState_FontSize", "fontSize", 45)),
          }));
        upsideDownSilks = silkItems.filter((s) => Core.isUpsideDownAngle(s.rotation));
      }
    } catch (_e) {}

    const basicLcscs = new Set((CATALOG.basicParts || []).map((p) => String(p.lcsc || "").toUpperCase()));
    const extKinds = new Set();
    if (includeBom !== false) {
      for (const c of comps) {
        const sid = String(safeGet(c, "getState_SupplierId", "supplierId", "") || "").toUpperCase();
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase();
        if (sid && /^(R|C|D)\d+/.test(des) && !basicLcscs.has(sid)) {
          extKinds.add(sid);
        }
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
        sev: "ERROR",
        dim: "DRC",
        target: String((e && (e.name || e.rule || e.type)) || "DRC"),
        msg: String((e && (e.errorString || e.message || e.detail)) || "设计规则报错").slice(0, 110),
        x: e && Number(e.x),
        y: e && Number(e.y),
      });
    }
    if (paidVias.length) {
      findings.push({
        sev: "WARN",
        dim: "成本",
        target: paidVias.length + " 个收费孔",
        msg: "检测到孔径 < 11.8mil (0.30mm) 微孔，扩至 12/20mil 可省微孔费 ¥50",
        x: paidVias[0].x,
        y: paidVias[0].y,
      });
    }
    if (upsideDownSilks.length) {
      findings.push({
        sev: "WARN",
        dim: "丝印",
        target: upsideDownSilks.length + " 处倒置",
        msg: "丝印旋转角倒置，建议一键扶正（示例: " + upsideDownSilks.slice(0, 3).map((s) => s.text).join(", ") + "）",
        x: upsideDownSilks[0].x,
        y: upsideDownSilks[0].y,
      });
    }
    if (overFreeSize) {
      findings.push({
        sev: "WARN",
        dim: "打样",
        target: wMm + "×" + hMm + "mm",
        msg: "板框超出 100×100mm 免费打样范围",
      });
    }
    if (extKinds.size) {
      findings.push({
        sev: "WARN",
        dim: "BOM",
        target: extKinds.size + " 种扩展库",
        msg: "阻容/二极管可考虑换立创基础库，预计可省约 ¥" + (extKinds.size * 20),
      });
    }

    lastAuditState = {
      docName,
      layers,
      outlineMm: wMm && hMm ? (wMm + "×" + hMm + "mm") : "未知",
      componentCount: comps.length,
      totalVias,
      paidVias,
      upsideDownSilks,
      drcCount: drcErrors.length,
      extBomKinds: extKinds.size,
      overFreeSize,
      health,
      findings,
    };
    renderToolsAuditUi(lastAuditState);
    return {
      ok: true,
      doc: docName,
      layers,
      outline_mm: lastAuditState.outlineMm,
      component_count: comps.length,
      drc_errors: drcErrors.length,
      paid_vias: paidVias.length,
      upside_down_silks: upsideDownSilks.length,
      ext_bom_kinds_savable: extKinds.size,
      health_score: health.score,
      grade: health.grade,
      savings_rmb: health.savings.totalRmb,
      findings: findings.slice(0, 12),
    };
  }

  async function applySafeFixActionList(actions, stackupCode, undoEntry) {
    if (!EDA) return { ok: false, message: "未接入 EasyEDA 宿主" };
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
              const newDia = Math.max(dia || 0, 20);
              await EDA.pcb_PrimitiveVia.modify(pid, { holeDiameter: 12, diameter: newDia });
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
            const newRot = Core.suggestUprightAngle(rot);
            if (pid) {
              await EDA.pcb_PrimitiveString.modify(pid, { rotation: newRot });
              if (undoEntry) {
                undoEntry.silkEdits.push({
                  pid,
                  x: Number(safeGet(s, "getState_X", "x", 0)),
                  y: Number(safeGet(s, "getState_Y", "y", 0)),
                  rotation: rot,
                  mirror: Boolean(safeGet(s, "getState_Mirror", "mirror", false)),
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
          }));
          const plan = Core.planGndStitchVias(
            bbox,
            { pads: [], vias: exPts },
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
              const poly = EDA.pcb_MathPolygon.createPolygon([
                cx - half, cy - half, "L",
                cx + half, cy - half,
                cx + half, cy + half,
                cx - half, cy + half,
              ]);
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
          hdrs.map((c) => {
            const s = serializeComp(c);
            return { designator: s.designator, layer: s.layer, pins: pinsMap[s.designator.toUpperCase()] || [] };
          }),
          existingStrs.map((s) => ({
            layer: Number(safeGet(s, "getState_Layer", "layer", 3)),
            text: String(safeGet(s, "getState_Text", "text", "") || ""),
            x: Number(safeGet(s, "getState_X", "x", 0)),
            y: Number(safeGet(s, "getState_Y", "y", 0)),
          })),
          { fontSizeMil: 32, lineWidthMil: 5.2, offsetMil: 52, layer: 3 }
        );
        if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.create === "function") {
          for (const lb of plan.labels || []) {
            try {
              const ns = await EDA.pcb_PrimitiveString.create(
                lb.layer, lb.x, lb.y, lb.text, "default", lb.fontSize, lb.lineWidth, 0, lb.rotation, false, 0, false, false
              );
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
    if (!EDA || !EDA.pcb_Net || !EDA.pcb_Drc) {
      return { ok: false, message: "请在嘉立创 EDA 专业版 PCB 页执行规则灌入。" };
    }
    let nets = [];
    try {
      if (typeof EDA.pcb_Net.getAllNetsName === "function") nets = (await EDA.pcb_Net.getAllNetsName()) || [];
      else if (typeof EDA.pcb_Net.getAllNetName === "function") nets = (await EDA.pcb_Net.getAllNetName()) || [];
    } catch (err) {
      return { ok: false, message: "读取 PCB 网络失败: " + ((err && err.message) || String(err)) };
    }
    const cls = Core.classifyNetsForRules(nets);
    const existingDiff = new Set();
    const existingCls = new Set();
    const existingEq = new Set();
    try {
      const ds = (await EDA.pcb_Drc.getAllDifferentialPairs()) || [];
      ds.forEach((d) => existingDiff.add(String(d.name || d.differentialPairName || "").toUpperCase()));
    } catch (_e) {}
    try {
      const cs = (await EDA.pcb_Drc.getAllNetClasses()) || [];
      cs.forEach((c) => existingCls.add(String(c.name || c.netClassName || "").toUpperCase()));
    } catch (_e) {}
    try {
      const eqs = (await EDA.pcb_Drc.getAllEqualLengthNetGroups()) || [];
      eqs.forEach((e) => existingEq.add(String(e.name || e.equalLengthNetGroupName || "").toUpperCase()));
    } catch (_e) {}

    let created = 0;
    let skipped = 0;
    for (const p of (cls.usb90Pairs || []).concat(cls.diff100Pairs || [])) {
      if (existingDiff.has(p.name.toUpperCase())) { skipped += 1; continue; }
      try {
        const ok = await EDA.pcb_Drc.createDifferentialPair(p.name, p.pos, p.neg);
        if (ok !== false) created += 1;
      } catch (_e) {}
    }
    if (cls.rf50Nets && cls.rf50Nets.length && !existingCls.has("AEF_RF_50OHM")) {
      try {
        await EDA.pcb_Drc.createNetClass("AEF_RF_50OHM", cls.rf50Nets, { r: 180, g: 35, b: 24, alpha: 1 });
        created += 1;
      } catch (_e) {}
    }
    if (cls.powerNets && cls.powerNets.length && !existingCls.has("AEF_POWER_RAILS")) {
      try {
        await EDA.pcb_Drc.createNetClass("AEF_POWER_RAILS", cls.powerNets, { r: 154, g: 91, b: 19, alpha: 1 });
        created += 1;
      } catch (_e) {}
    }
    for (const grp of (cls.eqGroups || [])) {
      if (existingEq.has(grp.name.toUpperCase())) { skipped += 1; continue; }
      try {
        await EDA.pcb_Drc.createEqualLengthNetGroup(grp.name, grp.nets, { r: 14, g: 107, b: 71, alpha: 1 });
        created += 1;
      } catch (_e) {}
    }
    return {
      ok: true,
      created,
      skipped,
      stackup: stackupCode,
      message: "已扫描 " + cls.totalNets + " 个网络，新建 " + created + " 项规则，跳过已存在 " + skipped + " 项。",
    };
  }

  async function scanSchematicAndBuildPins(exportHeader) {
    if (!EDA || !EDA.sch_Netlist || typeof EDA.sch_Netlist.getNetlist !== "function") {
      return { ok: false, message: "请在嘉立创 EDA 专业版原理图/工程内执行扫描。" };
    }
    try {
      const rawNet = await EDA.sch_Netlist.getNetlist();
      const parsed = Core.parseEasyEdaNetlistJson(rawNet);
      const analysis = Core.analyzeSchematicData(parsed);
      let primaryMcu = null;
      for (const comp of parsed) {
        if (!/^U\d+$/i.test(String(comp.designator || ""))) continue;
        if (!primaryMcu || (comp.pins || []).length > (primaryMcu.pins || []).length) {
          primaryMcu = comp;
        }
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
        header_preview: pins && pins.headerCode ? pins.headerCode.slice(0, 900) : "",
      };
    } catch (err) {
      return { ok: false, message: "扫描原理图失败: " + ((err && err.message) || String(err)) };
    }
  }

  // -------------------------------------------------------------------------
  // Native Copilot Tool Execution Engine (13 Tools)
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
        try {
          if (typeof EDA.pcb_Document.getAutoJobLog === "function") {
            snap = await EDA.pcb_Document.getAutoJobLog(jobId);
          }
        } catch (_e) {}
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
    if (!EDA || !EDA.pcb_PrimitiveComponent) return { moved: 0, errors: ["无 PCB 组件 API"] };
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
      if (!target) {
        errors.push("未找到 " + des);
        continue;
      }
      const prev = serializeComp(target);
      const nextProps = {
        x: Math.round(Number(m.x) * scale * 10) / 10,
        y: Math.round(Number(m.y) * scale * 10) / 10,
      };
      if (Number.isFinite(Number(m.rotation))) nextProps.rotation = Core.normAngle360(Number(m.rotation));
      if (Number(m.layer) === 1 || Number(m.layer) === 2) nextProps.layer = Number(m.layer);
      try {
        await EDA.pcb_PrimitiveComponent.modify(prev.pid, nextProps);
        if (undoEntry) {
          undoEntry.compMoves.push({
            pid: prev.pid,
            x: prev.x,
            y: prev.y,
            rotation: prev.rotation,
            layer: prev.layer,
          });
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
      return { ok: false, error: "当前未接入 EasyEDA Pro 画布，请在嘉立创 EDA 专业版内打开插件。" };
    }

    if (name === "get_board_overview") {
      const info = await getCurrentDocInfo();
      const { bbox, comps } = await readPcbOutlineAndComps();
      let layers = 2;
      let ratCount = 0;
      let netNames = [];
      let selected = [];
      try { layers = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 2; } catch (_e) {}
      try {
        if (EDA.pcb_Net) {
          netNames = (await (EDA.pcb_Net.getAllNetsName ? EDA.pcb_Net.getAllNetsName() : EDA.pcb_Net.getAllNetName())) || [];
        }
      } catch (_e) {}
      try {
        if (EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
          const rl = await EDA.pcb_Document.getRatlines({ pageSize: 1 });
          ratCount = Number(rl && rl.total) || (rl && Array.isArray(rl.data) ? rl.data.length : 0);
        }
      } catch (_e) {}
      try {
        if (EDA.pcb_SelectControl && typeof EDA.pcb_SelectControl.getAllSelectedPrimitives === "function") {
          const sel = (await EDA.pcb_SelectControl.getAllSelectedPrimitives()) || [];
          selected = sel.map((x) => String(safeGet(x, "getState_Designator", "designator", "") || "")).filter(Boolean).slice(0, 20);
        }
      } catch (_e) {}
      const bboxInfo = bbox ? {
        minX: Math.round(bbox.minX), maxX: Math.round(bbox.maxX),
        minY: Math.round(bbox.minY), maxY: Math.round(bbox.maxY),
        width_mil: Math.round(bbox.maxX - bbox.minX),
        height_mil: Math.round(bbox.maxY - bbox.minY),
        width_mm: Math.round((bbox.maxX - bbox.minX) * 0.254) / 10,
        height_mm: Math.round((bbox.maxY - bbox.minY) * 0.254) / 10,
      } : null;
      return {
        ok: true,
        doc: (info && (info.name || info.title)) || "当前文档",
        document_type: (info && (info.documentType || info.type)) || "PCB",
        copper_layers: layers,
        component_count: comps.length,
        net_count: netNames.length,
        unrouted_ratlines: ratCount,
        selected_designators: selected,
        bbox_mil: bboxInfo,
      };
    }

    if (name === "list_components") {
      const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
      let rows = comps.map(serializeComp);
      if (Array.isArray(a.designators) && a.designators.length) {
        const set = new Set(a.designators.map((d) => String(d).toUpperCase()));
        rows = rows.filter((r) => set.has(r.designator.toUpperCase()));
      }
      if (a.query) {
        const q = String(a.query).toLowerCase();
        rows = rows.filter((r) =>
          (r.designator + " " + r.name + " " + r.footprint).toLowerCase().includes(q)
        );
      }
      if (a.layer === "top") rows = rows.filter((r) => r.layer === 1);
      if (a.layer === "bottom") rows = rows.filter((r) => r.layer === 2);
      const limit = Math.max(1, Math.min(200, Number(a.limit) || 60));
      return { ok: true, total: rows.length, components: rows.slice(0, limit) };
    }

    if (name === "get_component_pins") {
      const desList = Array.isArray(a.designators) ? a.designators.map((d) => String(d).toUpperCase()) : [];
      const set = new Set(desList);
      const comps = ((await EDA.pcb_PrimitiveComponent.getAll()) || []).filter((c) =>
        set.has(String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase())
      );
      const pinsMap = await readPinsMapForComps(comps, 40);
      return { ok: true, pins: pinsMap };
    }

    if (name === "list_unrouted_ratlines") {
      if (!EDA.pcb_Document || typeof EDA.pcb_Document.getRatlines !== "function") {
        return { ok: false, error: "当前 EasyEDA 版本未提供 getRatlines 接口" };
      }
      const limit = Math.max(1, Math.min(200, Number(a.limit) || 80));
      const rl = await EDA.pcb_Document.getRatlines({ pageSize: limit });
      let rows = (rl && Array.isArray(rl.data)) ? rl.data : (Array.isArray(rl) ? rl : []);
      if (a.net) {
        const tn = String(a.net).toUpperCase();
        rows = rows.filter((r) => String(r.net || "").toUpperCase() === tn);
      }
      return {
        ok: true,
        total: Number(rl && rl.total) || rows.length,
        ratlines: rows.slice(0, limit).map((r) => ({
          net: r.net,
          x1: Math.round(Number(r.start && r.start.x) || 0),
          y1: Math.round(Number(r.start && r.start.y) || 0),
          x2: Math.round(Number(r.end && r.end.x) || 0),
          y2: Math.round(Number(r.end && r.end.y) || 0),
          length_mil: Math.round(Number(r.length) || 0),
        })),
      };
    }

    if (name === "move_components") {
      const res = await applyComponentMoves(a.moves || [], a.unit || "mil", undoEntry);
      return { ok: res.moved > 0 || !res.errors.length, ...res };
    }

    if (name === "auto_place_by_modules") {
      const mode = String(a.mode || "modular_floorplan");
      if (mode === "native_auto_layout") {
        if (!EDA.pcb_Document || typeof EDA.pcb_Document.startAutoLayout !== "function") {
          return { ok: false, error: "未提供原生 startAutoLayout 接口" };
        }
        const job = await EDA.pcb_Document.startAutoLayout();
        if (job && job.jobId) {
          if (onProgress) onProgress("原生自动布局运行中...");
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

      if (!plan.moves.length) {
        return { ok: true, mode, moved: 0, note: "未识别出需调整的器件或引脚信息不足" };
      }
      const res = await applyComponentMoves(plan.moves, "mil", undoEntry);
      try {
        if (EDA.pcb_Document && typeof EDA.pcb_Document.startCalculatingRatline === "function") {
          await EDA.pcb_Document.startCalculatingRatline();
        }
      } catch (_e) {}
      return { ok: true, mode, ...res, summary: plan.zoneSummary || null, sample_moves: plan.moves.slice(0, 8) };
    }

    if (name === "route_traces") {
      let drawn = 0;
      let viasAdded = 0;
      if (Array.isArray(a.segments) && EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.create === "function") {
        for (const s of a.segments.slice(0, 120)) {
          try {
            const line = await EDA.pcb_PrimitiveLine.create(
              String(s.net || ""), Number(s.layer) || 1,
              Number(s.x1), Number(s.y1), Number(s.x2), Number(s.y2),
              Number(s.width_mil) || 10
            );
            const pid = safeGet(line, "getState_PrimitiveId", "primitiveId", "");
            if (pid && undoEntry) undoEntry.createdLineIds.push(pid);
            drawn += 1;
          } catch (_e) {}
        }
      }
      if (Array.isArray(a.vias) && EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.create === "function") {
        for (const v of a.vias.slice(0, 80)) {
          try {
            const nv = await EDA.pcb_PrimitiveVia.create(
              String(v.net || ""), Number(v.x), Number(v.y),
              Number(v.hole_mil) || 12, Number(v.dia_mil) || 20
            );
            const pid = safeGet(nv, "getState_PrimitiveId", "primitiveId", "");
            if (pid && undoEntry) undoEntry.createdViaIds.push(pid);
            viasAdded += 1;
          } catch (_e) {}
        }
      }
      if (Array.isArray(a.connect_nets) && EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
        const rl = await EDA.pcb_Document.getRatlines({ pageSize: 200 });
        const rows = (rl && Array.isArray(rl.data)) ? rl.data : [];
        for (const reqNet of a.connect_nets) {
          const tn = String(reqNet.net || "").toUpperCase();
          const width = Number(reqNet.width_mil) || 10;
          const layer = Number(reqNet.layer) || 1;
          const matches = rows.filter((r) => String(r.net || "").toUpperCase() === tn).slice(0, 20);
          for (const rat of matches) {
            const segs = Core.planManhattan45Route(rat.start, rat.end, { preferDiagFirst: true });
            for (const sg of segs) {
              try {
                const line = await EDA.pcb_PrimitiveLine.create(rat.net, layer, sg.x1, sg.y1, sg.x2, sg.y2, width);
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
      if (!EDA.pcb_Document) return { ok: false, error: "无 PCB 文档 API" };
      const props = {
        cornerStyle: 0, // DEGREE_45
        existingPrimitiveMode: a.keep_existing === false ? "remove" : "keep",
        optimization: a.optimization === "faster" ? 0 : 1, // COMPLETION=1, FASTER=0
      };
      if (Array.isArray(a.nets) && a.nets.length) props.RoutingNets = a.nets;
      if (Array.isArray(a.ignore_nets) && a.ignore_nets.length) props.ignoreNets = a.ignore_nets;

      if (typeof EDA.pcb_Document.startAutoRouting === "function") {
        const job = await EDA.pcb_Document.startAutoRouting(props);
        if (job && job.jobId) {
          if (onProgress) onProgress("正在调用原生自动布线...");
          const fin = await waitAutoJob(job.jobId, onProgress);
          const prog = fin.snapshot && fin.snapshot.progress;
          return {
            ok: fin.status !== "failed" && fin.status !== "error",
            status: fin.status,
            routability_pct: prog && prog.routabitity != null ? Math.round(Number(prog.routabitity) * 100) : null,
          };
        }
      }
      if (typeof EDA.pcb_Document.autoRouting === "function") {
        const res = await EDA.pcb_Document.autoRouting(props);
        return {
          ok: Boolean(res && res.success),
          total_nets: res && res.totalNetsCount,
          success_nets: res && res.successNetsCount,
          failed_nets: (res && res.failedNets || []).slice(0, 20),
          duration_ms: res && res.duration,
        };
      }
      return { ok: false, error: "当前版本不支持原生自动布线接口" };
    }

    if (name === "run_fanout") {
      if (!EDA.pcb_Document || typeof EDA.pcb_Document.fanout !== "function") {
        return { ok: false, error: "当前版本不支持原生 fanout 接口" };
      }
      const targets = new Set((a.designators || []).map((d) => String(d).toUpperCase()));
      const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
      const ids = comps
        .filter((c) => targets.has(String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase()))
        .map((c) => safeGet(c, "getState_PrimitiveId", "primitiveId", ""))
        .filter(Boolean);
      if (!ids.length) return { ok: false, error: "未找到目标器件: " + Array.from(targets).join(", ") };
      const res = await EDA.pcb_Document.fanout({
        componentIds: ids,
        fanoutType: a.fanout_type || "Outward",
        operationType: "Add",
        via: {
          type: "Through",
          sizeType: "Custom",
          insideDiameter: Number(a.via_hole_mil) || 12,
          outsideDiameter: Number(a.via_dia_mil) || 20,
        },
      });
      if (res && res.jobId) {
        const fin = await waitAutoJob(res.jobId, onProgress);
        return { ok: Boolean(res.accepted), status: fin.status, fanout_count: ids.length };
      }
      return { ok: Boolean(res && res.accepted), fanout_count: ids.length };
    }

    if (name === "run_drc_and_dfm_audit") {
      return await runFullPcbAudit(a.include_bom !== false);
    }

    if (name === "apply_safe_fixes") {
      return await applySafeFixActionList(a.actions || [], a.stackup, undoEntry);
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
        if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
          await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
        }
        return { ok: true, net: a.net };
      }
      if (Number.isFinite(Number(a.x_mil)) && Number.isFinite(Number(a.y_mil)) && EDA && EDA.pcb_Document) {
        await EDA.pcb_Document.navigateToCoordinates(Number(a.x_mil), Number(a.y_mil));
        return { ok: true, x: Number(a.x_mil), y: Number(a.y_mil) };
      }
      return { ok: false, error: "未提供可定位的位号/网络/坐标" };
    }

    if (name === "inspect_schematic_and_export_pins") {
      return await scanSchematicAndBuildPins(a.export_header !== false);
    }

    return { ok: false, error: "未知工具: " + name };
  }

  // -------------------------------------------------------------------------
  // Chat Rendering & Agent Loop
  // -------------------------------------------------------------------------
  const chatStream = el("chatStream");
  const welcomeBox = el("welcomeBox");
  let chatHistory = []; // OpenAI messages array (excluding system prompt)
  let isRunning = false;

  function scrollChatBottom() {
    chatStream.scrollTop = chatStream.scrollHeight;
  }

  function appendUserMessage(text) {
    if (welcomeBox) welcomeBox.classList.add("hidden");
    const row = document.createElement("div");
    row.className = "msg-row user";
    const bubble = document.createElement("div");
    bubble.className = "msg-user-bubble";
    bubble.textContent = text;
    row.appendChild(bubble);
    chatStream.appendChild(row);
    scrollChatBottom();
  }

  function createAssistantCard() {
    if (welcomeBox) welcomeBox.classList.add("hidden");
    const row = document.createElement("div");
    row.className = "msg-row assistant";
    const card = document.createElement("div");
    card.className = "msg-asst-card";

    const traceDetails = document.createElement("details");
    traceDetails.className = "tool-trace hidden";
    traceDetails.open = true;
    const summary = document.createElement("summary");
    summary.innerHTML = '<span class="trace-sum-txt">准备执行...</span><span style="font-family:var(--font-mono);font-size:10px;">展开/折叠</span>';
    const stepsDiv = document.createElement("div");
    stepsDiv.className = "trace-steps";
    traceDetails.appendChild(summary);
    traceDetails.appendChild(stepsDiv);

    const bodyDiv = document.createElement("div");
    bodyDiv.className = "msg-asst-body";
    bodyDiv.innerHTML = '<p class="chat-p" style="color:var(--ink-3);">思考中...</p>';

    const actionsDiv = document.createElement("div");
    actionsDiv.className = "msg-actions hidden";

    card.appendChild(traceDetails);
    card.appendChild(bodyDiv);
    card.appendChild(actionsDiv);
    row.appendChild(card);
    chatStream.appendChild(row);
    scrollChatBottom();

    const stepNodes = [];
    function updateSummary() {
      const done = stepNodes.filter((n) => n.state === "ok").length;
      const fail = stepNodes.filter((n) => n.state === "fail").length;
      const running = stepNodes.filter((n) => n.state === "run").length;
      const sTxt = summary.querySelector(".trace-sum-txt");
      if (running) sTxt.textContent = "执行中 (" + done + "/" + stepNodes.length + " 步)...";
      else if (fail) sTxt.textContent = "完成 " + done + " 步，" + fail + " 步异常";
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
        scrollChatBottom();
        return {
          update(nextTxt) {
            item.querySelector(".trace-txt").textContent = nextTxt;
            scrollChatBottom();
          },
          done(ok, nextTxt) {
            rec.state = ok ? "ok" : "fail";
            const ic = item.querySelector(".trace-icon");
            ic.className = "trace-icon " + (ok ? "ok" : "fail");
            ic.textContent = ok ? "✓" : "!";
            if (nextTxt) item.querySelector(".trace-txt").textContent = nextTxt;
            updateSummary();
            scrollChatBottom();
          },
        };
      },
      collapseTrace() {
        traceDetails.open = false;
      },
      setMarkdown(md, isErr) {
        card.classList.toggle("err", Boolean(isErr));
        bodyDiv.innerHTML = Core.renderSafeMarkdownLite(md || "");
        bodyDiv.querySelectorAll(".ref-chip").forEach((chip) => {
          chip.addEventListener("click", () => {
            const ref = chip.dataset.ref;
            if (ref) locateDesignatorsOnCanvas([ref]);
          });
        });
        scrollChatBottom();
      },
      setUndoActions(undoEntry) {
        actionsDiv.innerHTML = "";
        if (!undoEntry || !undoEntry.hasChanges()) {
          actionsDiv.classList.add("hidden");
          return;
        }
        actionsDiv.classList.remove("hidden");
        const btnUndo = document.createElement("button");
        btnUndo.className = "mini-btn";
        btnUndo.type = "button";
        btnUndo.textContent = "撤回这一步";
        btnUndo.addEventListener("click", async () => {
          btnUndo.disabled = true;
          const r = await revertUndoEntry(undoEntry);
          btnUndo.textContent = r.ok ? "已撤回" : "撤回失败";
          toast(r.ok ? ("已还原 " + r.restored + " 项改动") : r.message);
        });
        actionsDiv.appendChild(btnUndo);

        if (undoEntry.modifiedRefs.length) {
          const uniqRefs = Array.from(new Set(undoEntry.modifiedRefs)).slice(0, 12);
          const btnLoc = document.createElement("button");
          btnLoc.className = "mini-btn";
          btnLoc.type = "button";
          btnLoc.textContent = "定位改动器件 (" + uniqRefs.length + ")";
          btnLoc.addEventListener("click", () => locateDesignatorsOnCanvas(uniqRefs));
          actionsDiv.appendChild(btnLoc);
        }
      },
      addOpenSettingsBtn() {
        actionsDiv.classList.remove("hidden");
        const b = document.createElement("button");
        b.className = "mini-btn primary";
        b.type = "button";
        b.textContent = "配置大模型 API";
        b.addEventListener("click", openSettingsModal);
        actionsDiv.appendChild(b);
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
    const undoEntry = await beginTxn("快捷动作 " + intentId);
    try {
      if (intentId === "modular_layout") {
        const s1 = ui.addStep("读取当前 PCB 并按功能分区排布...");
        const res = await executeCopilotTool("auto_place_by_modules", { mode: "modular_floorplan" }, undoEntry);
        s1.done(res.ok, res.ok ? ("已整理布局，移动 " + (res.moved || 0) + " 颗器件") : (res.error || "失败"));
        const s2 = ui.addStep("执行 DRC 复检...");
        const aud = await executeCopilotTool("run_drc_and_dfm_audit", {}, undoEntry);
        s2.done(aud.ok, aud.ok ? ("DRC 报错 " + aud.drc_errors + " 项 · 评分 " + aud.health_score) : (aud.message || "跳过"));
        await commitTxn(undoEntry);
        ui.setUndoActions(undoEntry);
        ui.collapseTrace();
        const hint = !isLlmConfigured() ? "\n\n> 提示：右上角配置模型 API 后，可直接用自然语言指定某颗器件坐标、角度与布线策略。" : "";
        ui.setMarkdown(
          res.ok
            ? "已完成模块化分区布局：移动 **" + (res.moved || 0) + "** 颗器件（接口贴边 / 主控居中 / 电源聚拢 / 去耦贴脚）。" +
              (aud.ok ? "\n\n复检评分 **" + aud.health_score + "**，当前 DRC 报错 **" + aud.drc_errors + "** 项。" : "") + hint
            : ("未能执行布局：" + (res.error || "请先打开 PCB 文档") + hint),
          !res.ok
        );
      } else if (intentId === "decouple_crystal") {
        const s1 = ui.addStep("分析芯片电源/时钟引脚并贴放去耦电容与晶振...");
        const res = await executeCopilotTool("auto_place_by_modules", { mode: "decouple_and_crystal" }, undoEntry);
        s1.done(res.ok, res.ok ? ("已贴脚移动 " + (res.moved || 0) + " 颗器件") : (res.error || "失败"));
        await commitTxn(undoEntry);
        ui.setUndoActions(undoEntry);
        ui.collapseTrace();
        const names = (res.sample_moves || []).map((m) => m.designator).join(", ");
        ui.setMarkdown(
          res.ok
            ? "已处理 **" + (res.moved || 0) + "** 颗去耦电容/晶振" + (names ? ("（如 " + names + "）") : "") + "，可点击位号定位或一键撤回。"
            : ("执行失败：" + (res.error || "请先打开 PCB 文档")),
          !res.ok
        );
      } else if (intentId === "fanout_route") {
        const s0 = ui.addStep("读取板况与未布飞线...");
        const ov = await executeCopilotTool("get_board_overview", {}, undoEntry);
        s0.done(ov.ok, ov.ok ? ("发现未布飞线 " + ov.unrouted_ratlines + " 条") : (ov.error || "读取失败"));
        if (!ov.ok) {
          ui.setMarkdown("未能读取 PCB：" + (ov.error || "请先打开 PCB 文档"), true);
          return;
        }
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
        ui.setUndoActions(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "扇出与原生自动布线已结束：\n- " + fanNote + "\n- 布线状态：**" + (rr.status || (rr.ok ? "完成" : "未启动")) + "**" +
          (rr.routability_pct != null ? ("，布通率 **" + rr.routability_pct + "%**") : "") +
          (aud.ok ? ("\n- 复检 DRC 报错：**" + aud.drc_errors + "** 项") : ""),
          !rr.ok
        );
      } else if (intentId === "audit_and_fix") {
        const s1 = ui.addStep("执行 DRC / 收费孔 / 倒置丝印 / BOM 体检...");
        const aud = await executeCopilotTool("run_drc_and_dfm_audit", { include_bom: true }, undoEntry);
        s1.done(aud.ok, aud.ok ? ("评分 " + aud.health_score + " (" + aud.grade + ") · 可省 ¥" + aud.savings_rmb) : (aud.message || "失败"));
        if (!aud.ok) {
          ui.setMarkdown("未能体检：" + (aud.message || "请先打开 PCB 文档"), true);
          return;
        }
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
        ui.setUndoActions(undoEntry);
        ui.collapseTrace();
        ui.setMarkdown(
          "### 体检结果：**" + aud.health_score + " 分 (" + aud.grade + ")**\n" +
          "- DRC 报错：**" + aud.drc_errors + "** 项\n" +
          "- 收费微孔：**" + aud.paid_vias + "** 个 · 倒置丝印：**" + aud.upside_down_silks + "** 处\n" +
          "- 可换基础库：**" + aud.ext_bom_kinds_savable + "** 种（预计省 **¥" + aud.savings_rmb + "**）\n\n" +
          fixDetail
        );
      } else if (intentId === "sch_pins") {
        const s1 = ui.addStep("扫描原理图网表并生成 board_pins.h...");
        const res = await executeCopilotTool("inspect_schematic_and_export_pins", { export_header: true }, undoEntry);
        s1.done(res.ok, res.ok ? ("发现单端网 " + res.single_pin_nets.length + " 个，宏 " + res.pin_macro_count + " 条") : (res.message || "失败"));
        ui.collapseTrace();
        if (!res.ok) {
          ui.setMarkdown("未能扫描原理图：" + (res.message || "请先打开原理图页"), true);
          return;
        }
        const singleTxt = res.single_pin_nets.length ? res.single_pin_nets.slice(0, 8).join(", ") : "无";
        const typoTxt = res.typo_warnings.length ? res.typo_warnings.slice(0, 5).map((t) => (t.a || "") + " ~ " + (t.b || "")).join("; ") : "无";
        ui.setMarkdown(
          "### 原理图检查完成\n- 单端悬空网：" + singleTxt + "\n- 相似网名疑点：" + typoTxt +
          "\n- 已生成 **" + res.pin_macro_count + "** 条 `board_pins.h` 宏定义（可在「常用工具」页一键复制/导出）。"
        );
      }
    } finally {
      refreshBoardCtxBar();
    }
  }

  async function runUserPrompt(userText, fallbackIntentId) {
    const text = String(userText || "").trim();
    if (!text || isRunning) return;
    stopRequested = false;
    setRunningState(true);
    appendUserMessage(text);
    const ui = createAssistantCard();

    try {
      // Zero-API-key path: execute built-in local engine cleanly for the 5 intent cards
      if (!isLlmConfigured()) {
        if (fallbackIntentId) {
          await runLocalIntentFallback(fallbackIntentId, ui);
        } else {
          ui.setMarkdown(
            "还没有配置大模型 API，暂时无法自由理解自定义指令。\n\n你可以点击右上角 **配置模型** 填入 DeepSeek / OpenRouter 等直连 Key（或接入本机 Studio 代理），也可以直接点欢迎页的 5 个快捷动作零门槛体验。"
          );
          ui.addOpenSettingsBtn();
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
        if (stopRequested) {
          finalContent = "已手动停止当前任务。";
          break;
        }
        const rawResp = await callCopilotLlm(messages, availableTools);
        const parsed = Core.parseLlmResponse(rawResp);

        if (!parsed.toolCalls.length) {
          finalContent = parsed.content || "已完成处理。";
          chatHistory.push({ role: "assistant", content: finalContent });
          break;
        }

        // Preserve assistant message with tool_calls in conversation loop
        const asstMsg = {
          role: "assistant",
          content: parsed.content || null,
          tool_calls: parsed.toolCalls.map((tc) => ({
            id: tc.id,
            type: "function",
            function: { name: tc.name, arguments: JSON.stringify(tc.args || {}) },
          })),
        };
        messages.push(asstMsg);

        for (const tc of parsed.toolCalls) {
          if (stopRequested) break;
          const step = ui.addStep("调用 " + tc.name + "...");
          let result;
          try {
            if (!allowWrite && WRITE_TOOLS.has(tc.name)) {
              result = { ok: false, error: "当前已关闭「自动改画布」，仅允许只读分析。" };
            } else {
              result = await executeCopilotTool(tc.name, tc.args, undoEntry, (p) => step.update(tc.name + ": " + p));
            }
          } catch (toolErr) {
            result = { ok: false, error: (toolErr && toolErr.message) || String(toolErr) };
          }
          const ok = result && result.ok !== false;
          const shortInfo = result.moved != null
            ? ("移动 " + result.moved + " 件")
            : (result.drc_errors != null
              ? ("DRC " + result.drc_errors + " 错")
              : (result.routability_pct != null
                ? ("布通率 " + result.routability_pct + "%")
                : (result.lines_created != null
                  ? ("画线 " + result.lines_created + " 段")
                  : (ok ? "完成" : String(result.error || result.message || "失败").slice(0, 60)))));
          step.done(ok, tc.name + " — " + shortInfo);
          messages.push({
            role: "tool",
            tool_call_id: tc.id,
            content: JSON.stringify(result).slice(0, 6000),
          });
        }
      }

      await commitTxn(undoEntry);
      ui.setUndoActions(undoEntry);
      ui.collapseTrace();
      ui.setMarkdown(finalContent || "任务已完成，请查看画布结果与上方步骤记录。");
    } catch (err) {
      const msg = formatLlmNetError(err, copilotCfg.mode);
      ui.setMarkdown(msg, true);
      if (copilotCfg.mode === "direct" && /CORS|跨域/i.test(msg)) {
        ui.addOpenSettingsBtn();
      }
    } finally {
      setRunningState(false);
      refreshBoardCtxBar();
    }
  }

  // Bind welcome intent cards
  document.querySelectorAll(".intent-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      const intentId = btn.dataset.intent;
      if (intentId && INTENT_PROMPTS[intentId]) {
        runUserPrompt(INTENT_PROMPTS[intentId], intentId);
      }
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

  el("btnClearChat").addEventListener("click", () => {
    chatHistory = [];
    Array.from(chatStream.querySelectorAll(".msg-row")).forEach((n) => n.remove());
    if (welcomeBox) welcomeBox.classList.remove("hidden");
  });

  // -------------------------------------------------------------------------
  // Panel 2: Practical 4-in-1 Tools
  // -------------------------------------------------------------------------
  function renderToolsAuditUi(st) {
    const radar = el("toolRadarWrap");
    if (!st) {
      el("toolScore").textContent = "-";
      el("toolSavings").textContent = "-";
      el("toolIssues").textContent = "-";
      if (radar) radar.innerHTML = Core.renderHealthRadarSvg(null);
      return;
    }
    const sc = el("toolScore");
    sc.textContent = st.health.score + " (" + st.health.grade + ")";
    sc.className = "kpi-val " + (st.health.score >= 85 ? "pass" : (st.health.score >= 65 ? "warn" : "err"));
    el("toolSavings").textContent = "¥" + st.health.savings.totalRmb;
    el("toolIssues").textContent = String(st.drcCount + st.paidVias.length + st.upsideDownSilks.length);
    if (radar) radar.innerHTML = Core.renderHealthRadarSvg(st.health);

    const list = el("toolFindingsList");
    if (!st.findings.length) {
      list.innerHTML = '<div class="finding-row"><span><span class="sev-tag sev-pass">PASS</span>未发现 DRC / 收费微孔 / 倒置丝印问题。</span></div>';
    } else {
      list.innerHTML = st.findings.map((f, idx) => {
        const cls = f.sev === "ERROR" ? "sev-error" : (f.sev === "WARN" ? "sev-warn" : "sev-pass");
        const canLoc = Number.isFinite(Number(f.x)) && Number.isFinite(Number(f.y));
        return '<div class="finding-row"><span><span class="sev-tag ' + cls + '">' + esc(f.dim) + "</span>" +
          esc(f.target + " · " + f.msg) + "</span>" +
          (canLoc ? '<button class="mini-btn" type="button" data-loc-idx="' + idx + '">定位</button>' : "") +
          "</div>";
      }).join("");
      list.querySelectorAll("[data-loc-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const f = st.findings[Number(btn.dataset.locIdx)];
          if (f && EDA && EDA.pcb_Document) {
            EDA.pcb_Document.navigateToCoordinates(Number(f.x), Number(f.y));
          }
        });
      });
    }
  }
  renderToolsAuditUi(null);

  el("btnToolAudit").addEventListener("click", async () => {
    const n = el("toolAuditNotice");
    n.className = "notice";
    n.textContent = "正在体检当前 PCB...";
    n.classList.remove("hidden");
    const res = await runFullPcbAudit(true);
    if (!res.ok) {
      n.className = "notice warn";
      n.textContent = res.message || "请在 PCB 画布中执行体检。";
      return;
    }
    n.className = "notice " + (res.drc_errors ? "warn" : "ok");
    n.textContent = "体检完成：评分 " + res.health_score + " (" + res.grade + ")，DRC 报错 " + res.drc_errors + " 项，收费孔 " + res.paid_vias + " 个，倒置丝印 " + res.upside_down_silks + " 处。";
    refreshBoardCtxBar();
  });

  el("btnToolFixSafe").addEventListener("click", async () => {
    const n = el("toolAuditNotice");
    const entry = await beginTxn("一键修收费孔与丝印");
    const res = await applySafeFixActionList(["fix_microvias", "fix_silkscreen"], null, entry);
    await commitTxn(entry);
    n.classList.remove("hidden");
    if (!res.ok) {
      n.className = "notice warn";
      n.textContent = res.message;
      return;
    }
    n.className = "notice ok";
    n.textContent = res.results.map((r) => r.detail).join("；");
  });

  el("btnToolExportHtml").addEventListener("click", async () => {
    if (!lastAuditState) {
      toast("请先点击「一键整板体检」");
      return;
    }
    const html = Core.generateHealthReportHtml({
      docName: lastAuditState.docName,
      health: lastAuditState.health,
      boardSummary: {
        outline: lastAuditState.outlineMm,
        layers: lastAuditState.layers,
        components: lastAuditState.componentCount,
      },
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
    opt.value = st.stackup;
    opt.textContent = st.stackup + " (" + st.layers + "L)";
    stackupSelect.appendChild(opt);
  });
  let simMode = "cpwg";

  function currentStackup() {
    const code = stackupSelect.value;
    return (CATALOG.stackups || []).find((x) => x.stackup === code) || (CATALOG.stackups || [])[0] || {};
  }

  function renderImpCard(resetSlider) {
    const st = currentStackup();
    if (!st.stackup) return;
    const ref = st.rf_50ohm_cpwg_12mil_gap || {};
    const hMil = Number(ref.prepreg_h_mil) || 8.28;
    const er = Number(ref.er) || 4.4;
    const cuOz = String(st.stackup || "").includes("2OZ") ? 2.0 : 1.0;

    let optW = 13.0;
    let gapMil = 12.0;
    let targetZ = 50;
    if (simMode === "diff90") {
      optW = Number((st.usb_90ohm_diff_7mil_space && st.usb_90ohm_diff_7mil_space.solved_width_mil) || 11.9);
      gapMil = 7.0;
      targetZ = 90;
    } else if (simMode === "diff100") {
      optW = Number((st.eth_can_100ohm_diff_8mil_space && st.eth_can_100ohm_diff_8mil_space.solved_width_mil) || 9.8);
      gapMil = 8.0;
      targetZ = 100;
    } else {
      optW = Number(ref.solved_width_mil || 13.1);
      gapMil = 12.0;
      targetZ = 50;
    }

    const sl = el("simWidthSlider");
    if (resetSlider) {
      sl.max = String(Math.max(40, Math.ceil(optW * 1.8)));
      sl.value = String(Math.max(3.5, optW));
    }
    const wMil = Number(sl.value) || optW;
    const zVal = simMode === "cpwg"
      ? Core.calcCpwgZ0(wMil, gapMil, hMil, er, cuOz).z0
      : Core.calcDiffMicrostripZdiff(wMil, gapMil, hMil, er, cuOz).zDiff;

    el("simWidthVal").textContent = wMil.toFixed(1) + " mil";
    el("impWidthMil").textContent = wMil.toFixed(2) + " mil";
    el("impWidthMeta").textContent = (wMil * 0.0254).toFixed(3) + " mm · " + zVal.toFixed(1) + " Ω";
    el("stackupSvgWrap").innerHTML = Core.renderStackupCrossSectionSvg(st, {
      mode: simMode,
      widthMil: wMil,
      gapMil,
      cuOz,
      computedZ: zVal,
      targetZ,
    });
  }

  document.querySelectorAll("#impModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#impModeGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      simMode = btn.dataset.simMode || "cpwg";
      renderImpCard(true);
    });
  });
  stackupSelect.addEventListener("change", () => renderImpCard(true));
  el("simWidthSlider").addEventListener("input", () => renderImpCard(false));
  renderImpCard(true);

  el("btnInjectRules").addEventListener("click", async () => {
    const n = el("impNotice");
    const res = await injectImpedanceRulesForStackup(stackupSelect.value);
    n.classList.remove("hidden");
    n.className = "notice " + (res.ok ? "ok" : "warn");
    n.textContent = res.message;
  });

  // Card 3: Quick craft helpers
  async function runQuickCraft(actionId, label) {
    const n = el("craftNotice");
    n.classList.remove("hidden");
    n.className = "notice";
    n.textContent = "正在执行" + label + "...";
    const entry = await beginTxn(label);
    const res = await applySafeFixActionList([actionId], stackupSelect.value, entry);
    await commitTxn(entry);
    if (!res.ok) {
      n.className = "notice warn";
      n.textContent = res.message;
      return;
    }
    n.className = "notice ok";
    n.textContent = (res.results && res.results[0] && res.results[0].detail) || "执行完成";
  }

  el("btnQuickStitch").addEventListener("click", () => runQuickCraft("add_stitch_vias", "生成缝合地孔"));
  el("btnQuickKeepout").addEventListener("click", () => runQuickCraft("add_keepout", "晶振电感禁铺区"));
  el("btnQuickHeaderSilk").addEventListener("click", () => runQuickCraft("label_header_pins", "排针语义丝印"));

  // Card 4: Schematic audit & board_pins.h
  el("btnToolScanSch").addEventListener("click", async () => {
    const n = el("schNotice");
    n.classList.remove("hidden");
    n.className = "notice";
    n.textContent = "正在扫描当前原理图网表...";
    const res = await scanSchematicAndBuildPins(true);
    if (!res.ok) {
      n.className = "notice warn";
      n.textContent = res.message;
      return;
    }
    n.className = "notice ok";
    n.textContent = "扫描完成：单端网 " + res.single_pin_nets.length + " 个，拼写疑点 " + res.typo_warnings.length + " 处，生成宏 " + res.pin_macro_count + " 条。";
  });

  el("btnCopyPins").addEventListener("click", () => {
    if (lastPinsHeader) copyText(lastPinsHeader, "已复制 board_pins.h");
  });
  el("btnExportPins").addEventListener("click", () => {
    if (lastPinsHeader) saveTextFile(lastPinsHeader, "board_pins.h", "text/x-c;charset=utf-8");
  });

  // -------------------------------------------------------------------------
  // Settings Modal (Direct / Studio Proxy)
  // -------------------------------------------------------------------------
  const modal = el("settingsModal");
  const cfgPreset = el("cfgPreset");
  (Core.LLM_PRESETS || []).forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.label;
    cfgPreset.appendChild(opt);
  });

  let editingMode = "direct";

  function syncSettingsModeUi(mode) {
    editingMode = mode === "proxy" ? "proxy" : "direct";
    document.querySelectorAll(".mode-opt").forEach((b) => {
      b.classList.toggle("active", b.dataset.connMode === editingMode);
    });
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

  function closeSettingsModal() {
    modal.classList.remove("open");
  }

  function readModalConfigDraft() {
    return {
      mode: editingMode,
      preset: cfgPreset.value,
      baseUrl: el("cfgBaseUrl").value.trim(),
      apiKey: el("cfgApiKey").value.trim(),
      model: el("cfgModel").value.trim(),
      studioUrl: el("cfgStudioUrl").value.trim(),
      studioToken: el("cfgStudioToken").value.trim(),
      useStudioProfile: el("cfgUseStudioProfile").checked,
      proxyBaseUrl: el("cfgProxyBaseUrl").value.trim(),
      proxyApiKey: el("cfgProxyApiKey").value.trim(),
      proxyModel: el("cfgProxyModel").value.trim(),
    };
  }

  document.querySelectorAll(".mode-opt").forEach((b) => {
    b.addEventListener("click", () => syncSettingsModeUi(b.dataset.connMode));
  });
  cfgPreset.addEventListener("change", () => {
    const p = (Core.LLM_PRESETS || []).find((x) => x.id === cfgPreset.value);
    if (p && p.id !== "custom") {
      el("cfgBaseUrl").value = p.baseUrl;
      el("cfgModel").value = p.model;
    }
  });
  el("cfgUseStudioProfile").addEventListener("change", () => {
    el("proxyOverrideFields").classList.toggle("hidden", el("cfgUseStudioProfile").checked);
  });
  el("btnModelSettings").addEventListener("click", openSettingsModal);
  el("btnCloseSettings").addEventListener("click", closeSettingsModal);
  modal.addEventListener("click", (ev) => {
    if (ev.target === modal) closeSettingsModal();
  });
  el("btnSwitchToProxy").addEventListener("click", () => {
    syncSettingsModeUi("proxy");
    el("settingsTestResult").classList.add("hidden");
  });

  el("btnTestConn").addEventListener("click", async () => {
    const box = el("settingsTestResult");
    const btnSwitch = el("btnSwitchToProxy");
    btnSwitch.style.display = "none";
    box.classList.remove("hidden");
    box.className = "notice";
    box.textContent = "正在测试连接...";
    const prev = Object.assign({}, copilotCfg);
    copilotCfg = readModalConfigDraft();
    try {
      if (copilotCfg.mode === "proxy") {
        const chk = Core.validateLoopbackStudioUrl(copilotCfg.studioUrl);
        if (!chk.ok) throw new Error(chk.error);
        const ping = await httpJsonRequest(
          chk.url + "/api/plugin/ping",
          "GET",
          null,
          { "X-AEF-Token": copilotCfg.studioToken }
        );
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
      box.className = "notice err";
      box.textContent = msg;
      if (copilotCfg.mode === "direct" && /CORS|跨域/i.test(msg)) {
        btnSwitch.style.display = "inline-flex";
      }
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
    refreshBoardCtxBar();
  });
})();
