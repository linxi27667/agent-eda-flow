/* AgentEDA-Flow Floating AI Hardware Copilot Controller (v4.0.1)
 * Author: Jeason Liu · GitHub: @linxi27667 (https://github.com/linxi27667/agent-eda-flow)
 * Pure offline vanilla JS, zero external CDNs. External LLM requests fire only when configured & sent by user.
 */
(function () {
  "use strict";

  const CATALOG = window.AGENT_EDA_CATALOG || { version: "4.0.1", stackups: [], basicParts: [] };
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
    "你是 AgentEDA-Flow 离线微修与透视助手（Author: Jeason Liu / @linxi27667），严格遵循 docs/PLUGIN_AND_BASE_CHARTER.md。",
    "插件定位为「精准可控的手 + 实时真实的眼」：当前未连接本机 Studio 时，仅允许执行局域离线检查、选中件透视与可撤回安全微修（DRC/微孔/丝印/禁铺区/排针标脚/原理图引脚导出）。",
    "若用户要求新建/重绘原理图或执行 PCB 摆位与走线，请引导改用 Agent 自主绘改命令（signal / draw-sch / draw-pcb），严禁瞎猜坐标、严禁调用任何自动布局或自动布线器。",
  ].join("\n");

  const INTENT_PROMPTS = {
    engine_build_demo: "请严格遵循 docs/AGENT_DRAWING.md 与 docs/PLUGIN_AND_BASE_CHARTER.md 的 Agent 自主绘改规范（严禁调用 eda_pcb_place(auto_plan=true)、eda_pcb_route 或任何自动布局/自动布线器）：1) 先查真实立创料号与物理脚序（parts --resolve / lcsc-pins）；2) 自己决定紧凑中文 carbon-a4 分区、器件朝向与全部正交连线折点，先跑 draw-sch --geometry 核实脚尖，再 draw-sch --out 写入新副本；3) 用 signal --views 追查供电/信号并跑 sch-audit --strict-opc --strict-visual 与原生审图；4) 经用户确认后，再由你显式给出 mil 坐标/线宽/过孔，通过 draw-pcb 在新副本落笔并重开核对 DRC。",
    engine_pcb_pipeline: "查看 Agent 自主 PCB 绘改规范（signal + draw-pcb 显式落笔与副本重开验净；旧版一键 4 层自动流水线已按开发宪章冻结）。",
    engine_deep_audit: "导出当前板卡 .epro2 副本至本机 AgentEDA-Flow 引擎，只读执行 P1–P18 PCB 工业审计、IPC-2152 电源完整性、原理图 10 门禁、芯片电源图规则与 PinMux 深度体检（不改动原板）。",
    engine_reroute: "请对当前已上传的 active_board_path 板卡执行只读信号与未通端点排查（严禁调用 eda_pcb_place 自动选位、严禁调用 eda_pcb_route 或任何自动布线器）：先用 signal 思路梳理相关网络的串联件与分支，并运行 eda_pcb_audit 定位未通端点、间距与回流问题；向我汇总逐网冲突及建议的显式 draw-pcb 修改补丁，确认后再在新副本落笔。",
    audit_and_fix: "请对当前 PCB 做完整 DRC 与 DFM/省费体检，检查收费微孔(<0.30mm)、倒置丝印和板框尺寸；如果有安全可修项，直接修复并汇报前后对比。",
    sch_pins: "请扫描当前原理图网表，检查单端悬空网和网名拼写相似错误，并生成 C11 board_pins.h 引脚定义。",
  };

  let engineProjectId = "";
  let engineProjectName = "";
  let engineLastEventId = 0;
  let engineCopilotMode = "free";
  let engineExportable = false;
  let lastImportedBoardInfo = null;
  let lastMidTurnImportedBoardPath = "";
  let proxyActiveModel = "";
  let proxyActiveProfileId = "";

  // -------------------------------------------------------------------------
  // Right-Side Dock Manager (`right` default | `narrow` | `float`)
  // -------------------------------------------------------------------------
  const DOCK_KEY = "aef_dock_mode_v4";
  const DOCK_MODAL_ID = "iframe-a4e0da10f1074c89b6e23a70f1e83700-agent-eda-flow-companion-panel";
  let dockMode = "right";
  let closedHostRightPanel = false;
  let dockResizeBound = false;

  function applyDockMode(nextMode, persist) {
    dockMode = (nextMode === "float" || nextMode === "narrow") ? nextMode : "right";
    if (persist) {
      try { localStorage.setItem(DOCK_KEY, dockMode); } catch (_e) {}
      try {
        if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.setExtensionUserConfig === "function") {
          Promise.resolve(EDA.sys_Storage.setExtensionUserConfig(DOCK_KEY, dockMode)).catch(() => undefined);
        }
      } catch (_e) {}
    }
    const dockBtn = el("btnToggleDock");
    if (dockBtn) {
      dockBtn.classList.toggle("dock-active", dockMode !== "float");
      dockBtn.title = dockMode === "right"
        ? "当前：靠右停靠（点击切到窄屏 360px）"
        : (dockMode === "narrow" ? "当前：窄屏停靠 360px（点击切到悬浮）" : "当前：悬浮窗口（点击靠右停靠）");
    }
    try {
      const pWin = window.parent;
      const pDoc = pWin && pWin.document;
      if (!pDoc) return;
      const modalEl = pDoc.getElementById(DOCK_MODAL_ID);
      if (!modalEl) return;
      const boxEl = modalEl.querySelector('[class*="lc_modal_dialog_box_"]');
      const dialogEls = Array.from(modalEl.querySelectorAll('[class*="lc_modal_dialog_"]')).filter(
        (elNode) => !String(elNode.className || "").includes("__")
      );
      const bodyEl = modalEl.querySelector('[class*="lc_modal_dialog__body_"]');
      const containerEl = pDoc.getElementById("iframeContainer" + DOCK_MODAL_ID);
      if (dockMode === "float") {
        modalEl.style.removeProperty("left");
        modalEl.style.removeProperty("right");
        modalEl.style.removeProperty("top");
        modalEl.style.removeProperty("bottom");
        modalEl.style.removeProperty("margin");
        modalEl.style.removeProperty("transform");
        modalEl.style.setProperty("width", "unset");
        modalEl.style.setProperty("height", "unset");
        dialogEls.forEach((de) => {
          de.style.removeProperty("width");
          de.style.removeProperty("height");
          de.style.removeProperty("margin");
          de.style.removeProperty("border-radius");
        });
        if (boxEl) {
          boxEl.style.setProperty("width", "410px");
          boxEl.style.setProperty("height", "720px");
        }
        if (bodyEl) {
          bodyEl.style.setProperty("max-height", "700px");
          bodyEl.style.removeProperty("height");
          bodyEl.style.removeProperty("width");
        }
        if (containerEl) {
          containerEl.style.removeProperty("width");
          containerEl.style.removeProperty("height");
        }
        if (closedHostRightPanel && EDA && EDA.sys_PanelControl && typeof EDA.sys_PanelControl.openRightPanel === "function") {
          Promise.resolve(EDA.sys_PanelControl.openRightPanel()).catch(() => undefined);
          closedHostRightPanel = false;
        }
      } else {
        const vw = pWin.innerWidth || 1200;
        const targetW = dockMode === "narrow" ? 360 : Math.min(410, Math.max(360, Math.round(vw * 0.35)));
        const topPx = 65;
        const bottomGap = 24;
        if (EDA && EDA.sys_PanelControl && typeof EDA.sys_PanelControl.closeRightPanel === "function") {
          Promise.resolve(EDA.sys_PanelControl.closeRightPanel()).catch(() => undefined);
          closedHostRightPanel = true;
        }
        modalEl.style.setProperty("position", "fixed", "important");
        modalEl.style.setProperty("left", "auto", "important");
        modalEl.style.setProperty("right", "0px", "important");
        modalEl.style.setProperty("top", topPx + "px", "important");
        modalEl.style.setProperty("bottom", bottomGap + "px", "important");
        modalEl.style.setProperty("margin", "0px", "important");
        modalEl.style.setProperty("transform", "none", "important");
        modalEl.style.setProperty("width", targetW + "px", "important");
        modalEl.style.setProperty("height", "calc(100vh - " + (topPx + bottomGap) + "px)", "important");
        modalEl.style.setProperty("z-index", "8000", "important");
        dialogEls.forEach((de) => {
          de.style.setProperty("width", "100%", "important");
          de.style.setProperty("height", "100%", "important");
          de.style.setProperty("max-width", "100%", "important");
          de.style.setProperty("margin", "0px", "important");
          de.style.setProperty("border-radius", "8px 0px 0px 8px", "important");
        });
        if (bodyEl) {
          bodyEl.style.setProperty("max-height", "none", "important");
          bodyEl.style.setProperty("width", "100%", "important");
          bodyEl.style.setProperty("height", "calc(100% - 28px)", "important");
          bodyEl.style.setProperty("overflow", "hidden", "important");
        }
        if (containerEl) {
          containerEl.style.setProperty("width", "100%", "important");
          containerEl.style.setProperty("height", "100%", "important");
        }
        if (!dockResizeBound && pWin && typeof pWin.addEventListener === "function") {
          dockResizeBound = true;
          let rTimer = null;
          pWin.addEventListener("resize", () => {
            if (rTimer) clearTimeout(rTimer);
            rTimer = setTimeout(() => {
              if (dockMode !== "float") applyDockMode(dockMode, false);
            }, 120);
          });
        }
      }
    } catch (_e) {
      // Cross-origin preview fallback: silently keep default window
    }
  }

  function loadDockPreference() {
    let saved = "";
    try { saved = localStorage.getItem(DOCK_KEY) || ""; } catch (_e) {}
    const eff = (saved === "float" || saved === "narrow" || saved === "right") ? saved : "right";
    applyDockMode(eff, false);
    // Re-apply after EasyEDA Pro finishes its initial modal centering pass
    setTimeout(() => { if (dockMode !== "float") applyDockMode(dockMode, false); }, 250);
    setTimeout(() => { if (dockMode !== "float") applyDockMode(dockMode, false); }, 850);
  }

  // -------------------------------------------------------------------------
  // Live Reverse-RPC Worker (JLC Library + 5 Realtime Canvas Eye/Hand Primitives)
  // -------------------------------------------------------------------------
  let rpcLoopGen = 0;
  let rpcLoopRunning = false;
  let rpcHandledCount = 0;
  let jlcBridgeOnline = false;
  let jlcBridgeText = "立创库待机";
  const rpcHighlightedNetColors = new Map();

  function updateBridgeSummaryUi() {
    const conn = isEngineConnected();
    const engEl = el("bridgeEngineStatus");
    const rpcEl = el("bridgeRpcStatus");
    const openBtn = el("btnBridgeOpenSettings");
    const pill = el("jlcBridgePill");
    const effModel = String(copilotCfg.proxyModel || proxyActiveModel || "").trim();

    if (engEl) {
      engEl.textContent = conn
        ? ("本机引擎：已配对 · " + (effModel ? formatShortModelLabel(effModel) : "Studio"))
        : "本机引擎：未配对（纯离线工具照常可用）";
    }
    if (rpcEl) {
      rpcEl.classList.toggle("online", Boolean(conn && jlcBridgeOnline));
      if (!conn) {
        rpcEl.textContent = "反向 RPC 未配对";
      } else if (jlcBridgeOnline) {
        rpcEl.textContent = rpcHandledCount > 0
          ? ("反向 RPC 就绪 · 已响应 " + rpcHandledCount + " 次")
          : "反向 RPC 就绪 · 待命中";
      } else {
        rpcEl.textContent = jlcBridgeText || "反向 RPC 待机";
      }
    }
    if (openBtn) {
      openBtn.textContent = conn ? "切换模型 / 设置" : "配对本机引擎";
    }
    if (pill) {
      pill.classList.toggle("online", Boolean(jlcBridgeOnline));
      pill.textContent = jlcBridgeOnline
        ? (rpcHandledCount > 0 ? ("立创库/RPC · " + rpcHandledCount + "次") : (jlcBridgeText || "立创库/RPC就绪"))
        : (jlcBridgeText || "立创库待机");
    }
  }

  function setJlcBridgeStatus(online, text) {
    jlcBridgeOnline = Boolean(online);
    jlcBridgeText = text || (online ? "立创库/RPC就绪" : "立创库待机");
    updateBridgeSummaryUi();
  }

  function isPrimitiveLocked(obj) {
    if (!obj) return false;
    return Boolean(
      safeGet(obj, "getState_Locked", "locked", false)
      || safeGet(obj, "getState_Lock", "lock", false)
      || safeGet(obj, "getState_IsLocked", "isLocked", false)
    );
  }

  async function readActiveCopperLayers() {
    let rawLayers = [];
    let layerCount = 2;
    if (EDA && EDA.pcb_Layer) {
      if (typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
        try {
          const n = Number(await Promise.resolve(EDA.pcb_Layer.getTheNumberOfCopperLayers()));
          if (Number.isInteger(n) && n >= 2) layerCount = n;
        } catch (_e) {}
      }
      if (typeof EDA.pcb_Layer.getAllLayers === "function") {
        try {
          const ls = await Promise.resolve(EDA.pcb_Layer.getAllLayers());
          if (Array.isArray(ls)) rawLayers = ls;
        } catch (_e) {}
      }
    }
    const activeCopperLayers = Core.normalizeCopperLayers(rawLayers, layerCount);
    const effectiveCount = Math.max(layerCount, activeCopperLayers.length);
    return { layerCount: effectiveCount, activeCopperLayers, rawLayers };
  }

  async function readAllBoardNets() {
    const netSet = new Set();
    if (EDA && EDA.pcb_Net) {
      const fn = typeof EDA.pcb_Net.getAllNetsName === "function"
        ? EDA.pcb_Net.getAllNetsName
        : (typeof EDA.pcb_Net.getAllNetName === "function" ? EDA.pcb_Net.getAllNetName : null);
      if (fn) {
        try {
          const arr = (await Promise.resolve(fn.call(EDA.pcb_Net))) || [];
          for (const n of arr) {
            const s = String(n || "").trim();
            if (s) netSet.add(s);
          }
        } catch (_e) {}
      }
    }
    return Array.from(netSet);
  }

  async function readSelectionSummary(docKind) {
    if (!EDA) return [];
    const ctrl = docKind === "pcb" ? EDA.pcb_SelectControl : (docKind === "sch" ? EDA.sch_SelectControl : null);
    if (!ctrl) return [];
    let prims = [];
    try {
      if (typeof ctrl.getAllSelectedPrimitives === "function") {
        prims = (await Promise.resolve(ctrl.getAllSelectedPrimitives())) || [];
      } else if (typeof ctrl.getSelectedPrimitives === "function") {
        prims = (await Promise.resolve(ctrl.getSelectedPrimitives())) || [];
      }
    } catch (_e) {
      prims = [];
    }
    return (Array.isArray(prims) ? prims : []).slice(0, 32).map((p) => ({
      primitive_id: String(safeGet(p, "getState_PrimitiveId", "primitiveId", "") || ""),
      designator: String(safeGet(p, "getState_Designator", "designator", "") || ""),
      net: String(safeGet(p, "getState_Net", "net", "") || ""),
      layer_id: Number(safeGet(p, "getState_Layer", "layer", 0)) || null,
      locked: isPrimitiveLocked(p),
    }));
  }

  async function readLivePcbSnapshot(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const st = await detectActiveDocState();
    const { layerCount, activeCopperLayers } = await readActiveCopperLayers();
    const { bbox, comps } = await readPcbOutlineAndComps();
    const compList = [];
    const compByDes = {};
    for (const c of comps || []) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      const pid = String(safeGet(c, "getState_PrimitiveId", "primitiveId", "") || "");
      const rec = {
        designator: des,
        primitive_id: pid,
        x_mil: Core.roundMil(safeGet(c, "getState_X", "x", 0)),
        y_mil: Core.roundMil(safeGet(c, "getState_Y", "y", 0)),
        angle: Core.roundDeg(safeGet(c, "getState_Rotation", "rotation", 0)),
        layer_id: Number(safeGet(c, "getState_Layer", "layer", 1)),
        locked: isPrimitiveLocked(c),
        footprint: String(safeGet(c, "getState_FootprintName", "footprintName", "") || ""),
        value: String(safeGet(c, "getState_Name", "name", "") || ""),
      };
      compList.push(rec);
      if (des) compByDes[des] = rec;
    }

    const padList = [];
    let padsReadDirect = false;
    if (EDA && EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
      try {
        const rawPads = (await Promise.resolve(EDA.pcb_PrimitivePad.getAll())) || [];
        if (Array.isArray(rawPads) && rawPads.length) {
          padsReadDirect = true;
          for (const pd of rawPads) {
            padList.push({
              designator: String(safeGet(pd, "getState_Designator", "designator", safeGet(pd, "getState_ComponentDesignator", "componentDesignator", "")) || "").trim(),
              pad_num: String(safeGet(pd, "getState_PadNumber", "padNumber", safeGet(pd, "getState_Number", "number", "")) || "").trim(),
              primitive_id: String(safeGet(pd, "getState_PrimitiveId", "primitiveId", "") || ""),
              net: String(safeGet(pd, "getState_Net", "net", "") || ""),
              layer_id: Number(safeGet(pd, "getState_Layer", "layer", 1)),
              x_mil: Core.roundMil(safeGet(pd, "getState_X", "x", 0)),
              y_mil: Core.roundMil(safeGet(pd, "getState_Y", "y", 0)),
            });
          }
        }
      } catch (_e) {}
    }
    if (!padsReadDirect && EDA && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId === "function") {
      for (let i = 0; i < compList.length; i += 20) {
        const chunk = compList.slice(i, i + 20);
        await Promise.all(chunk.map(async (c) => {
          if (!c.primitive_id) return;
          try {
            const rawPins = (await Promise.resolve(EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(c.primitive_id))) || [];
            for (const p of rawPins) {
              padList.push({
                designator: c.designator,
                pad_num: String(safeGet(p, "getState_PadNumber", "padNumber", safeGet(p, "getState_Number", "number", "")) || "").trim(),
                primitive_id: String(safeGet(p, "getState_PrimitiveId", "primitiveId", "") || ""),
                net: String(safeGet(p, "getState_Net", "net", "") || ""),
                layer_id: Number(safeGet(p, "getState_Layer", "layer", c.layer_id)),
                x_mil: Core.roundMil(safeGet(p, "getState_X", "x", 0)),
                y_mil: Core.roundMil(safeGet(p, "getState_Y", "y", 0)),
              });
            }
          } catch (_e) {}
        }));
      }
    }

    const trackList = [];
    const trackById = {};
    if (EDA && EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
      try {
        const rawLines = (await Promise.resolve(EDA.pcb_PrimitiveLine.getAll())) || [];
        for (const ln of rawLines) {
          const pid = String(safeGet(ln, "getState_PrimitiveId", "primitiveId", "") || "");
          const rec = {
            id: pid,
            primitive_id: pid,
            net: String(safeGet(ln, "getState_Net", "net", "") || ""),
            layer_id: Number(safeGet(ln, "getState_Layer", "layer", 1)),
            width_mil: Core.roundMil(safeGet(ln, "getState_LineWidth", "lineWidth", 0)),
            x1: Core.roundMil(safeGet(ln, "getState_StartX", "startX", 0)),
            y1: Core.roundMil(safeGet(ln, "getState_StartY", "startY", 0)),
            x2: Core.roundMil(safeGet(ln, "getState_EndX", "endX", 0)),
            y2: Core.roundMil(safeGet(ln, "getState_EndY", "endY", 0)),
            locked: isPrimitiveLocked(ln),
          };
          trackList.push(rec);
          if (pid) trackById[pid] = rec;
        }
      } catch (_e) {}
    }

    const viaList = [];
    const viaById = {};
    if (EDA && EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function") {
      try {
        const rawVias = (await Promise.resolve(EDA.pcb_PrimitiveVia.getAll())) || [];
        for (const v of rawVias) {
          const pid = String(safeGet(v, "getState_PrimitiveId", "primitiveId", "") || "");
          const rec = {
            id: pid,
            primitive_id: pid,
            net: String(safeGet(v, "getState_Net", "net", "") || ""),
            x_mil: Core.roundMil(safeGet(v, "getState_X", "x", 0)),
            y_mil: Core.roundMil(safeGet(v, "getState_Y", "y", 0)),
            od_mil: Core.roundMil(safeGet(v, "getState_Diameter", "diameter", 0)),
            drill_mil: Core.roundMil(safeGet(v, "getState_HoleDiameter", "holeDiameter", 0)),
            locked: isPrimitiveLocked(v),
          };
          viaList.push(rec);
          if (pid) viaById[pid] = rec;
        }
      } catch (_e) {}
    }

    const ratlines = [];
    let ratlineTotal = st.ratCount || 0;
    if (o.includeRatlines && EDA && EDA.pcb_Document && typeof EDA.pcb_Document.getRatlines === "function") {
      try {
        const rl = await Promise.resolve(EDA.pcb_Document.getRatlines({ pageSize: 500 }));
        if (rl && Number.isFinite(Number(rl.total))) ratlineTotal = Number(rl.total);
        const rows = (rl && Array.isArray(rl.data)) ? rl.data : (Array.isArray(rl) ? rl : []);
        for (const item of rows) {
          const s = item && (item.start || item.from || {});
          const e = item && (item.end || item.to || {});
          ratlines.push({
            net: String((item && (item.net || item.netName)) || ""),
            x1: Core.roundMil(item.startX != null ? item.startX : (s.x != null ? s.x : 0)),
            y1: Core.roundMil(item.startY != null ? item.startY : (s.y != null ? s.y : 0)),
            x2: Core.roundMil(item.endX != null ? item.endX : (e.x != null ? e.x : 0)),
            y2: Core.roundMil(item.endY != null ? item.endY : (e.y != null ? e.y : 0)),
            from_pin: String((item && (item.fromPin || item.startPin)) || ""),
            to_pin: String((item && (item.toPin || item.endPin)) || ""),
          });
        }
      } catch (_e) {}
    }

    const netSet = new Set(await readAllBoardNets());
    padList.forEach((p) => { if (p.net) netSet.add(p.net); });
    trackList.forEach((t) => { if (t.net) netSet.add(t.net); });
    viaList.forEach((v) => { if (v.net) netSet.add(v.net); });
    const nets = Array.from(netSet).sort();
    const bboxMil = bbox
      ? [Core.roundMil(bbox.minX), Core.roundMil(bbox.minY), Core.roundMil(bbox.maxX), Core.roundMil(bbox.maxY)]
      : null;

    return {
      doc_type: st.kind,
      doc_name: st.docName,
      layerCount,
      activeCopperLayers,
      bboxMil,
      nets,
      components: compList,
      pads: padList,
      tracks: trackList,
      vias: viaList,
      ratlines,
      ratlineTotal,
      boardMeta: {
        docType: st.kind,
        layerCount,
        activeCopperLayers,
        nets,
        components: compByDes,
        tracks: trackById,
        vias: viaById,
      },
    };
  }

  async function applyNetColorBestEffort(netName, hexColor) {
    const methods = [];
    if (!EDA || !EDA.pcb_Net) return { ok: false, methods };
    if (!hexColor) {
      if (typeof EDA.pcb_Net.clearNetColor === "function") {
        await Promise.resolve(EDA.pcb_Net.clearNetColor(netName));
        methods.push("pcb_Net.clearNetColor");
        return { ok: true, methods };
      }
      if (typeof EDA.pcb_Net.resetNetColor === "function") {
        await Promise.resolve(EDA.pcb_Net.resetNetColor(netName));
        methods.push("pcb_Net.resetNetColor");
        return { ok: true, methods };
      }
      if (typeof EDA.pcb_Net.setNetColor === "function") {
        await Promise.resolve(EDA.pcb_Net.setNetColor(netName, null));
        methods.push("pcb_Net.setNetColor(null)");
        return { ok: true, methods };
      }
      return { ok: false, methods };
    }
    const rgba = Core.hexToRgba(hexColor);
    if (typeof EDA.pcb_Net.setNetColor === "function") {
      try {
        await Promise.resolve(EDA.pcb_Net.setNetColor(netName, hexColor));
        methods.push("pcb_Net.setNetColor");
        return { ok: true, methods };
      } catch (_errHex) {
        if (rgba) {
          await Promise.resolve(EDA.pcb_Net.setNetColor(netName, rgba));
          methods.push("pcb_Net.setNetColor(rgba)");
          return { ok: true, methods };
        }
      }
    }
    return { ok: false, methods };
  }

  async function readNetColorBestEffort(netName) {
    if (!EDA || !EDA.pcb_Net) return null;
    if (typeof EDA.pcb_Net.getNetColor === "function") {
      try {
        return await Promise.resolve(EDA.pcb_Net.getNetColor(netName));
      } catch (_e) {}
    }
    return null;
  }

  async function rpcCanvasInspectBoard(_params) {
    const st = await detectActiveDocState();
    const selected = await readSelectionSummary(st.kind);
    if (st.kind !== "pcb") {
      return {
        ok: true,
        doc_type: st.kind,
        doc_name: st.docName,
        layer_count: 0,
        active_copper_layers: [],
        bbox_mil: null,
        counts: {
          components: st.compCount || 0,
          pads: 0,
          tracks: 0,
          vias: 0,
          ratlines: 0,
        },
        selected,
        units: { coords: "mil", angle: "ccw_deg" },
      };
    }
    const snap = await readLivePcbSnapshot({ includeRatlines: false });
    return {
      ok: true,
      doc_type: "pcb",
      doc_name: snap.doc_name,
      layer_count: snap.layerCount,
      active_copper_layers: snap.activeCopperLayers,
      bbox_mil: snap.bboxMil,
      counts: {
        components: snap.components.length,
        pads: snap.pads.length,
        tracks: snap.tracks.length,
        vias: snap.vias.length,
        ratlines: snap.ratlineTotal,
        nets: snap.nets.length,
      },
      selected,
      units: { coords: "mil", angle: "ccw_deg" },
    };
  }

  async function rpcCanvasQuerySignal(params) {
    const check = Core.validateSignalQueryParams(params);
    if (!check.ok) {
      return { ok: false, error: "INVALID_SIGNAL_QUERY", errors: check.errors };
    }
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, error: guard.code, message: guard.error };
    const snap = await readLivePcbSnapshot({ includeRatlines: true });
    return Core.buildSignalQueryResult(snap, params);
  }

  async function rpcCanvasHighlightNets(params) {
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, error: guard.code, message: guard.error };
    const boardNets = await readAllBoardNets();
    const spec = Core.normalizeHighlightNetsSpec(params, boardNets.length ? boardNets : null);
    if (!spec.ok) {
      return { ok: false, error: "INVALID_HIGHLIGHT_SPEC", errors: spec.errors };
    }

    const appliedMethods = [];
    if (spec.clear) {
      const restoredNets = [];
      if (EDA.pcb_Net && typeof EDA.pcb_Net.unhighlightAllNets === "function") {
        await Promise.resolve(EDA.pcb_Net.unhighlightAllNets());
        appliedMethods.push("pcb_Net.unhighlightAllNets");
      }
      for (const [netName, prevColor] of rpcHighlightedNetColors.entries()) {
        try {
          const r = await applyNetColorBestEffort(netName, prevColor || null);
          if (r.ok) restoredNets.push(netName);
        } catch (_e) {}
      }
      rpcHighlightedNetColors.clear();
      if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
        await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers());
        appliedMethods.push("dmt_EditorControl.removeIndicatorMarkers");
      }
      if (EDA.pcb_SelectControl && typeof EDA.pcb_SelectControl.clearSelected === "function") {
        await Promise.resolve(EDA.pcb_SelectControl.clearSelected());
        appliedMethods.push("pcb_SelectControl.clearSelected");
      }
      return {
        ok: true,
        cleared: true,
        restored_nets: restoredNets,
        applied_methods: appliedMethods,
      };
    }

    const highlightedNets = [];
    const colorsApplied = {};
    if (spec.colorGroups.length) {
      if (EDA.pcb_Net && typeof EDA.pcb_Net.unhighlightAllNets === "function") {
        await Promise.resolve(EDA.pcb_Net.unhighlightAllNets());
      }
      let snapForMarkers = null;
      const canDrawMarkers = Boolean(EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.generateIndicatorMarkers === "function");
      if (canDrawMarkers) {
        snapForMarkers = await readLivePcbSnapshot({ includeRatlines: false });
      }
      for (const grp of spec.colorGroups) {
        colorsApplied[grp.hex] = grp.nets.slice();
        const markers = [];
        for (const netName of grp.nets) {
          highlightedNets.push(netName);
          if (!rpcHighlightedNetColors.has(netName)) {
            const prev = await readNetColorBestEffort(netName);
            rpcHighlightedNetColors.set(netName, prev);
          }
          const colorRes = await applyNetColorBestEffort(netName, grp.hex);
          for (const m of colorRes.methods) {
            if (!appliedMethods.includes(m)) appliedMethods.push(m);
          }
          if (EDA.pcb_Net && typeof EDA.pcb_Net.highlightNet === "function") {
            await Promise.resolve(EDA.pcb_Net.highlightNet(netName));
            if (!appliedMethods.includes("pcb_Net.highlightNet")) appliedMethods.push("pcb_Net.highlightNet");
          }
          if (snapForMarkers) {
            for (const pd of snapForMarkers.pads) {
              if (pd.net === netName && markers.length < 48) {
                markers.push({ type: "circle", x: pd.x_mil, y: pd.y_mil, radius: 32 });
              }
            }
          }
        }
        if (canDrawMarkers && markers.length && grp.rgba) {
          await Promise.resolve(
            EDA.dmt_EditorControl.generateIndicatorMarkers(markers, { r: grp.rgba.r, g: grp.rgba.g, b: grp.rgba.b, alpha: 0.9 })
          );
          if (!appliedMethods.includes("dmt_EditorControl.generateIndicatorMarkers")) {
            appliedMethods.push("dmt_EditorControl.generateIndicatorMarkers");
          }
        }
      }
    }

    const focusedRefs = [];
    const missingRefs = [];
    if (spec.focusRefs.length) {
      const comps = (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function")
        ? ((await Promise.resolve(EDA.pcb_PrimitiveComponent.getAll())) || [])
        : [];
      const foundByUpper = new Map();
      for (const c of comps) {
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
        if (des) foundByUpper.set(des.toUpperCase(), c);
      }
      const ids = [];
      for (const ref of spec.focusRefs) {
        const c = foundByUpper.get(ref.toUpperCase());
        if (c) {
          const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
          if (pid) ids.push(pid);
          focusedRefs.push(ref);
        } else {
          missingRefs.push(ref);
        }
      }
      if (ids.length && EDA.pcb_SelectControl && typeof EDA.pcb_SelectControl.doSelectPrimitives === "function") {
        if (typeof EDA.pcb_SelectControl.clearSelected === "function") {
          await Promise.resolve(EDA.pcb_SelectControl.clearSelected());
        }
        await Promise.resolve(EDA.pcb_SelectControl.doSelectPrimitives(ids));
        appliedMethods.push("pcb_SelectControl.doSelectPrimitives");
        if (!spec.bboxMil && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
          await Promise.resolve(EDA.dmt_EditorControl.zoomToSelectedPrimitives());
          appliedMethods.push("dmt_EditorControl.zoomToSelectedPrimitives");
        }
      }
    }

    if (spec.bboxMil && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToRegion === "function") {
      const [x1, y1, x2, y2] = spec.bboxMil;
      await Promise.resolve(EDA.dmt_EditorControl.zoomToRegion(x1, x2, y2, y1));
      appliedMethods.push("dmt_EditorControl.zoomToRegion");
    }

    return {
      ok: true,
      cleared: false,
      highlighted_nets: Array.from(new Set(highlightedNets)),
      colors_applied: colorsApplied,
      focused_refs: focusedRefs,
      missing_refs: missingRefs,
      bbox_mil: spec.bboxMil,
      applied_methods: appliedMethods,
    };
  }

  async function _normalizeCapturedImageResult(rawImg) {
    if (!rawImg) return null;
    if (typeof rawImg === "string") {
      const s = rawImg.trim();
      if (s.startsWith("data:image/")) {
        const comma = s.indexOf(",");
        const header = s.slice(5, comma);
        const mime = header.split(";")[0] || "image/png";
        const b64 = comma > 0 ? s.slice(comma + 1) : "";
        if (b64.length > 32) return { mime_type: mime, base64: b64, data_url: s };
      }
      return null;
    }
    if (typeof Blob !== "undefined" && rawImg instanceof Blob && rawImg.size > 32) {
      const bytes = new Uint8Array(await rawImg.arrayBuffer());
      const mime = rawImg.type || "image/png";
      const b64 = bytesToBase64Chunked(bytes);
      return { mime_type: mime, base64: b64, data_url: "data:" + mime + ";base64," + b64 };
    }
    if (rawImg instanceof ArrayBuffer && rawImg.byteLength > 32) {
      const bytes = new Uint8Array(rawImg);
      const b64 = bytesToBase64Chunked(bytes);
      return { mime_type: "image/png", base64: b64, data_url: "data:image/png;base64," + b64 };
    }
    if (rawImg && typeof rawImg === "object" && typeof rawImg.dataUrl === "string") {
      return _normalizeCapturedImageResult(rawImg.dataUrl);
    }
    return null;
  }

  async function rpcCanvasCaptureViewport(params) {
    const spec = Core.validateCaptureViewportParams(params);
    if (!spec.ok) {
      return { ok: false, error: "INVALID_CAPTURE_PARAMS", errors: spec.errors };
    }
    const st = await detectActiveDocState();
    if (!st.hasHost || (st.kind !== "pcb" && st.kind !== "sch")) {
      return { ok: false, error: "NO_ACTIVE_DOCUMENT", reason: "No active PCB or schematic document open in EasyEDA Pro." };
    }

    const savedLayerVis = [];
    let activeLayersBefore = [];
    let currentBbox = spec.bboxMil;
    if (st.kind === "pcb") {
      const layerInfo = await readActiveCopperLayers();
      activeLayersBefore = layerInfo.activeCopperLayers.map((l) => l.layer_id);
      for (const rawL of layerInfo.rawLayers || []) {
        const lid = Number(rawL && (rawL.id != null ? rawL.id : rawL.layerId));
        if (Number.isInteger(lid) && rawL && rawL.visible !== undefined) {
          savedLayerVis.push({ id: lid, visible: Boolean(rawL.visible) });
        }
      }
      if (!currentBbox) {
        const { bbox } = await readPcbOutlineAndComps();
        if (bbox) {
          currentBbox = [Core.roundMil(bbox.minX), Core.roundMil(bbox.minY), Core.roundMil(bbox.maxX), Core.roundMil(bbox.maxY)];
        }
      }
    }

    let savedViewport = null;
    if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.getCurrentViewport === "function") {
      try { savedViewport = await Promise.resolve(EDA.dmt_EditorControl.getCurrentViewport()); } catch (_e) {}
    }

    let captured = null;
    let captureMethod = "";
    let viewRestored = false;
    try {
      if (st.kind === "pcb" && spec.visibleLayers && EDA.pcb_Layer && typeof EDA.pcb_Layer.setLayerVisible === "function") {
        const visSet = new Set(spec.visibleLayers);
        for (const lv of savedLayerVis) {
          await Promise.resolve(EDA.pcb_Layer.setLayerVisible(lv.id, visSet.has(lv.id)));
        }
      }
      if (spec.focusRefs.length) {
        await locateDesignatorsOnCanvas(spec.focusRefs);
      }
      if (spec.bboxMil && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToRegion === "function") {
        const [x1, y1, x2, y2] = spec.bboxMil;
        await Promise.resolve(EDA.dmt_EditorControl.zoomToRegion(x1, x2, y2, y1));
      }
      await new Promise((r) => setTimeout(r, 120));

      const probes = [
        ["dmt_EditorControl.getCurrentDocumentScreenshot", () => EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.getCurrentDocumentScreenshot === "function" ? EDA.dmt_EditorControl.getCurrentDocumentScreenshot() : null],
        ["dmt_EditorControl.captureViewport", () => EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.captureViewport === "function" ? EDA.dmt_EditorControl.captureViewport() : null],
        ["dmt_EditorControl.exportImage", () => EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.exportImage === "function" ? EDA.dmt_EditorControl.exportImage("png") : null],
        ["pcb_Document.exportImage", () => EDA.pcb_Document && typeof EDA.pcb_Document.exportImage === "function" ? EDA.pcb_Document.exportImage("png") : null],
        ["pcb_Document.getViewportImage", () => EDA.pcb_Document && typeof EDA.pcb_Document.getViewportImage === "function" ? EDA.pcb_Document.getViewportImage() : null],
        ["sys_FileManager.getImageFile", () => EDA.sys_FileManager && typeof EDA.sys_FileManager.getImageFile === "function" ? EDA.sys_FileManager.getImageFile("viewport", "png") : null],
      ];
      for (const [label, fn] of probes) {
        try {
          const res = await Promise.resolve(fn());
          const norm = await _normalizeCapturedImageResult(res);
          if (norm) {
            captured = norm;
            captureMethod = label;
            break;
          }
        } catch (_e) {}
      }
    } finally {
      if (spec.restoreView) {
        try {
          if (st.kind === "pcb" && savedLayerVis.length && EDA.pcb_Layer && typeof EDA.pcb_Layer.setLayerVisible === "function") {
            for (const lv of savedLayerVis) {
              await Promise.resolve(EDA.pcb_Layer.setLayerVisible(lv.id, lv.visible));
            }
          }
          if (savedViewport && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToRegion === "function") {
            const x1 = Number(savedViewport.minX != null ? savedViewport.minX : savedViewport.left);
            const x2 = Number(savedViewport.maxX != null ? savedViewport.maxX : savedViewport.right);
            const y2 = Number(savedViewport.maxY != null ? savedViewport.maxY : savedViewport.top);
            const y1 = Number(savedViewport.minY != null ? savedViewport.minY : savedViewport.bottom);
            if ([x1, x2, y1, y2].every(Number.isFinite) && x2 > x1 && y2 > y1) {
              await Promise.resolve(EDA.dmt_EditorControl.zoomToRegion(x1, x2, y2, y1));
            }
          } else if (spec.bboxMil && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToAllPrimitives === "function") {
            await Promise.resolve(EDA.dmt_EditorControl.zoomToAllPrimitives());
          }
          viewRestored = true;
        } catch (_e) {
          viewRestored = false;
        }
      }
    }

    const effLayers = spec.visibleLayers || activeLayersBefore;
    if (!captured) {
      return {
        ok: false,
        unsupported: true,
        reason: "Current EasyEDA Pro host version does not expose a canvas image capture/export API.",
        fallback_hint: "Use `agent-eda client-verify` / native desktop viewport screenshot for real rendered captures, or `signal --views` for locator-only overlays.",
        doc_type: st.kind,
        doc_name: st.docName,
        bbox_mil: currentBbox,
        visible_layers: effLayers,
        view_restored: viewRestored,
      };
    }

    return {
      ok: true,
      doc_type: st.kind,
      doc_name: st.docName,
      mime_type: captured.mime_type,
      base64: captured.base64,
      data_url: captured.data_url,
      capture_method: captureMethod,
      bbox_mil: currentBbox,
      visible_layers: effLayers,
      view_restored: viewRestored,
    };
  }

  async function rpcCanvasApplyExplicitPatch(params) {
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, error: guard.code, message: guard.error };

    const beforeSnap = await readLivePcbSnapshot({ includeRatlines: false });
    const preflight = Core.preflightValidateCanvasEdit(beforeSnap.boardMeta, params);
    if (!preflight.ok) {
      return {
        ok: false,
        error: "PREFLIGHT_FAILED",
        errors: preflight.errors,
        limits: preflight.limits,
      };
    }

    const p = params && typeof params === "object" ? params : {};
    if (p.dry_run === true) {
      return {
        ok: true,
        dry_run: true,
        preflight,
        planned_counts: {
          placements: p.placements ? Object.keys(p.placements).length : 0,
          tracks: Array.isArray(p.tracks) ? p.tracks.length : 0,
          vias: Array.isArray(p.vias) ? p.vias.length : 0,
          colors: p.colors ? Object.keys(p.colors).length : 0,
          remove_track_ids: Array.isArray(p.remove_track_ids) ? p.remove_track_ids.length : 0,
          remove_via_ids: Array.isArray(p.remove_via_ids) ? p.remove_via_ids.length : 0,
        },
        units: { coords: "mil", angle: "ccw_deg" },
      };
    }

    const entry = await beginTxn("显式补丁落笔 (RPC)");
    const appliedPlan = {
      placements: {},
      added_track_ids: [],
      added_via_ids: [],
      removed_track_ids: [],
      removed_via_ids: [],
      colors: {},
    };

    try {
      // 1. Delete requested tracks (record snapshots first for full rollback)
      if (Array.isArray(p.remove_track_ids) && p.remove_track_ids.length) {
        if (!EDA.pcb_PrimitiveLine || typeof EDA.pcb_PrimitiveLine.delete !== "function") {
          throw new Error("Host API pcb_PrimitiveLine.delete is unavailable");
        }
        for (const tid of p.remove_track_ids) {
          const prevTr = beforeSnap.boardMeta.tracks[tid];
          if (prevTr) {
            entry.removedTracks.push({
              id: tid,
              net: prevTr.net,
              layer_id: prevTr.layer_id,
              x1: prevTr.x1,
              y1: prevTr.y1,
              x2: prevTr.x2,
              y2: prevTr.y2,
              width_mil: prevTr.width_mil,
            });
          }
        }
        await Promise.resolve(EDA.pcb_PrimitiveLine.delete(p.remove_track_ids));
        appliedPlan.removed_track_ids = p.remove_track_ids.slice();
      }

      // 2. Delete requested vias (record snapshots first for full rollback)
      if (Array.isArray(p.remove_via_ids) && p.remove_via_ids.length) {
        if (!EDA.pcb_PrimitiveVia || typeof EDA.pcb_PrimitiveVia.delete !== "function") {
          throw new Error("Host API pcb_PrimitiveVia.delete is unavailable");
        }
        for (const vid of p.remove_via_ids) {
          const prevVia = beforeSnap.boardMeta.vias[vid];
          if (prevVia) {
            entry.removedVias.push({
              id: vid,
              net: prevVia.net,
              x_mil: prevVia.x_mil,
              y_mil: prevVia.y_mil,
              drill_mil: prevVia.drill_mil,
              od_mil: prevVia.od_mil,
            });
          }
        }
        await Promise.resolve(EDA.pcb_PrimitiveVia.delete(p.remove_via_ids));
        appliedPlan.removed_via_ids = p.remove_via_ids.slice();
      }

      // 3. Apply explicit placements
      if (p.placements && typeof p.placements === "object") {
        if (!EDA.pcb_PrimitiveComponent || typeof EDA.pcb_PrimitiveComponent.modify !== "function") {
          throw new Error("Host API pcb_PrimitiveComponent.modify is unavailable");
        }
        for (const [ref, spec] of Object.entries(p.placements)) {
          const cur = beforeSnap.boardMeta.components[ref];
          const nextX = spec.pos_mil !== undefined ? Core.roundMil(spec.pos_mil[0]) : cur.x_mil;
          const nextY = spec.pos_mil !== undefined ? Core.roundMil(spec.pos_mil[1]) : cur.y_mil;
          const nextAngle = spec.angle !== undefined ? Core.roundDeg(spec.angle) : cur.angle;
          const nextLayer = spec.layer_id !== undefined ? Number(spec.layer_id) : cur.layer_id;
          entry.compMoves.push({
            pid: cur.primitive_id,
            designator: ref,
            x: cur.x_mil,
            y: cur.y_mil,
            rotation: cur.angle,
            layer: cur.layer_id,
          });
          entry.modifiedRefs.push(ref);
          const modRes = await Promise.resolve(
            EDA.pcb_PrimitiveComponent.modify(cur.primitive_id, {
              x: nextX,
              y: nextY,
              rotation: nextAngle,
              layer: nextLayer,
            })
          );
          if (modRes === false) {
            throw new Error("Failed to modify component placement for " + ref);
          }
          appliedPlan.placements[ref] = { x_mil: nextX, y_mil: nextY, angle: nextAngle, layer_id: nextLayer };
        }
      }

      // 4. Create explicit copper track segments
      if (Array.isArray(p.tracks) && p.tracks.length) {
        if (!EDA.pcb_PrimitiveLine || typeof EDA.pcb_PrimitiveLine.create !== "function") {
          throw new Error("Host API pcb_PrimitiveLine.create is unavailable");
        }
        for (const tr of p.tracks) {
          const widthMil = Core.roundMil(tr.width_mil);
          for (let i = 0; i < tr.points_mil.length - 1; i += 1) {
            const x1 = Core.roundMil(tr.points_mil[i][0]);
            const y1 = Core.roundMil(tr.points_mil[i][1]);
            const x2 = Core.roundMil(tr.points_mil[i + 1][0]);
            const y2 = Core.roundMil(tr.points_mil[i + 1][1]);
            const created = await Promise.resolve(
              EDA.pcb_PrimitiveLine.create(tr.net, tr.layer_id, x1, y1, x2, y2, widthMil)
            );
            const cid = String(safeGet(created, "getState_PrimitiveId", "primitiveId", "") || "");
            if (!created || !cid) {
              throw new Error("Host pcb_PrimitiveLine.create failed for net " + tr.net);
            }
            entry.createdLineIds.push(cid);
            appliedPlan.added_track_ids.push(cid);
          }
        }
      }

      // 5. Create explicit vias
      if (Array.isArray(p.vias) && p.vias.length) {
        if (!EDA.pcb_PrimitiveVia || typeof EDA.pcb_PrimitiveVia.create !== "function") {
          throw new Error("Host API pcb_PrimitiveVia.create is unavailable");
        }
        for (const v of p.vias) {
          const vx = Core.roundMil(v.pos_mil[0]);
          const vy = Core.roundMil(v.pos_mil[1]);
          const drillMil = Core.roundMil(v.drill_mil);
          const odMil = Core.roundMil(v.od_mil);
          const created = await Promise.resolve(
            EDA.pcb_PrimitiveVia.create(v.net, vx, vy, drillMil, odMil)
          );
          const vid = String(safeGet(created, "getState_PrimitiveId", "primitiveId", "") || "");
          if (!created || !vid) {
            throw new Error("Host pcb_PrimitiveVia.create failed for net " + v.net);
          }
          entry.createdViaIds.push(vid);
          appliedPlan.added_via_ids.push(vid);
        }
      }

      // 6. Apply net colors
      if (p.colors && typeof p.colors === "object") {
        for (const [netName, hexColor] of Object.entries(p.colors)) {
          const prevColor = await readNetColorBestEffort(netName);
          entry.netColorEdits.push({ net: netName, prevColor });
          const colorRes = await applyNetColorBestEffort(netName, hexColor.toLowerCase());
          if (!colorRes.ok) {
            throw new Error("Host API does not support setting net color for " + netName);
          }
          appliedPlan.colors[netName] = hexColor.toLowerCase();
        }
      }

      await commitTxn(entry);
    } catch (writeErr) {
      const rb = await revertUndoEntry(entry);
      return {
        ok: false,
        error: "WRITE_FAILED_ROLLED_BACK",
        message: String((writeErr && writeErr.message) || writeErr),
        rolled_back: Boolean(rb && rb.ok),
        rollback_detail: rb,
      };
    }

    const afterSnap = await readLivePcbSnapshot({ includeRatlines: false });
    const readbackDiff = Core.computePatchReadbackDiff(beforeSnap, afterSnap, appliedPlan);
    return {
      ok: true,
      txn_id: entry.txnId,
      applied: appliedPlan,
      readback_diff: readbackDiff,
      units: { coords: "mil", angle: "ccw_deg" },
    };
  }

  function rankJlcDevices(items, reqLcsc) {
    const upReq = String(reqLcsc || "").toUpperCase();
    return items.slice().sort((a, b) => {
      const aL = String((a && a.supplierId) || (a && a.otherProperty && a.otherProperty["Supplier Part"]) || "").toUpperCase();
      const bL = String((b && b.supplierId) || (b && b.otherProperty && b.otherProperty["Supplier Part"]) || "").toUpperCase();
      const aEx = upReq && aL === upReq ? 0 : 1;
      const bEx = upReq && bL === upReq ? 0 : 1;
      if (aEx !== bEx) return aEx - bEx;
      const aC99 = /^C99\d{6,}$/.test(aL) ? 1 : 0;
      const bC99 = /^C99\d{6,}$/.test(bL) ? 1 : 0;
      return aC99 - bC99;
    });
  }

  function mapRawJlcDevice(d, sysLib) {
    const sup = String((d && (d.supplierId || (d.otherProperty && d.otherProperty["Supplier Part"]))) || "").trim();
    const symObj = d && d.symbol && typeof d.symbol === "object" ? d.symbol : {};
    const fpObj = d && d.footprint && typeof d.footprint === "object" ? d.footprint : {};
    return {
      lcsc: sup,
      mpn: String((d && (d.manufacturerPart || d.name)) || sup || "").trim(),
      name: String((d && d.name) || "").trim(),
      uuid: String((d && d.uuid) || ""),
      libraryUuid: String((d && d.libraryUuid) || sysLib || ""),
      designator: String((d && d.otherProperty && d.otherProperty.Designator) || "U").replace(/\?+$/, "") || "U",
      symbolUuid: String((d && d.symbolUuid) || symObj.uuid || ""),
      symbolLib: String(symObj.libraryUuid || (d && d.libraryUuid) || sysLib || ""),
      symbolName: String((d && d.symbolName) || symObj.name || ""),
      footprintUuid: String((d && d.footprintUuid) || fpObj.uuid || ""),
      footprintLib: String(fpObj.libraryUuid || (d && d.libraryUuid) || sysLib || ""),
      footprintName: String((d && d.footprintName) || fpObj.name || ""),
      description: String((d && d.description) || "").slice(0, 160),
    };
  }

  async function handlePluginRpcRequest(req) {
    const method = String((req && req.method) || "");
    const params = (req && req.params) || {};
    if (!EDA) {
      return { ok: false, error: "EasyEDA host API unavailable" };
    }
    if (method === "canvas_inspect_board") return await rpcCanvasInspectBoard(params);
    if (method === "canvas_query_signal") return await rpcCanvasQuerySignal(params);
    if (method === "canvas_highlight_nets") return await rpcCanvasHighlightNets(params);
    if (method === "canvas_capture_viewport") return await rpcCanvasCaptureViewport(params);
    if (method === "canvas_apply_explicit_patch") return await rpcCanvasApplyExplicitPatch(params);

    if (!EDA.lib_Device || !EDA.lib_LibrariesList) {
      return { ok: false, error: "EasyEDA lib_Device API unavailable" };
    }
    const sysLib = await Promise.resolve(EDA.lib_LibrariesList.getSystemLibraryUuid()).catch(() => "0819f05c4eef4c71ace90d822a990e87");
    if (method === "jlc_search") {
      const q = String(params.query || "").trim();
      const lcsc = String(params.lcsc || "").trim().toUpperCase();
      const lim = Math.max(1, Math.min(20, Number(params.limit) || 8));
      let rawItems = [];
      if (lcsc && typeof EDA.lib_Device.getByLcscIds === "function") {
        const resL = await Promise.resolve(EDA.lib_Device.getByLcscIds([lcsc], sysLib, false)).catch(() => []);
        if (Array.isArray(resL)) rawItems = resL;
      }
      if (!rawItems.length && q && typeof EDA.lib_Device.search === "function") {
        const resS = await Promise.resolve(EDA.lib_Device.search(q, sysLib, undefined, undefined, lim, 1)).catch(() => []);
        if (Array.isArray(resS)) rawItems = resS;
      }
      const mapped = rankJlcDevices(rawItems.filter(Boolean), lcsc).slice(0, lim).map((d) => mapRawJlcDevice(d, sysLib));
      return { ok: true, items: mapped };
    }
    if (method === "jlc_batch_resolve") {
      const queries = Array.isArray(params.queries) ? params.queries.slice(0, 30) : [];
      const lcscIds = Array.from(new Set(
        queries.map((q) => String((q && q.lcsc) || "").trim().toUpperCase()).filter((s) => /^C\d{3,}$/.test(s))
      ));
      const lcscMap = new Map();
      if (lcscIds.length && typeof EDA.lib_Device.getByLcscIds === "function") {
        const batchRes = await Promise.resolve(EDA.lib_Device.getByLcscIds(lcscIds, sysLib, false)).catch(() => []);
        if (Array.isArray(batchRes)) {
          for (const d of batchRes) {
            if (!d) continue;
            const sup = String(d.supplierId || (d.otherProperty && d.otherProperty["Supplier Part"]) || "").toUpperCase();
            if (sup) lcscMap.set(sup, d);
          }
        }
      }
      // Run keyword searches in parallel chunks of 6
      const kwItems = queries.filter((q) => {
        const l = String((q && q.lcsc) || "").trim().toUpperCase();
        return !l || !lcscMap.has(l);
      });
      const kwMap = new Map();
      for (let i = 0; i < kwItems.length; i += 6) {
        const chunk = kwItems.slice(i, i + 6);
        await Promise.all(chunk.map(async (q) => {
          const lim = Math.max(1, Math.min(8, Number(q.limit) || 4));
          const key = String(q.query || q.lcsc || "").trim();
          let found = [];
          if (q.lcsc && typeof EDA.lib_Device.searchByProperties === "function") {
            const sp = await Promise.resolve(EDA.lib_Device.searchByProperties({ supplierId: q.lcsc }, sysLib, undefined, undefined, lim, 1)).catch(() => []);
            if (Array.isArray(sp)) found = sp;
          }
          if (!found.length && key && typeof EDA.lib_Device.search === "function") {
            const sr = await Promise.resolve(EDA.lib_Device.search(key, sysLib, undefined, undefined, lim, 1)).catch(() => []);
            if (Array.isArray(sr)) found = sr;
          }
          kwMap.set(q.idx, found);
        }));
      }

      const outRows = [];
      for (let i = 0; i < queries.length; i += 4) {
        const chunk = queries.slice(i, i + 4);
        const chunkRows = await Promise.all(chunk.map(async (q) => {
          const reqL = String((q && q.lcsc) || "").trim().toUpperCase();
          const rawList = (reqL && lcscMap.has(reqL)) ? [lcscMap.get(reqL)] : (kwMap.get(q.idx) || []);
          const ranked = rankJlcDevices(rawList.filter(Boolean), reqL);
          if (!ranked.length) return { idx: q.idx, ok: false, error: "0 matches in JLC SYS_LIB" };
          const mapped = ranked.slice(0, 3).map((d) => mapRawJlcDevice(d, sysLib));
          const top = mapped[0];
          if (q.need_pins) {
            const tasks = [];
            if (top.symbolUuid && EDA.lib_Symbol && typeof EDA.lib_Symbol.getGeometry === "function") {
              tasks.push(
                Promise.resolve(EDA.lib_Symbol.getGeometry(top.symbolUuid, top.symbolLib || sysLib))
                  .then((sg) => {
                    if (sg && Array.isArray(sg.pins)) {
                      top.pins = sg.pins.map((p) => ({
                        pinNumber: p.pinNumber != null ? String(p.pinNumber) : String(p.num || ""),
                        pinName: String(p.pinName || p.name || ""),
                        side: p.side || "left",
                        direction: p.direction || p.electricType || "Undefined",
                      }));
                    }
                  })
                  .catch(() => undefined)
              );
            }
            if (top.footprintUuid && EDA.lib_Footprint && typeof EDA.lib_Footprint.getGeometry === "function") {
              tasks.push(
                Promise.resolve(EDA.lib_Footprint.getGeometry(top.footprintUuid, top.footprintLib || sysLib))
                  .then((fg) => {
                    if (fg && Array.isArray(fg.pads)) {
                      top.pads = fg.pads;
                      top.bbox = fg.bbox || fg.fullBBox || null;
                    }
                  })
                  .catch(() => undefined)
              );
            }
            if (tasks.length) await Promise.all(tasks);
          }
          return { idx: q.idx, ok: true, items: mapped };
        }));
        outRows.push(...chunkRows);
      }
      return { ok: true, results: outRows };
    }
    return { ok: false, error: "Unsupported RPC method: " + method };
  }

  function startPluginRpcLoop() {
    rpcLoopGen += 1;
    const myGen = rpcLoopGen;
    if (!isEngineConnected() || !EDA) {
      setJlcBridgeStatus(false, "立创库待机");
      return;
    }
    rpcLoopRunning = true;
    setJlcBridgeStatus(true, "立创库/RPC就绪");
    (async () => {
      let backoffMs = 500;
      while (myGen === rpcLoopGen && isEngineConnected()) {
        try {
          const { baseUrl, token } = engineStudioUrlCheck();
          const res = await httpJsonRequest(baseUrl + "/api/plugin/rpc/poll?wait_ms=10000", "GET", null, { "X-AEF-Token": token });
          if (myGen !== rpcLoopGen) break;
          if (!res.ok) {
            setJlcBridgeStatus(false, "反向 RPC 重连中");
            await new Promise((r) => setTimeout(r, backoffMs));
            backoffMs = Math.min(5000, backoffMs * 2);
            continue;
          }
          backoffMs = 500;
          setJlcBridgeStatus(true, "立创库/RPC就绪");
          const reqs = (res.json && Array.isArray(res.json.requests)) ? res.json.requests : [];
          for (const req of reqs) {
            let replyObj;
            try {
              replyObj = await handlePluginRpcRequest(req);
            } catch (err) {
              replyObj = { ok: false, error: String((err && err.message) || err) };
            }
            try {
              await httpJsonRequest(baseUrl + "/api/plugin/rpc/reply", "POST", { rpc_id: req.rpc_id, result: replyObj }, { "X-AEF-Token": token });
              if (replyObj && replyObj.ok) {
                rpcHandledCount += 1;
                updateBridgeSummaryUi();
              }
            } catch (_e) {}
          }
        } catch (_e) {
          if (myGen !== rpcLoopGen) break;
          setJlcBridgeStatus(false, "反向 RPC 离线");
          await new Promise((r) => setTimeout(r, backoffMs));
          backoffMs = Math.min(5000, backoffMs * 2);
        }
      }
      if (myGen === rpcLoopGen) rpcLoopRunning = false;
    })();
  }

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
    if (dot && lbl) {
      if (copilotCfg.mode === "proxy") {
        const ok = Boolean(copilotCfg.studioUrl && copilotCfg.studioToken);
        dot.classList.toggle("ready", ok);
        if (!ok) {
          lbl.textContent = "配对引擎";
        } else {
          const effModel = String(copilotCfg.proxyModel || proxyActiveModel || "").trim();
          lbl.textContent = formatShortModelLabel(effModel);
        }
      } else {
        const ok = isLlmConfigured();
        dot.classList.toggle("ready", ok);
        if (!ok) {
          lbl.textContent = "配置模型";
        } else {
          const preset = (Core.LLM_PRESETS || []).find((p) => p.id === copilotCfg.preset);
          const shortName = preset && preset.id !== "custom"
            ? preset.label.split(" ")[0].replace(/阿里云|智谱|Moonshot/g, "").trim() || copilotCfg.model
            : (copilotCfg.model || "直连");
          lbl.textContent = shortName.slice(0, 10);
        }
      }
    }
    updateBridgeSummaryUi();
  }

  // -------------------------------------------------------------------------
  // Header & 3-Tab Navigation (`tools` default, `copilot`, `history`)
  // -------------------------------------------------------------------------
  if (el("verPill")) {
    el("verPill").textContent = "AgentEDA v" + String(CATALOG.version || "4.0").split(".").slice(0, 2).join(".") + " · 本机引擎桥接 & 立创库加速";
  }
  if (el("impCardSub")) {
    el("impCardSub").textContent = (CATALOG.stackupCount || (CATALOG.stackups || []).length) + " 套嘉立创真实叠层单源同步";
  }

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const panels = Array.from(document.querySelectorAll(".panel"));
  let activeTab = "tools";

  function switchTab(tabId) {
    const target = (tabId === "copilot" || tabId === "history") ? tabId : "tools";
    activeTab = target;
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
  if (el("btnToggleDock")) {
    el("btnToggleDock").addEventListener("click", () => {
      const next = dockMode === "right" ? "narrow" : (dockMode === "narrow" ? "float" : "right");
      applyDockMode(next, true);
      toast(next === "right" ? "已靠右停靠（不挡画布）" : (next === "narrow" ? "已切换窄屏停靠 360px" : "已切换悬浮模式"));
    });
  }

  // -------------------------------------------------------------------------
  // Complete Checkpoint Rollback & Native Undo Engine
  // -------------------------------------------------------------------------
  const undoStack = [];
  const txnById = new Map();
  let cpSeq = 1;

  function createUndoEntry(label) {
    const seq = cpSeq++;
    return {
      id: seq,
      txnId: "txn_" + seq + "_" + Date.now().toString(36),
      timeStr: nowTimeStr(),
      label: label || "画布修改",
      groupId: null,
      usesNativeUndo: false,
      compMoves: [],
      viaEdits: [],
      silkEdits: [],
      removedTracks: [],
      removedVias: [],
      netColorEdits: [],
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
        if (this.removedTracks.length) parts.push("删线 " + this.removedTracks.length + " 段");
        if (this.createdViaIds.length) parts.push("新增过孔 " + this.createdViaIds.length + " 个");
        if (this.removedVias.length) parts.push("删孔 " + this.removedVias.length + " 个");
        if (this.viaEdits.length) parts.push("调整微孔 " + this.viaEdits.length + " 个");
        if (this.silkEdits.length) parts.push("扶正丝印 " + this.silkEdits.length + " 处");
        if (this.netColorEdits.length) parts.push("网络分色 " + this.netColorEdits.length + " 项");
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
          this.removedTracks.length ||
          this.removedVias.length ||
          this.netColorEdits.length ||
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
      if (entry.txnId) txnById.set(entry.txnId, entry);
      if (undoStack.length > 30) {
        const evicted = undoStack.shift();
        if (evicted && evicted.txnId) txnById.delete(evicted.txnId);
      }
      renderHistoryPanel();
    }
    updateRollbackButtons();
  }

  async function revertUndoEntry(entry) {
    if (!entry || !EDA) return { ok: false, message: "无可撤回记录或未接入画布" };
    let restored = 0;
    const errors = [];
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
      if (entry.removedTracks.length && EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.create === "function") {
        for (const rt of entry.removedTracks.slice().reverse()) {
          try {
            await EDA.pcb_PrimitiveLine.create(rt.net, rt.layer_id, rt.x1, rt.y1, rt.x2, rt.y2, rt.width_mil);
            restored += 1;
          } catch (err) {
            errors.push({ target: rt.id, message: String((err && err.message) || err) });
          }
        }
      }
      if (entry.removedVias.length && EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.create === "function") {
        for (const rv of entry.removedVias.slice().reverse()) {
          try {
            await EDA.pcb_PrimitiveVia.create(rv.net, rv.x_mil, rv.y_mil, rv.drill_mil, rv.od_mil);
            restored += 1;
          } catch (err) {
            errors.push({ target: rv.id, message: String((err && err.message) || err) });
          }
        }
      }
      if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.modify === "function") {
        for (const m of entry.compMoves.slice().reverse()) {
          await EDA.pcb_PrimitiveComponent.modify(m.pid, {
            x: m.x, y: m.y, rotation: m.rotation, layer: m.layer,
          });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.modify === "function") {
        for (const v of entry.viaEdits.slice().reverse()) {
          await EDA.pcb_PrimitiveVia.modify(v.pid, { holeDiameter: v.holeDiameter, diameter: v.diameter });
          restored += 1;
        }
      }
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.modify === "function") {
        for (const s of entry.silkEdits.slice().reverse()) {
          await EDA.pcb_PrimitiveString.modify(s.pid, { x: s.x, y: s.y, rotation: s.rotation, mirror: s.mirror });
          restored += 1;
        }
      }
      if (entry.netColorEdits.length) {
        for (const nc of entry.netColorEdits.slice().reverse()) {
          try {
            await applyNetColorBestEffort(nc.net, nc.prevColor || null);
            restored += 1;
          } catch (err) {
            errors.push({ target: nc.net, message: String((err && err.message) || err) });
          }
        }
      }
      if (entry.usesNativeUndo && EDA.pcb_Document && typeof EDA.pcb_Document.undoLastCommandGroup === "function") {
        await EDA.pcb_Document.undoLastCommandGroup();
        restored += 1;
      }
      const idx = undoStack.indexOf(entry);
      if (idx >= 0) undoStack.splice(idx, 1);
      if (entry.txnId) txnById.delete(entry.txnId);
      renderHistoryPanel();
      await refreshBoardCtxBar();
      return { ok: errors.length === 0, restored, errors };
    } catch (err) {
      return { ok: false, message: (err && err.message) || String(err), restored, errors };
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
        '<div style="font-size:11px;color:var(--aef-ink-4);">当你执行微孔修复、丝印扶正、禁铺区或排针标脚等画布操作后，每一步都会自动出现在这里支持回退。</div>' +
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
    let drcGatePassed = null;
    let rawDrc = [];
    let paidVias = [];
    let totalVias = 0;
    let upsideDownSilks = [];
    let layers = 2;

    try { layers = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 2; } catch (_e) {}
    const viaLimits = Core.getViaRuleLimits(layers);
    try {
      if (EDA.pcb_Drc) {
        if (typeof EDA.pcb_Drc.check === "function") {
          const gate = await EDA.pcb_Drc.check(false, false, false);
          if (typeof gate === "boolean") drcGatePassed = gate;
        }
        if (drcGatePassed !== true) {
          if (typeof EDA.pcb_Drc.checkDetailed === "function") {
            const det = await EDA.pcb_Drc.checkDetailed();
            if (Array.isArray(det) && det.length) rawDrc = det;
          }
          if (!rawDrc.length && typeof EDA.pcb_Drc.check === "function") {
            const res = await EDA.pcb_Drc.check(false, false, true);
            if (Array.isArray(res)) rawDrc = res;
          }
        }
      }
    } catch (_e) {}
    const drcNorm = Core.normalizePcbDrcResult(rawDrc, { gatePassed: drcGatePassed });
    try {
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function") {
        const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
        totalVias = vias.length;
        for (const v of vias) {
          const hd = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", viaLimits.minDrillMil));
          const dia = Number(safeGet(v, "getState_Diameter", "diameter", viaLimits.minOdMil));
          const undersized = Number.isFinite(hd) && hd > 0 && (
            hd < (viaLimits.minDrillMil - 0.1) || (Number.isFinite(dia) && dia > 0 && dia < (viaLimits.minOdMil - 0.1))
          );
          if (undersized) {
            paidVias.push({
              pid: safeGet(v, "getState_PrimitiveId", "primitiveId", ""),
              x: Number(safeGet(v, "getState_X", "x", 0)),
              y: Number(safeGet(v, "getState_Y", "y", 0)),
              holeMil: Math.round(hd * 10) / 10,
              diaMil: Math.round(dia * 10) / 10,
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

    const bomInput = [];
    if (includeBom !== false) {
      for (const c of comps) {
        const sid = String(safeGet(c, "getState_SupplierId", "supplierId", "") || "").toUpperCase();
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").toUpperCase();
        const libType = String(safeGet(c, "getState_LibraryType", "libraryType", "") || "").trim();
        if (sid) bomInput.push({ lcsc: sid, designator: des, libraryType: libType });
      }
    }
    const bomClass = Core.classifyBomBasicLibrary(bomInput, { basicParts: CATALOG.basicParts || [] });

    const wMm = bbox ? Math.round(((bbox.maxX - bbox.minX) * 0.0254) * 10) / 10 : 0;
    const hMm = bbox ? Math.round(((bbox.maxY - bbox.minY) * 0.0254) * 10) / 10 : 0;
    const overFreeSize = wMm > 100.5 || hMm > 100.5;
    const health = Core.computeBoardHealthScore({
      dfmErrors: drcNorm.copperErrorCount,
      dfmWarnings: drcNorm.advisoryWarningCount,
      paidViaCount: paidVias.length,
      silkUpsideDown: upsideDownSilks.length,
      bomSavableKinds: bomClass.confirmedExtendedKinds.length,
      over100mm: overFreeSize,
    });

    const findings = [];
    for (const df of drcNorm.findings) {
      findings.push(df);
    }
    if (paidVias.length) {
      findings.push({
        sev: "WARN", dim: "成本", target: paidVias.length + " 个过小过孔",
        msg: layers >= 6
          ? ("检测到低于 6L+ BGA VIPPO 下限 (14/8mil) 的过孔，建议扩至 >= 14/8mil")
          : ("检测到低于 " + layers + "L 工艺底线 (24/12mil) 的微孔，扩至 24/12mil 可免微孔费并满足量产规范"),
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
    if (bomClass.confirmedExtendedKinds.length) {
      findings.push({
        sev: "WARN",
        dim: "BOM",
        target: bomClass.confirmedExtendedKinds.length + " 种已确认扩展库",
        msg: "阻容/二极管可考虑换立创基础库，预计可省约 ¥" + (bomClass.confirmedExtendedKinds.length * 20) + "（具体以嘉立创下单页实时计价为准）",
      });
    }
    if (bomClass.unverifiedPassiveKinds.length) {
      const sampleTxt = bomClass.unverifiedSample.length ? ("含 " + bomClass.unverifiedSample.join(", ")) : "";
      findings.push({
        sev: "INFO",
        dim: "BOM",
        target: bomClass.unverifiedPassiveKinds.length + " 种阻容未在离线快照内（待核验）",
        msg: "内置常用基础库快照共 " + bomClass.snapshotSize + " 条" + (sampleTxt ? "，" + sampleTxt : "") + "；未收录不代表扩展库，不扣分不虚估省费，请以嘉立创下单页实时判定为准",
      });
    }

    // Offline pre-route congestion scan (100% standalone, zero Studio dependency)
    try {
      const congComps = [];
      for (const c of comps || []) {
        const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
        let pads = [];
        try {
          if (pid && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId === "function") {
            const rawPins = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
            pads = rawPins.map((p) => ({ x: Number(safeGet(p, "getState_X", "x", 0)), y: Number(safeGet(p, "getState_Y", "y", 0)) }));
          }
        } catch (_ep) {}
        congComps.push({
          designator: safeGet(c, "getState_Designator", "designator", ""),
          x: Number(safeGet(c, "getState_X", "x", 0)),
          y: Number(safeGet(c, "getState_Y", "y", 0)),
          w: Number(safeGet(c, "getState_Width", "width", 60)),
          h: Number(safeGet(c, "getState_Height", "height", 60)),
          layer: Number(safeGet(c, "getState_Layer", "layer", 1)),
          pads,
        });
      }
      const congRes = Core.auditPcbCongestionOffline(congComps);
      for (const it of (congRes.intruders || []).slice(0, 6)) {
        findings.push(it);
      }
    } catch (_ec) {}

    lastAuditState = {
      docName: guard.state.docName, layers,
      outlineMm: wMm && hMm ? (wMm + "×" + hMm + "mm") : "未知",
      componentCount: comps.length, totalVias, paidVias, upsideDownSilks,
      drcCount: drcNorm.copperErrorCount,
      drcAdvisoryCount: drcNorm.advisoryWarningCount,
      drcCourtyardCount: drcNorm.courtyardWarningCount,
      extBomKinds: bomClass.confirmedExtendedKinds.length,
      unverifiedBomKinds: bomClass.unverifiedPassiveKinds.length,
      basicPartCount: bomClass.snapshotSize,
      overFreeSize, health, findings,
    };
    renderToolsAuditUi(lastAuditState);
    return {
      ok: true, doc: guard.state.docName, layers, outline_mm: lastAuditState.outlineMm,
      component_count: comps.length,
      drc_errors: drcNorm.copperErrorCount,
      drc_advisory_warnings: drcNorm.advisoryWarningCount,
      drc_courtyard_warnings: drcNorm.courtyardWarningCount,
      paid_vias: paidVias.length,
      upside_down_silks: upsideDownSilks.length,
      ext_bom_kinds_savable: bomClass.confirmedExtendedKinds.length,
      unverified_bom_kinds: bomClass.unverifiedPassiveKinds.length,
      health_score: health.score, grade: health.grade, savings_rmb: health.savings.totalRmb,
      findings: findings.slice(0, 12),
    };
  }

  async function applySafeFixActionList(actions, stackupCode, undoEntry, opts) {
    const guard = await requireActivePcb(true);
    if (!guard.ok) return { ok: false, message: guard.error, error: guard.error, results: [], errors: [{ code: guard.code, message: guard.error }] };
    const acts = Array.isArray(actions) ? actions : [];
    const results = [];
    const allErrors = [];
    const layerInfo = await readActiveCopperLayers();
    const viaLimits = Core.getViaRuleLimits(layerInfo.layerCount);

    for (const act of acts) {
      if (act === "fix_microvias") {
        let fixed = 0;
        let preservedVippo = 0;
        let skippedLocked = 0;
        const actErrors = [];
        if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function" && typeof EDA.pcb_PrimitiveVia.modify === "function") {
          const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
          for (const v of vias) {
            const hd = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", viaLimits.minDrillMil));
            const dia = Number(safeGet(v, "getState_Diameter", "diameter", viaLimits.minOdMil));
            const pid = String(safeGet(v, "getState_PrimitiveId", "primitiveId", "") || "");
            if (!pid || !Number.isFinite(hd) || hd <= 0) continue;
            if (layerInfo.layerCount >= 6 && dia >= 14 && hd >= 8 && (dia < 24 || hd < 12)) {
              preservedVippo += 1;
              continue;
            }
            const needsFix = hd < (viaLimits.minDrillMil - 0.1) || (Number.isFinite(dia) && dia > 0 && dia < (viaLimits.minOdMil - 0.1));
            if (!needsFix) continue;
            if (isPrimitiveLocked(v)) {
              skippedLocked += 1;
              actErrors.push({ code: "ERR_LOCKED_OBJECT", target: pid, message: "过孔已锁定，已跳过修改: " + pid });
              continue;
            }
            const nextHole = Math.max(hd, viaLimits.minDrillMil);
            const nextDia = Math.max(Number.isFinite(dia) ? dia : 0, viaLimits.minOdMil, nextHole + 6);
            try {
              const okMod = await EDA.pcb_PrimitiveVia.modify(pid, { holeDiameter: nextHole, diameter: nextDia });
              if (okMod === false) {
                actErrors.push({ code: "ERR_WRITE_FAILED", target: pid, message: "修改过孔返回 false: " + pid });
                continue;
              }
              if (undoEntry) undoEntry.viaEdits.push({ pid, holeDiameter: hd, diameter: dia });
              fixed += 1;
            } catch (err) {
              actErrors.push({ code: "ERR_WRITE_FAILED", target: pid, message: String((err && err.message) || err) });
            }
          }
        } else {
          actErrors.push({ code: "ERR_API_UNAVAILABLE", message: "宿主未暴露 pcb_PrimitiveVia.modify" });
        }
        allErrors.push(...actErrors);
        const targetSpec = viaLimits.minOdMil + "/" + viaLimits.minDrillMil + "mil";
        const extra = [
          preservedVippo ? ("保留 6L+ 合法 VIPPO " + preservedVippo + " 个") : "",
          skippedLocked ? ("跳过锁定 " + skippedLocked + " 个") : "",
          actErrors.length ? ("失败 " + actErrors.length + " 项") : "",
        ].filter(Boolean).join("，");
        results.push({
          action: act,
          ok: actErrors.length === 0,
          fixed,
          preservedVippo,
          skippedLocked,
          errors: actErrors,
          detail: layerInfo.layerCount + "L 规则(" + targetSpec + ")：已放大过小过孔 " + fixed + " 个" + (extra ? ("（" + extra + "）") : ""),
        });
      } else if (act === "fix_silkscreen") {
        let fixed = 0;
        let skippedLocked = 0;
        const actErrors = [];
        if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function" && typeof EDA.pcb_PrimitiveString.modify === "function") {
          const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
          for (const s of strs) {
            const ly = Number(safeGet(s, "getState_Layer", "layer", 0));
            if (ly !== 3 && ly !== 4) continue;
            const rot = Number(safeGet(s, "getState_Rotation", "rotation", 0));
            const mirror = Boolean(safeGet(s, "getState_Mirror", "mirror", false));
            const needsUpright = Core.isUpsideDownAngle(rot);
            const needsMirrorFix = ly === 4 && mirror === true;
            if (!needsUpright && !needsMirrorFix) continue;
            const pid = String(safeGet(s, "getState_PrimitiveId", "primitiveId", "") || "");
            if (!pid) continue;
            if (isPrimitiveLocked(s)) {
              skippedLocked += 1;
              actErrors.push({ code: "ERR_LOCKED_OBJECT", target: pid, message: "丝印已锁定，已跳过修改: " + pid });
              continue;
            }
            const origX = Number(safeGet(s, "getState_X", "x", 0));
            const origY = Number(safeGet(s, "getState_Y", "y", 0));
            const fontSize = Number(safeGet(s, "getState_FontSize", "fontSize", 26));
            const patch = Core.computeUprightSilkTransform({
              source: "string",
              layer: ly,
              x: origX,
              y: origY,
              rotation: rot,
              fontSize,
              mirror,
            });
            try {
              const okMod = await EDA.pcb_PrimitiveString.modify(pid, patch);
              if (okMod === false) {
                actErrors.push({ code: "ERR_WRITE_FAILED", target: pid, message: "修改丝印返回 false: " + pid });
                continue;
              }
              if (undoEntry) {
                undoEntry.silkEdits.push({
                  pid,
                  x: origX,
                  y: origY,
                  rotation: rot,
                  mirror,
                });
              }
              fixed += 1;
            } catch (err) {
              actErrors.push({ code: "ERR_WRITE_FAILED", target: pid, message: String((err && err.message) || err) });
            }
          }
        } else {
          actErrors.push({ code: "ERR_API_UNAVAILABLE", message: "宿主未暴露 pcb_PrimitiveString.modify" });
        }
        allErrors.push(...actErrors);
        const extra = [
          skippedLocked ? ("跳过锁定 " + skippedLocked + " 处") : "",
          actErrors.length ? ("失败 " + actErrors.length + " 项") : "",
        ].filter(Boolean).join("，");
        results.push({
          action: act,
          ok: actErrors.length === 0,
          fixed,
          skippedLocked,
          errors: actErrors,
          detail: "已扶正倒置/反印丝印 " + fixed + " 处（含锚点防压盘补偿）" + (extra ? ("（" + extra + "）") : ""),
        });
      } else if (act === "add_stitch_vias") {
        let created = 0;
        const actErrors = [];
        const boardNets = await readAllBoardNets();
        const targetGndNet = String((opts && opts.net) || "GND").trim();
        if (!boardNets.includes(targetGndNet)) {
          const errObj = {
            code: "ERR_UNKNOWN_NET",
            target: targetGndNet,
            message: "当前板不存在目标地网 '" + targetGndNet + "'，已按 Fail-Fast 拒写（请先确认板内真实地网名）。",
          };
          actErrors.push(errObj);
          allErrors.push(errObj);
          results.push({ action: act, ok: false, error: "ERR_UNKNOWN_NET", errors: actErrors, detail: errObj.message });
          continue;
        }
        const { bbox } = await readPcbOutlineAndComps();
        if (!bbox) {
          const errObj = { code: "ERR_INVALID_GEOMETRY", message: "无法解析当前 PCB 板框范围，已取消生成缝合地孔。" };
          actErrors.push(errObj);
          allErrors.push(errObj);
          results.push({ action: act, ok: false, errors: actErrors, detail: errObj.message });
          continue;
        }
        if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.create === "function") {
          const existing = (await EDA.pcb_PrimitiveVia.getAll()) || [];
          const exPts = existing.map((v) => ({
            x: Number(safeGet(v, "getState_X", "x", 0)),
            y: Number(safeGet(v, "getState_Y", "y", 0)),
            r: Math.max(12, Number(safeGet(v, "getState_Diameter", "diameter", viaLimits.minOdMil)) * 0.5),
          }));
          const padObs = [];
          if (EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
            try {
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
            } catch (err) {
              actErrors.push({ code: "ERR_READ_PADS", message: "读取焊盘避障失败: " + String((err && err.message) || err) });
            }
          }
          const lineObs = [];
          if (EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
            try {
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
            } catch (err) {
              actErrors.push({ code: "ERR_READ_LINES", message: "读取走线避障失败: " + String((err && err.message) || err) });
            }
          }
          if (!padObs.length && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
            const { comps } = await readPcbOutlineAndComps();
            const pm = await readPinsMapForComps(comps, 120);
            for (const des of Object.keys(pm)) {
              for (const p of pm[des]) {
                padObs.push({ x: p.x, y: p.y, hw: 28, hh: 28, r: 40 });
              }
            }
          }
          const pitchMil = Math.max(80, Number(opts && opts.pitchMil) || 200);
          const edgeInsetMil = Math.max(30, Number(opts && opts.edgeInsetMil) || 65);
          const plan = Core.planGndStitchVias(
            bbox,
            { pads: padObs, vias: exPts, lines: lineObs },
            {
              pitchMil,
              edgeInsetMil,
              viaHoleMil: viaLimits.minDrillMil,
              viaDiamMil: viaLimits.minOdMil,
              clearanceMil: 30,
              maxVias: 80,
            }
          );
          for (const pt of (plan.vias || [])) {
            try {
              const nv = await EDA.pcb_PrimitiveVia.create(targetGndNet, pt.x, pt.y, viaLimits.minDrillMil, viaLimits.minOdMil);
              const npid = String(safeGet(nv, "getState_PrimitiveId", "primitiveId", "") || "");
              if (!nv || !npid) {
                actErrors.push({ code: "ERR_WRITE_FAILED", target: pt.x + "," + pt.y, message: "创建缝合地孔未返回图元 ID" });
                continue;
              }
              if (undoEntry) undoEntry.createdViaIds.push(npid);
              created += 1;
            } catch (err) {
              actErrors.push({ code: "ERR_WRITE_FAILED", target: pt.x + "," + pt.y, message: String((err && err.message) || err) });
            }
          }
        } else {
          actErrors.push({ code: "ERR_API_UNAVAILABLE", message: "宿主未暴露 pcb_PrimitiveVia.create" });
        }
        allErrors.push(...actErrors);
        results.push({
          action: act,
          ok: actErrors.length === 0,
          created,
          net: targetGndNet,
          errors: actErrors,
          detail: "已在板框四周生成避障 " + targetGndNet + " 缝合地孔 " + created + " 个 (" + viaLimits.minOdMil + "/" + viaLimits.minDrillMil + "mil)" + (actErrors.length ? ("，失败 " + actErrors.length + " 处") : ""),
        });
      } else if (act === "add_keepout") {
        let created = 0;
        const actErrors = [];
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
              const rpid = String(safeGet(reg, "getState_PrimitiveId", "primitiveId", "") || "");
              if (!reg || !rpid) {
                actErrors.push({ code: "ERR_WRITE_FAILED", target: des, message: "创建禁铺区未返回图元 ID: " + des });
                continue;
              }
              if (undoEntry) undoEntry.createdRegionIds.push(rpid);
              created += 1;
            } catch (err) {
              actErrors.push({ code: "ERR_WRITE_FAILED", target: des, message: String((err && err.message) || err) });
            }
          }
        } else {
          actErrors.push({ code: "ERR_API_UNAVAILABLE", message: "宿主未暴露 pcb_PrimitiveRegion.create / pcb_MathPolygon.createPolygon" });
        }
        allErrors.push(...actErrors);
        results.push({
          action: act,
          ok: actErrors.length === 0,
          created,
          errors: actErrors,
          detail: "已为晶振/电感添加顶层禁铺区 " + created + " 个" + (actErrors.length ? ("，失败 " + actErrors.length + " 处") : ""),
        });
      } else if (act === "label_header_pins") {
        let created = 0;
        const actErrors = [];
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
              const spid = String(safeGet(ns, "getState_PrimitiveId", "primitiveId", "") || "");
              if (!ns || !spid) {
                actErrors.push({ code: "ERR_WRITE_FAILED", target: lb.header + "." + lb.pinNumber, message: "创建丝印标脚未返回图元 ID" });
                continue;
              }
              if (undoEntry) undoEntry.createdStringIds.push(spid);
              created += 1;
            } catch (err) {
              actErrors.push({ code: "ERR_WRITE_FAILED", target: lb.header + "." + lb.pinNumber, message: String((err && err.message) || err) });
            }
          }
        } else {
          actErrors.push({ code: "ERR_API_UNAVAILABLE", message: "宿主未暴露 pcb_PrimitiveString.create" });
        }
        allErrors.push(...actErrors);
        results.push({
          action: act,
          ok: actErrors.length === 0,
          created,
          errors: actErrors,
          detail: "已添加排针语义丝印 " + created + " 个" + (actErrors.length ? ("，失败 " + actErrors.length + " 处") : ""),
        });
      } else if (act === "inject_impedance_rules") {
        const res = await injectImpedanceRulesForStackup(stackupCode || el("stackupSelect").value);
        if (!res.ok) allErrors.push({ code: "ERR_RULES_INJECT", message: res.message });
        results.push({ action: act, ok: res.ok, detail: res.message });
      }
    }
    const okAll = allErrors.length === 0 && results.every((r) => r.ok);
    const summaryMsg = results.map((r) => r.detail).filter(Boolean).join("；")
      || (allErrors[0] && allErrors[0].message)
      || "";
    return {
      ok: okAll,
      message: okAll ? undefined : summaryMsg,
      results,
      errors: allErrors,
    };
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
      const ptree = Core.analyzeSchematicPowerTree(parsed);
      const ptWrap = el("schPowerTreeWrap");
      if (ptWrap) {
        ptWrap.innerHTML = Core.renderMiniPowerTreeSvg(ptree);
        ptWrap.classList.remove("hidden");
      }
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
        power_warnings: (ptree.warnings || []).slice(0, 10),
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
  const btnScrollBottom = el("btnScrollBottom");
  const chatScrollState = Core.createStickyScrollState(44);
  let chatHistory = [];
  let isRunning = false;
  let viewingHome = true;

  function syncScrollBottomBtn() {
    if (!btnScrollBottom) return;
    const hide = viewingHome || chatScrollState.isPinned();
    btnScrollBottom.classList.toggle("hidden", hide);
  }

  function scrollChatIfPinned() {
    if (chatScrollState.shouldAutoScroll()) {
      chatStream.scrollTop = chatStream.scrollHeight;
    }
    syncScrollBottomBtn();
  }

  chatStream.addEventListener("scroll", () => {
    chatScrollState.onScroll(chatStream.scrollTop, chatStream.scrollHeight, chatStream.clientHeight);
    syncScrollBottomBtn();
  }, { passive: true });
  chatStream.addEventListener("wheel", (ev) => {
    if (ev.deltaY < 0) {
      chatScrollState.onUserWheelUp();
      syncScrollBottomBtn();
    }
  }, { passive: true });
  if (btnScrollBottom) {
    btnScrollBottom.addEventListener("click", () => {
      chatScrollState.pin();
      chatStream.scrollTop = chatStream.scrollHeight;
      syncScrollBottomBtn();
    });
  }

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
    chatScrollState.pin();
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;
    syncScrollBottomBtn();
  }

  function resetConversation() {
    chatHistory = [];
    engineProjectId = "";
    engineProjectName = "";
    engineLastEventId = 0;
    engineExportable = false;
    lastMidTurnImportedBoardPath = "";
    chatScrollState.pin();
    updateEngineStageUi("requirements", "需求");
    Array.from(chatStream.querySelectorAll(".msg-row")).forEach((n) => n.remove());
    viewingHome = true;
    syncChatNavUi();
    syncScrollBottomBtn();
  }

  el("btnBackHome").addEventListener("click", showWelcomeHome);
  el("btnResumeChat").addEventListener("click", resumeConversation);
  el("btnNewChat").addEventListener("click", resetConversation);

  function appendUserMessage(text) {
    viewingHome = false;
    chatScrollState.pin();
    const row = document.createElement("div");
    row.className = "msg-row user";
    row.innerHTML = '<div class="msg-user-card"><div class="msg-role-tag">我</div><div class="msg-user-text">' + esc(text) + "</div></div>";
    chatStream.appendChild(row);
    syncChatNavUi();
    chatStream.scrollTop = chatStream.scrollHeight;
    syncScrollBottomBtn();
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

    const liveStageDiv = document.createElement("div");
    liveStageDiv.className = "live-stage-card hidden";

    card.appendChild(head);
    card.appendChild(thinkDetails);
    card.appendChild(traceDetails);
    card.appendChild(liveStageDiv);
    card.appendChild(bodyDiv);
    card.appendChild(actionsDiv);
    row.appendChild(card);
    chatStream.appendChild(row);
    syncChatNavUi();
    scrollChatIfPinned();

    const thinkScrollState = Core.createStickyScrollState(28);
    thinkBody.addEventListener("scroll", () => {
      thinkScrollState.onScroll(thinkBody.scrollTop, thinkBody.scrollHeight, thinkBody.clientHeight);
    }, { passive: true });
    thinkBody.addEventListener("wheel", (ev) => {
      if (ev.deltaY < 0) thinkScrollState.onUserWheelUp();
    }, { passive: true });

    let liveSkipFlag = false;
    let liveActiveSheetIdx = 0;
    let livePreviewData = null;
    let liveActiveBlockIdx = -1;
    let liveRevealStep = null;
    let liveTotalSteps = null;

    async function switchEasyEdaSheetByName(sheetName) {
      if (!sheetName || !EDA || !EDA.dmt_Schematic || typeof EDA.dmt_Schematic.getAllSchematicPagesInfo !== "function") return;
      try {
        const pages = (await Promise.resolve(EDA.dmt_Schematic.getAllSchematicPagesInfo()).catch(() => [])) || [];
        const target = pages.find((p) => {
          const nm = String((p && (p.name || p.title || p.friendlyName)) || "").trim();
          return nm === sheetName || nm.toLowerCase() === sheetName.toLowerCase();
        });
        if (target && target.uuid && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.openDocument === "function") {
          await Promise.resolve(EDA.dmt_EditorControl.openDocument(target.uuid)).catch(() => undefined);
        }
      } catch (_e) {}
    }

    async function zoomEasyEdaToBlock(bk) {
      if (!bk || !EDA || !EDA.dmt_EditorControl || typeof EDA.dmt_EditorControl.zoomToRegion !== "function") return;
      const x1 = Number(Array.isArray(bk) ? bk[0] : bk.x1);
      const y1 = Number(Array.isArray(bk) ? bk[1] : bk.y1);
      const x2 = Number(Array.isArray(bk) ? bk[2] : bk.x2);
      const y2 = Number(Array.isArray(bk) ? bk[3] : bk.y2);
      if (![x1, y1, x2, y2].every(Number.isFinite)) return;
      const pad = 25;
      try {
        await Promise.resolve(
          EDA.dmt_EditorControl.zoomToRegion(Math.min(x1, x2) - pad, Math.max(x1, x2) + pad, Math.max(y1, y2) + pad, Math.min(y1, y2) - pad)
        ).catch(() => undefined);
      } catch (_e) {}
    }

    function renderLiveStageCard() {
      const sheets = (livePreviewData && Array.isArray(livePreviewData.sheets)) ? livePreviewData.sheets : [];
      if (!sheets.length) return;
      liveStageDiv.classList.remove("hidden");
      const sh = sheets[Math.max(0, Math.min(sheets.length - 1, liveActiveSheetIdx))];
      const tabsHtml = sheets.length > 1
        ? ('<div class="live-stage-tabs">' + sheets.map((s, i) => '<button type="button" class="live-sheet-tab' + (i === liveActiveSheetIdx ? " active" : "") + '" data-ls-idx="' + i + '">' + esc(s.name || ("P" + (i + 1))) + "</button>").join("") + "</div>")
        : "";
      const blocks = Array.isArray(sh.blocks) ? sh.blocks : [];
      const chipsHtml = blocks.length
        ? ('<div class="live-block-chips">' + blocks.map((bk, bi) => {
          const ttl = (bk && typeof bk === "object" && bk.title) ? bk.title : ("模块 " + (bi + 1));
          return '<button type="button" class="live-block-chip' + (bi === liveActiveBlockIdx ? " active" : "") + '" data-lb-idx="' + bi + '" title="' + esc(ttl) + '">' + esc(ttl) + "</button>";
        }).join("") + "</div>")
        : "";
      const prevProgTxt = (liveStageDiv.querySelector(".live-prog-txt") && liveStageDiv.querySelector(".live-prog-txt").textContent) || "等待画布同步...";
      const prevFillW = (liveStageDiv.querySelector(".live-progress-fill") && liveStageDiv.querySelector(".live-progress-fill").style.width) || "0%";
      liveStageDiv.innerHTML =
        '<div class="live-stage-hdr"><span>原理图实时预览 · ' + esc(sh.name || "Sheet1") + " (" + (sh.part_count || 0) + " 件 / " + (sh.wire_count || 0) + ' 线)</span><button type="button" class="mini-btn" data-ls-skip="1">跳过巡游</button></div>' +
        tabsHtml +
        '<div class="live-stage-svg">' + Core.renderLiveSchematicPreviewSvg(livePreviewData, liveActiveSheetIdx, liveRevealStep, liveTotalSteps) + "</div>" +
        chipsHtml +
        '<div class="live-progress-row"><span class="live-prog-txt">' + esc(prevProgTxt) + '</span><div class="live-progress-bar"><div class="live-progress-fill" style="width:' + esc(prevFillW) + '"></div></div></div>';
      liveStageDiv.querySelectorAll("[data-ls-idx]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          liveActiveSheetIdx = Number(btn.dataset.lsIdx) || 0;
          liveActiveBlockIdx = -1;
          liveRevealStep = null;
          liveTotalSteps = null;
          renderLiveStageCard();
          const chosen = sheets[liveActiveSheetIdx];
          if (chosen && chosen.name) await switchEasyEdaSheetByName(chosen.name);
        });
      });
      liveStageDiv.querySelectorAll("[data-lb-idx]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const bi = Number(btn.dataset.lbIdx);
          liveActiveBlockIdx = Number.isFinite(bi) ? bi : -1;
          liveStageDiv.querySelectorAll("[data-lb-idx]").forEach((b, k) => b.classList.toggle("active", k === liveActiveBlockIdx));
          if (blocks[bi]) await zoomEasyEdaToBlock(blocks[bi]);
        });
      });
      const skipBtn = liveStageDiv.querySelector("[data-ls-skip]");
      if (skipBtn) {
        skipBtn.addEventListener("click", () => { liveSkipFlag = true; skipBtn.disabled = true; skipBtn.textContent = "已跳过"; });
      }
      scrollChatIfPinned();
    }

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
        scrollChatIfPinned();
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
        if (thinkScrollState.shouldAutoScroll()) {
          thinkBody.scrollTop = thinkBody.scrollHeight;
        }
        updateThinkHeader();
        scrollChatIfPinned();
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
      setLivePreview(preview) {
        livePreviewData = preview;
        liveSkipFlag = false;
        liveActiveSheetIdx = 0;
        liveActiveBlockIdx = -1;
        liveRevealStep = null;
        liveTotalSteps = null;
        renderLiveStageCard();
      },
      setLiveRevealFrame(sheetIdx, revealStep, totalSteps, focusBlockIdx) {
        liveActiveSheetIdx = Number(sheetIdx) || 0;
        liveRevealStep = revealStep;
        liveTotalSteps = totalSteps;
        liveActiveBlockIdx = Number.isFinite(Number(focusBlockIdx)) ? Number(focusBlockIdx) : -1;
        renderLiveStageCard();
      },
      getLivePreviewData() { return livePreviewData; },
      setLiveProgress(text, pct) {
        const txt = liveStageDiv.querySelector(".live-prog-txt");
        const fill = liveStageDiv.querySelector(".live-progress-fill");
        if (txt) txt.textContent = String(text || "");
        if (fill && Number.isFinite(Number(pct))) fill.style.width = Math.max(0, Math.min(100, Number(pct))) + "%";
      },
      isLiveSkipRequested() { return liveSkipFlag; },
      async switchEasyEdaSheetByName(name) { return switchEasyEdaSheetByName(name); },
      async zoomEasyEdaToBlock(bk) { return zoomEasyEdaToBlock(bk); },
      appendStreamMarkdown(delta) {
        const piece = String(delta || "");
        if (!piece) return;
        streamBuf += piece;
        bodyDiv.innerHTML = Core.renderSafeMarkdownLite(streamBuf);
        bodyDiv.querySelectorAll(".ref-chip").forEach((chip) => {
          chip.addEventListener("click", () => { if (chip.dataset.ref) locateDesignatorsOnCanvas([chip.dataset.ref]); });
        });
        scrollChatIfPinned();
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
        scrollChatIfPinned();
        return {
          update(t) { item.querySelector(".trace-txt").textContent = t; scrollChatIfPinned(); },
          done(ok, t) {
            rec.state = ok ? "ok" : "fail";
            const ic = item.querySelector(".trace-icon");
            ic.className = "trace-icon " + (ok ? "ok" : "fail");
            ic.textContent = ok ? "✓" : "!";
            if (t) item.querySelector(".trace-txt").textContent = t;
            updateSummary();
            scrollChatIfPinned();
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
        scrollChatIfPinned();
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
          "- 铜/电气 DRC 报错：**" + aud.drc_errors + "** 项" + (aud.drc_advisory_warnings ? (" · 封装外框/丝印提示：**" + aud.drc_advisory_warnings + "** 项") : "") + "\n" +
          "- 收费微孔：**" + aud.paid_vias + "** 个 · 倒置丝印：**" + aud.upside_down_silks + "** 处\n" +
          "- 已确认扩展库可省：**" + aud.ext_bom_kinds_savable + "** 种（预计省 **¥" + aud.savings_rmb + "**）" + (aud.unverified_bom_kinds ? (" · 另有 **" + aud.unverified_bom_kinds + "** 种阻容未在离线快照内，需以嘉立创下单页为准") : "") + "\n\n" +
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

  async function replaySchematicLiveOnCanvas(ui, previewData) {
    // Zero-error Dual Live Reveal: NEVER mutate live document source (V4.1.128 rejects partial .esch2).
    // Instead, animate the inline SVG blueprint progressively while steering EasyEDA's read-only camera
    // across Bento modules (zoomToRegion -> zoomToAllPrimitives).
    const data = previewData || (ui.getLivePreviewData && ui.getLivePreviewData()) || null;
    const sheets = (data && Array.isArray(data.sheets)) ? data.sheets : [];
    const sh = sheets[0] || null;
    const blocks = (sh && Array.isArray(sh.blocks)) ? sh.blocks : [];
    const total = blocks.length > 0 ? blocks.length : 3;

    try {
      if (sh && sh.name && typeof ui.switchEasyEdaSheetByName === "function") {
        await ui.switchEasyEdaSheetByName(sh.name);
      }
      if (blocks.length > 0) {
        for (let i = 0; i < blocks.length; i += 1) {
          if (ui.isLiveSkipRequested() || stopRequested) break;
          const bk = blocks[i];
          const ttl = (bk && typeof bk === "object" && bk.title) ? bk.title : ("模块 " + (i + 1));
          const pct = Math.round(((i + 1) / (blocks.length + 1)) * 100);
          ui.setLiveRevealFrame(0, i + 1, total, i);
          ui.setLiveProgress("模块巡游 " + (i + 1) + "/" + blocks.length + " · " + ttl, pct);
          if (typeof ui.zoomEasyEdaToBlock === "function") {
            await ui.zoomEasyEdaToBlock(bk);
          }
          await new Promise((r) => setTimeout(r, 340));
        }
      } else {
        for (let i = 1; i <= total; i += 1) {
          if (ui.isLiveSkipRequested() || stopRequested) break;
          ui.setLiveRevealFrame(0, i, total, -1);
          ui.setLiveProgress("蓝图展开 " + i + "/" + total, Math.round((i / (total + 1)) * 100));
          await new Promise((r) => setTimeout(r, 260));
        }
      }
    } finally {
      ui.setLiveRevealFrame(0, null, null, -1);
      if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToAllPrimitives === "function") {
        await Promise.resolve(EDA.dmt_EditorControl.zoomToAllPrimitives()).catch(() => undefined);
      }
    }
    ui.setLiveProgress("蓝图展开与全图定位完成（点上方模块标签可跳转）", 100);
    return { ok: true, blocks: blocks.length };
  }

  let midTurnImportInFlight = false;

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
        } else if (ev.type === "schematic_compiled") {
          if (d.preview) ui.setLivePreview(d.preview);
          const compiledBoardPath = String(d.board_path || "");
          const wantAutoImp = el("chkAutoImport") && el("chkAutoImport").checked;
          const wantLiveDraw = el("chkLiveDraw") && el("chkLiveDraw").checked;
          if (wantAutoImp && !midTurnImportInFlight && !stopRequested) {
            midTurnImportInFlight = true;
            const sMid = ui.addStep("原理图已编译，正在立即同步至左侧嘉立创画布...");
            (async () => {
              try {
                const impMid = await pullAndImportEngineBoard("sch", sMid);
                if (impMid && impMid.ok) {
                  lastMidTurnImportedBoardPath = compiledBoardPath || "synced";
                  sMid.done(true, "已实时打开原理图：" + (impMid.opened_doc || impMid.friendly_name));
                  if (wantLiveDraw) {
                    await replaySchematicLiveOnCanvas(ui, d.preview);
                  } else {
                    ui.setLiveProgress("已同步打开（未开分步巡游）", 100);
                  }
                } else {
                  sMid.done(false, (impMid && impMid.error) || "实时同步失败");
                }
              } finally {
                midTurnImportInFlight = false;
              }
            })();
          }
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
            finalMd += "\n\n> 上游模型网关临时故障，请稍后重试，或点击右上角切换模型配置。你也可以先使用「当前板深度体检」、离线工具箱，或在本地终端通过 `signal` / `draw-sch` / `draw-pcb` 继续自主绘改。";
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
          "下一步可直接点 **「当前板深度体检」**，或通过本地 CLI（`signal` / `draw-sch` / `draw-pcb`）在新副本上显式绘改后再拉回原生核对。"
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
    switchTab("copilot");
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
          "下一步可直接点 **「当前板深度体检」**，或通过本地 CLI（`signal` / `draw-sch` / `draw-pcb`）在新副本上显式绘改后再拉回原生核对。"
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
        const alreadyMidSynced = Boolean(
          midTurnImportInFlight
          || (lastMidTurnImportedBoardPath
            && snap.stage === "schematic"
            && (!snap.active_board_path || snap.active_board_path === lastMidTurnImportedBoardPath))
        );
        if (autoImp && alreadyMidSynced) {
          customButtons.push(
            { label: "重新导回最新工程", onClick: async (btn) => { btn.disabled = true; await pullAndImportEngineBoard("auto"); btn.disabled = false; } }
          );
        } else if (autoImp && !alreadyMidSynced && !stopRequested && snap.status !== "WAITING_CONFIRMATION" && snap.status !== "WAITING_USER") {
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

      if (fallbackIntentId === "engine_pcb_pipeline") {
        const manualCmd = [
          "python -m agent_eda_flow.cli signal --path <BOARD_DIR> --net <EXACT_NET> --views <VIEW_DIR>",
          "python -m agent_eda_flow.cli draw-pcb --path <BOARD_DIR> --patch actions.json --out <NEXT_COPY>",
          "python -m agent_eda_flow.cli eprj3 netcheck --dir <NEXT_COPY> --json",
        ].join("\n");
        ui.setMarkdown(
          "### 自主 PCB 绘改指引（遵守开发宪章，已停用一键自动布线）\n" +
          "依据 `docs/PLUGIN_AND_BASE_CHARTER.md` 与 `docs/AGENT_DRAWING.md`，**设计决策权由 Agent 独占**，不再默认运行旧版自动选位/自动布线流水线：\n" +
          "- **先查事实**：用 `signal` 追查供电、串联器件、分支与未通端点，核对实际板网名、层号与焊盘坐标（mil）；\n" +
          "- **显式落笔**：由 Agent 指定 `placements` / `tracks` / `vias` / `colors`，用 `draw-pcb` 写入独立新副本（源工程只读，撤回即回到父副本）；\n" +
          "- **重开验净**：重开比对逐焊盘网表、`offline_drc`、`eprj3 netcheck` 与嘉立创原生 V4.1.128 DRC。\n\n" +
          "```powershell\n" + manualCmd + "\n```\n\n" +
          "> 伴生插件专注做「精准可控的手 + 实时真实的眼」（选中件透视、立创真库加速、深度体检与 `.epro2` 副本同步）。",
          null
        );
        const guideBtns = [
          { label: "复制 draw-pcb 命令模板", primary: true, onClick: () => copyText(manualCmd, "已复制自主 PCB 绘改命令模板") },
        ];
        if (isEngineConnected()) {
          guideBtns.push({
            label: "深度体检当前板",
            onClick: () => runUserPrompt(INTENT_PROMPTS.engine_deep_audit, "engine_deep_audit"),
          });
        }
        ui.setActions({ showBackHome: true, customButtons: guideBtns });
        return;
      }

      if (!isEngineConnected()) {
        ui.setMarkdown(
          "### 需要连接本机 AgentEDA-Flow 引擎桥接\n" +
          "依据 `docs/PLUGIN_AND_BASE_CHARTER.md`，本插件定位为 **「精准可控的手 + 实时真实的眼」**。配对本机 Studio（127.0.0.1）可启用立创官方库反向 RPC 加速、**SCH 10 门禁 + PCB P1–P18 深度体检**与双向 `.epro2` 副本同步；自主画板统一走 `signal` / `draw-sch` / `draw-pcb`（严禁自动布局、自动布线与盲猜手绘）。\n\n" +
          "启动命令：\n```bash\n" + ENGINE_START_CMD + "\n```\n\n" +
          "> 提示：启动后将终端打印的 `Pairing Token` 填入右上角「配对引擎」。离线模式下仍可使用「离线快修」「离线快查」及「离线工具」全套能力。",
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
  if (el("btnBridgeOpenSettings")) {
    el("btnBridgeOpenSettings").addEventListener("click", openSettingsModal);
  }
  if (el("btnBridgeCopyStudioCmd")) {
    el("btnBridgeCopyStudioCmd").addEventListener("click", () => copyText(ENGINE_START_CMD, "已复制 Studio 启动命令"));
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
    if (!st.health) {
      el("toolScore").textContent = "-";
      el("toolScore").className = "kpi-val";
      el("toolSavings").textContent = "-";
      el("toolIssues").textContent = String((st.findings || []).length);
      if (ring) { ring.setAttribute("stroke-dashoffset", RING_CIRC.toFixed(2)); ring.setAttribute("stroke", "#CBD5E1"); }
      if (ringTxt) { ringTxt.textContent = "-"; ringTxt.style.color = "var(--aef-ink-3)"; }
      if (radar) radar.innerHTML = Core.renderHealthRadarSvg(null);
    } else {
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
      el("toolIssues").textContent = String(st.drcCount + (st.drcAdvisoryCount || 0) + st.paidVias.length + st.upsideDownSilks.length);
      if (radar) radar.innerHTML = Core.renderHealthRadarSvg(st.health);
    }

    const list = el("toolFindingsList");
    if (!st.findings.length) {
      list.innerHTML = '<div class="finding-row"><span><span class="sev-tag sev-pass">PASS</span>未发现 DRC / 收费微孔 / 倒置丝印问题。</span></div>';
    } else {
      list.innerHTML = st.findings.map((f, idx) => {
        const tagCls = f.sev === "ERROR" ? "sev-error" : (f.sev === "WARN" ? "sev-warn" : (f.sev === "INFO" ? "sev-info" : "sev-pass"));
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
    const advTxt = res.drc_advisory_warnings ? ("，封装外框/丝印提示 " + res.drc_advisory_warnings + " 项") : "";
    n.textContent = "体检完成：评分 " + res.health_score + " (" + res.grade + ")，铜/电气 DRC 报错 " + res.drc_errors + " 项" + advTxt + "，收费孔 " + res.paid_vias + " 个，倒置丝印 " + res.upside_down_silks + " 处。";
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
    if (!lastAuditState || !lastAuditState.health) { toast("请先点击「一键体检」"); return; }
    const html = Core.generateHealthReportHtml({
      docName: lastAuditState.docName, health: lastAuditState.health,
      boardSummary: { outline: lastAuditState.outlineMm, layers: lastAuditState.layers, components: lastAuditState.componentCount, basicPartCount: lastAuditState.basicPartCount || (CATALOG.basicParts || []).length },
      findings: lastAuditState.findings,
    });
    await saveTextFile(html, (lastAuditState.docName || "board") + "_health_report.html", "text/html;charset=utf-8");
  });

  if (el("btnToolMarkCanvas")) {
    el("btnToolMarkCanvas").addEventListener("click", async () => {
      const n = el("toolAuditNotice");
      if (!lastAuditState) {
        toast("请先点击「一键体检」");
        return;
      }
      const markers = [];
      const seen = new Set();
      function pushMarker(x, y, radius) {
        const nx = Number(x);
        const ny = Number(y);
        if (!Number.isFinite(nx) || !Number.isFinite(ny) || markers.length >= 40) return;
        const key = Math.round(nx) + ":" + Math.round(ny);
        if (seen.has(key)) return;
        seen.add(key);
        markers.push({ type: "circle", x: nx, y: ny, radius: radius || 55 });
      }
      (lastAuditState.findings || []).forEach((f) => pushMarker(f.x, f.y, f.sev === "ERROR" ? 65 : 50));
      (lastAuditState.paidVias || []).forEach((v) => pushMarker(v.x, v.y, 45));
      (lastAuditState.upsideDownSilks || []).forEach((s) => pushMarker(s.x, s.y, 45));
      if (!markers.length) {
        n.classList.remove("hidden");
        n.className = "notice ok";
        n.textContent = "当前没有可标红的问题坐标。";
        toast("当前没有可标红的问题坐标");
        return;
      }
      try {
        if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.generateIndicatorMarkers === "function") {
          await Promise.resolve(EDA.dmt_EditorControl.generateIndicatorMarkers(markers, { r: 220, g: 38, b: 38, alpha: 0.9 })).catch(() => undefined);
          n.classList.remove("hidden");
          n.className = "notice warn";
          n.textContent = "已在画布标红 " + markers.length + " 处待检位置，点击「清除标红」可移除。";
          toast("已在画布标红 " + markers.length + " 处问题");
        } else {
          toast("当前环境不支持画布标红接口");
        }
      } catch (err) {
        toast("画布标红失败: " + ((err && err.message) || String(err)));
      }
    });
  }

  el("btnToolClearMark").addEventListener("click", async () => {
    if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
      await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers()).catch(() => undefined);
    }
    toast("已清除画布标红");
  });

  if (el("btnToolImportReport") && el("inpToolImportReport")) {
    el("btnToolImportReport").addEventListener("click", () => {
      el("inpToolImportReport").value = "";
      el("inpToolImportReport").click();
    });
    el("inpToolImportReport").addEventListener("change", async (ev) => {
      const file = ev.target && ev.target.files && ev.target.files[0];
      if (!file) return;
      const n = el("toolAuditNotice");
      try {
        const text = await file.text();
        const parsed = Core.parseExternalReportFindings(text);
        if (!parsed.ok) throw new Error(parsed.error || "报告解析失败");
        if (!lastAuditState) {
          lastAuditState = {
            docName: file.name, layers: "-", outlineMm: "-", componentCount: 0,
            totalVias: 0, paidVias: [], upsideDownSilks: [], drcCount: 0, extBomKinds: 0,
            overFreeSize: false, health: null, findings: [],
          };
        }
        lastAuditState.findings = parsed.findings;
        renderToolsAuditUi(lastAuditState);
        n.classList.remove("hidden");
        n.className = "notice " + (parsed.count ? "warn" : "ok");
        n.textContent = "已离线导入 " + file.name + "：提取 " + parsed.count + " 条可定位条目，点击列表「定位」或「画布标红」。";
        toast("已导入 " + parsed.count + " 条报告条目");
      } catch (err) {
        n.classList.remove("hidden");
        n.className = "notice err";
        n.textContent = "导入报告失败：" + ((err && err.message) || String(err));
      }
    });
  }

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
    const pw = Array.isArray(res.power_warnings) ? res.power_warnings : [];
    const hasPwErr = pw.some((w) => String(w.sev || "").toUpperCase() === "ERROR");
    n.className = "notice " + (hasPwErr ? "err" : (pw.length ? "warn" : "ok"));
    let msg = "扫描完成：单端网 " + res.single_pin_nets.length + " 个，拼写疑点 " + res.typo_warnings.length + " 处，生成宏 " + res.pin_macro_count + " 条";
    if (pw.length) {
      msg += "，电源树排雷预警 " + pw.length + " 项";
      if (hasPwErr) {
        const firstErr = pw.find((w) => String(w.sev || "").toUpperCase() === "ERROR");
        if (firstErr && firstErr.msg) msg += "（" + firstErr.msg + "）";
      }
    }
    n.textContent = msg + "。";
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
  if (el("btnScanStudio")) {
    el("btnScanStudio").addEventListener("click", async () => {
      const box = el("settingsTestResult");
      const ports = [18432, 18433, 18434, 18435, 18436, 18437, 18438];
      box.classList.remove("hidden");
      box.className = "notice";
      box.textContent = "正在扫描本机回环端口 18432–18438...";
      let foundUrl = "";
      for (const port of ports) {
        const candidate = "http://127.0.0.1:" + port;
        try {
          const resp = await httpJsonRequest(candidate + "/api/plugin/ping", "GET", null, {});
          if (resp && (resp.ok || resp.status === 401 || resp.status === 403)) {
            foundUrl = candidate;
            break;
          }
        } catch (_e) {}
      }
      if (foundUrl) {
        el("cfgStudioUrl").value = foundUrl;
        box.className = "notice ok";
        box.textContent = "已发现本机 Studio 服务：" + foundUrl + "，请填入启动日志中的配对令牌后点「测试连接」。";
        toast("已发现 Studio：" + foundUrl);
      } else {
        box.className = "notice warn";
        box.textContent = "未发现运行中的 Studio（18432–18438）。可点「复制引擎启动命令」或展开下方一键配置脚本启动。";
      }
    });
  }
  const setupSel = el("setupTargetSelect");
  function renderSetupWizardSnippet() {
    if (!setupSel || !el("setupSnippetPre")) return;
    const snip = Core.buildMcpClientSnippet(setupSel.value);
    el("setupSnippetPre").textContent = snip.code;
    if (el("setupTargetHint")) el("setupTargetHint").textContent = snip.hint;
  }
  if (setupSel) {
    setupSel.addEventListener("change", renderSetupWizardSnippet);
    renderSetupWizardSnippet();
  }
  if (el("btnCopySetupSnippet")) {
    el("btnCopySetupSnippet").addEventListener("click", () => {
      const pre = el("setupSnippetPre");
      if (pre && pre.textContent) copyText(pre.textContent, "已复制环境/MCP 配置");
    });
  }

  // -------------------------------------------------------------------------
  // v4.2 Card 0: Live Selection Inspector (offline, follows canvas clicks)
  // -------------------------------------------------------------------------
  let lastSelFingerprint = "";
  let lastSelInfo = null;

  function renderSelectedInfo(info) {
    lastSelInfo = info || null;
    const titleEl = el("selTitle");
    const subEl = el("selSubtitle");
    const bodyEl = el("selDetailBody");
    const badgeEl = el("selBomBadge");
    const metricsEl = el("selMetricsText");
    const pinGrid = el("selPinGrid");
    const noteList = el("selNoteList");
    const btnHl = el("btnSelHighlightNet");
    const btnCp = el("btnSelCrossProbe");
    if (!titleEl || !bodyEl) return;

    if (!info) {
      titleEl.textContent = "画布选中件透视";
      subEl.textContent = EDA ? "在原理图或 PCB 点选任意器件 / 焊盘 / 走线即可实时解读" : "独立预览模式：可点顶部「试玩示例板」查看选中解读效果";
      bodyEl.classList.add("hidden");
      if (btnHl) btnHl.disabled = true;
      if (btnCp) btnCp.disabled = true;
      return;
    }

    titleEl.textContent = info.title + (info.lcsc ? " · " + info.lcsc : "");
    subEl.textContent = info.subtitle || "";
    bodyEl.classList.remove("hidden");

    if (badgeEl) {
      if (info.bomBadge) {
        badgeEl.textContent = info.bomBadge;
        badgeEl.className = "sev-tag " + (info.bomTone === "pass" ? "sev-pass" : (info.bomTone === "warn" ? "sev-warn" : ""));
        badgeEl.classList.remove("hidden");
      } else {
        badgeEl.classList.add("hidden");
      }
    }
    if (metricsEl) metricsEl.textContent = (info.metrics || []).join(" · ");
    if (pinGrid) {
      const chips = (info.pins || []).map((p) => '<span class="sel-pin-chip">' + esc(p.num) + ":" + esc(p.net || "NC") + "</span>");
      if (info.extraPinsCount > 0) chips.push('<span class="sel-pin-chip">+' + info.extraPinsCount + "</span>");
      pinGrid.innerHTML = chips.join("");
    }
    if (noteList) {
      noteList.innerHTML = (info.notes || []).map((nt) => "<li>" + esc(nt) + "</li>").join("");
    }
    if (btnHl) btnHl.disabled = !info.primaryNet;
    if (btnCp) btnCp.disabled = !info.designator;
  }

  async function pollActiveSelection(force) {
    if (!EDA) return;
    if (!force && activeTab !== "tools") return;
    try {
      const st = await detectActiveDocState();
      if (st.kind !== "pcb" && st.kind !== "sch") {
        if (force) renderSelectedInfo(null);
        return;
      }
      const ctrl = st.kind === "pcb" ? EDA.pcb_SelectControl : EDA.sch_SelectControl;
      if (!ctrl) return;
      let prims = [];
      if (typeof ctrl.getAllSelectedPrimitives === "function") {
        prims = (await ctrl.getAllSelectedPrimitives()) || [];
      } else if (typeof ctrl.getSelectedPrimitives === "function") {
        prims = (await ctrl.getSelectedPrimitives()) || [];
      }
      if (!Array.isArray(prims) || !prims.length) {
        if (force && lastSelFingerprint !== "") {
          lastSelFingerprint = "";
          renderSelectedInfo(null);
        }
        return;
      }
      const p0 = prims[0];
      const pid = String(safeGet(p0, "getState_PrimitiveId", "primitiveId", "") || "");
      const des = String(safeGet(p0, "getState_Designator", "designator", "") || "");
      const net = String(safeGet(p0, "getState_Net", "net", "") || "");
      const fpKey = st.kind + ":" + pid + ":" + des + ":" + net;
      if (!force && fpKey === lastSelFingerprint) return;
      lastSelFingerprint = fpKey;

      let rawItem = null;
      if (des && !safeGet(p0, "getState_PadNumber", "padNumber", "")) {
        let pins = [];
        try {
          if (st.kind === "pcb" && pid && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId === "function") {
            const rawPins = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
            pins = rawPins.map((rp) => ({
              number: safeGet(rp, "getState_PadNumber", "padNumber", safeGet(rp, "getState_Number", "number", "")),
              name: safeGet(rp, "getState_Name", "name", ""),
              net: safeGet(rp, "getState_Net", "net", ""),
            }));
          } else if (st.kind === "sch" && pid && EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.getAllPinsByPrimitiveId === "function") {
            const rawPins = (await EDA.sch_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
            pins = rawPins.map((rp) => ({
              number: safeGet(rp, "getState_PinNumber", "pinNumber", ""),
              name: safeGet(rp, "getState_PinName", "pinName", ""),
              net: safeGet(rp, "getState_Net", "net", ""),
            }));
          }
        } catch (_ep) {}
        rawItem = {
          kind: "component",
          designator: des,
          value: safeGet(p0, "getState_Value", "value", safeGet(p0, "getState_Name", "name", "")),
          mpn: safeGet(p0, "getState_ManufacturerId", "manufacturerId", ""),
          lcsc: safeGet(p0, "getState_SupplierId", "supplierId", ""),
          footprint: safeGet(p0, "getState_FootprintName", "footprintName", ""),
          layer: safeGet(p0, "getState_Layer", "layer", 1),
          x: safeGet(p0, "getState_X", "x", undefined),
          y: safeGet(p0, "getState_Y", "y", undefined),
          pins,
        };
      } else if (safeGet(p0, "getState_LineWidth", "lineWidth", undefined) !== undefined && net) {
        const sx = Number(safeGet(p0, "getState_StartX", "startX", 0));
        const sy = Number(safeGet(p0, "getState_StartY", "startY", 0));
        const ex = Number(safeGet(p0, "getState_EndX", "endX", sx));
        const ey = Number(safeGet(p0, "getState_EndY", "endY", sy));
        rawItem = {
          kind: "track",
          net,
          widthMil: Number(safeGet(p0, "getState_LineWidth", "lineWidth", 8)),
          lengthMil: Math.hypot(ex - sx, ey - sy),
          layer: safeGet(p0, "getState_Layer", "layer", 1),
        };
      } else if (net || safeGet(p0, "getState_PadNumber", "padNumber", "")) {
        rawItem = {
          kind: "pad",
          designator: des,
          padNumber: safeGet(p0, "getState_PadNumber", "padNumber", "1"),
          net,
          layer: safeGet(p0, "getState_Layer", "layer", 1),
          widthMil: safeGet(p0, "getState_Width", "width", 0),
          heightMil: safeGet(p0, "getState_Height", "height", 0),
        };
      }
      renderSelectedInfo(Core.inspectSelectedPrimitive(rawItem, { basicParts: CATALOG.basicParts || [] }));
    } catch (_e) {}
  }

  if (el("btnRefreshSel")) {
    el("btnRefreshSel").addEventListener("click", () => pollActiveSelection(true));
  }
  if (el("btnSelHighlightNet")) {
    el("btnSelHighlightNet").addEventListener("click", async () => {
      if (!lastSelInfo || !lastSelInfo.primaryNet) return;
      if (!EDA) { toast("示例模式：目标网络 " + lastSelInfo.primaryNet); return; }
      try {
        if (EDA.pcb_SelectControl && typeof EDA.pcb_SelectControl.doSelectPrimitives === "function" && EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
          const lines = (await EDA.pcb_PrimitiveLine.getAll(lastSelInfo.primaryNet)) || [];
          const ids = lines.map((ln) => safeGet(ln, "getState_PrimitiveId", "primitiveId", "")).filter(Boolean);
          if (ids.length) await EDA.pcb_SelectControl.doSelectPrimitives(ids);
          toast("已选中网络 " + lastSelInfo.primaryNet + "（" + ids.length + " 段）");
        } else {
          toast("当前视图不支持自动高亮网络：" + lastSelInfo.primaryNet);
        }
      } catch (_e) {
        toast("高亮网络未成功：" + lastSelInfo.primaryNet);
      }
    });
  }
  if (el("btnSelCrossProbe")) {
    el("btnSelCrossProbe").addEventListener("click", async () => {
      if (!lastSelInfo || !lastSelInfo.designator) return;
      if (!EDA) { toast("示例模式：跨探针目标 " + lastSelInfo.designator); return; }
      try {
        if (EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.doCrossProbeSelect === "function") {
          await EDA.dmt_SelectControl.doCrossProbeSelect([lastSelInfo.designator]);
          toast("已发起跨探针定位：" + lastSelInfo.designator);
        } else {
          await locateDesignatorsOnCanvas([lastSelInfo.designator]);
          toast("已尝试定位：" + lastSelInfo.designator);
        }
      } catch (_e) {
        toast("跨探针定位未成功：" + lastSelInfo.designator);
      }
    });
  }

  // -------------------------------------------------------------------------
  // v4.2 Card 5: Offline Hardware Micro-Calculators (IPC-2152 / Divider / LED)
  // -------------------------------------------------------------------------
  let calcMode = "ipc";
  function renderMicroCalc() {
    const mainEl = el("calcMainOut");
    const subEl = el("calcSubOut");
    if (!mainEl || !subEl) return;
    if (calcMode === "ipc") {
      const res = Core.calcIpc2152Metrics({
        widthMil: Number(el("calcIpcW").value) || 20,
        lengthMil: Number(el("calcIpcL").value) || 1000,
        cuOz: Number(el("calcIpcCu").value) || 1,
        deltaTC: Number(el("calcIpcDt").value) || 20,
        loadA: 1.0,
      });
      mainEl.textContent = res.iMaxA.toFixed(2) + " A";
      subEl.textContent = "R=" + (res.rDcOhm * 1000).toFixed(1) + " mΩ · 1A压降 " + (res.vDropMv || res.rDcOhm * 1000).toFixed(1) + " mV";
    } else if (calcMode === "divider") {
      const fb = el("calcDivMode").value === "fb";
      if (el("calcDivVinLbl")) el("calcDivVinLbl").textContent = fb ? "Vref (V)" : "Vin (V)";
      const res = Core.calcDividerAndLed({
        mode: "divider",
        fbMode: fb,
        vref: fb ? (Number(el("calcDivVin").value) || 0.6) : 0.6,
        vin: fb ? 5.0 : (Number(el("calcDivVin").value) || 24.0),
        rTopKohm: Number(el("calcDivRtop").value) || 100,
        rBotKohm: Number(el("calcDivRbot").value) || 22,
      });
      mainEl.textContent = res.vout.toFixed(3) + " V";
      subEl.textContent = "漏流 " + (res.currentMa * 1000).toFixed(1) + " µA · " + (res.adcSafe3v3 ? "3.3V IO 安全" : "超 3.35V 红线");
    } else {
      const res = Core.calcDividerAndLed({
        mode: "led",
        vin: Number(el("calcLedVin").value) || 5.0,
        vf: Number(el("calcLedVf").value) || 2.0,
        ifMa: Number(el("calcLedIf").value) || 10,
      });
      if (!res.ok) {
        mainEl.textContent = "-";
        subEl.textContent = res.error;
      } else {
        mainEl.textContent = res.rE24Ohm + " Ω (E24)";
        subEl.textContent = "实流 " + res.actualIfMa + " mA · " + res.powerMw + " mW · ≥" + res.minPkg;
      }
    }
  }
  document.querySelectorAll("#calcModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#calcModeGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      calcMode = btn.dataset.calcMode || "ipc";
      el("calcPaneIpc").classList.toggle("hidden", calcMode !== "ipc");
      el("calcPaneDiv").classList.toggle("hidden", calcMode !== "divider");
      el("calcPaneLed").classList.toggle("hidden", calcMode !== "led");
      renderMicroCalc();
    });
  });
  ["calcIpcW", "calcIpcL", "calcIpcCu", "calcIpcDt", "calcDivMode", "calcDivVin", "calcDivRtop", "calcDivRbot", "calcLedVin", "calcLedVf", "calcLedIf"].forEach((id) => {
    const node = el(id);
    if (node) {
      node.addEventListener("input", renderMicroCalc);
      node.addEventListener("change", renderMicroCalc);
    }
  });
  renderMicroCalc();

  // -------------------------------------------------------------------------
  // v4.2 Zero-Install Browser Sample Board Preview (only when outside EasyEDA)
  // -------------------------------------------------------------------------
  if (el("btnLoadSampleBoard")) {
    if (!EDA) el("btnLoadSampleBoard").classList.remove("hidden");
    el("btnLoadSampleBoard").addEventListener("click", () => {
      const sample = Core.getOfflineSampleBoardBundle();
      lastAuditState = sample;
      renderToolsAuditUi(sample);
      const an = el("toolAuditNotice");
      if (an) {
        an.classList.remove("hidden");
        an.className = "notice warn";
        an.textContent = "已加载示例板 " + sample.docName + "（4L " + sample.outlineMm + "，仅用于浏览器试玩体验）。";
      }
      renderSelectedInfo(Core.inspectSelectedPrimitive(sample.sampleSelection, { basicParts: CATALOG.basicParts || [] }));
      const ptree = Core.analyzeSchematicPowerTree(sample.schematicComponents);
      const ptWrap = el("schPowerTreeWrap");
      if (ptWrap) {
        ptWrap.innerHTML = Core.renderMiniPowerTreeSvg(ptree);
        ptWrap.classList.remove("hidden");
      }
      const mcu = sample.schematicComponents.find((c) => c.designator === "U2");
      if (mcu) {
        const pins = Core.generateBoardPinsArtifacts(mcu.designator, mcu.name, mcu.pins);
        if (pins && pins.headerCode) {
          lastPinsHeader = pins.headerCode;
          el("pinsPreview").textContent = pins.headerCode.slice(0, 2000);
          el("pinsPreview").classList.remove("hidden");
          el("btnCopyPins").disabled = false;
          el("btnExportPins").disabled = false;
        }
      }
      const sn = el("schNotice");
      if (sn) {
        sn.classList.remove("hidden");
        sn.className = "notice warn";
        sn.textContent = "示例板电源树检出 " + ptree.warnings.length + " 项排雷预警（含 LED1 缺限流电阻），已同步预览 board_pins.h。";
      }
      toast("已加载示例板试玩数据");
    });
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
    startPluginRpcLoop();
    closeSettingsModal();
    toast("模型连接设置已保存");
  });

  // Restore host right panel when extension closes so EasyEDA UI stays intact
  window.addEventListener("beforeunload", () => {
    try {
      if (closedHostRightPanel && EDA && EDA.sys_PanelControl && typeof EDA.sys_PanelControl.openRightPanel === "function") {
        EDA.sys_PanelControl.openRightPanel();
        closedHostRightPanel = false;
      }
    } catch (_e) {}
  });

  async function revertTxnById(txnId) {
    const entry = txnById.get(String(txnId || ""));
    if (!entry) return { ok: false, error: "UNKNOWN_TXN_ID", message: "未找到对应事务: " + String(txnId || "") };
    return await revertUndoEntry(entry);
  }

  if (typeof window !== "undefined") {
    window.__AEF_PLUGIN_RUNTIME__ = {
      handlePluginRpcRequest,
      applySafeFixActionList,
      beginTxn,
      commitTxn,
      revertUndoEntry,
      revertTxnById,
      getUndoStack: () => undoStack.slice(),
    };
  }

  // Boot
  loadDockPreference();
  loadConfig().then(async () => {
    renderHistoryPanel();
    await refreshBoardCtxBar();
    renderSelectedInfo(null);
    if (EDA) {
      setInterval(() => pollActiveSelection(false), 1500);
    }
    startPluginRpcLoop();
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
