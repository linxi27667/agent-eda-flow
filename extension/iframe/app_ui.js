/* AgentEDA-Flow Companion UI & EasyEDA Pro Host Controller (v4.0.0)
 * Author: Jeason Liu · GitHub: @linxi27667
 * Pure offline vanilla JS, zero external network requests, zero CDNs.
 */
(function () {
  "use strict";

  const CATALOG = window.AGENT_EDA_CATALOG || { version: "4.0.0", stackups: [], basicParts: [] };
  const Core = window.AgentEdaCore;
  const EDA = (typeof window !== "undefined" && (window.eda || (window.parent && window.parent.eda))) || null;

  function el(id) { return document.getElementById(id); }
  function safeGet(o, m, p, fb) { return Core.safeGet(o, m, p, fb); }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderKpis(containerId, items) {
    el(containerId).innerHTML = items.map((k) =>
      '<div class="kpi ' + (k.cls || "") + '"><div class="kpi-label">' + escapeHtml(k.lbl) +
      '</div><div class="kpi-val">' + escapeHtml(k.val) +
      '</div><div class="kpi-sub">' + escapeHtml(k.sub || "") + "</div></div>"
    ).join("");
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
        toast("已保存文件: " + fileName);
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
    toast("已导出文件: " + fileName);
  }

  // Header & Tab Navigation
  el("verPill").textContent = "v" + (CATALOG.version || "4.0.0");
  el("envMeta").textContent = EDA ? "EasyEDA Pro 宿主已就绪（默认零权限离线）" : "独立浏览器预览模式（只读）";
  if (el("stackupCardTitle")) {
    el("stackupCardTitle").textContent = "嘉立创 " + (CATALOG.stackupCount || (CATALOG.stackups || []).length) + " 套真实叠层阻抗速查（单源同步）";
  }
  if (el("bomCardCaption")) {
    el("bomCardCaption").textContent = "比对 " + (CATALOG.basicPartCount || (CATALOG.basicParts || []).length) + " 款立创基础库阻容/二极管基准，按扩展库 ¥20/种 估算可省换料费，支持点击定位与 CSV 导出。";
  }

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const panels = Array.from(document.querySelectorAll(".panel"));
  function switchTab(tabId) {
    tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
    panels.forEach((p) => p.classList.toggle("active", p.id === "panel-" + tabId));
  }
  tabBtns.forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  const urlTab = new URLSearchParams(window.location.search).get("tab");
  const tabAlias = { bom: "preflight", dfm: "preflight" };
  const validTabs = ["cockpit", "impedance", "preflight", "craft", "schaudit", "report", "studio"];
  const resolvedTab = tabAlias[urlTab] || urlTab;
  if (resolvedTab && validTabs.includes(resolvedTab)) {
    switchTab(resolvedTab);
  } else if (EDA && EDA.sys_Storage && typeof EDA.sys_Storage.getExtensionUserConfig === "function") {
    Promise.resolve(EDA.sys_Storage.getExtensionUserConfig("aef_initial_tab"))
      .then((saved) => {
        const mapped = tabAlias[saved] || saved;
        if (mapped && validTabs.includes(mapped)) switchTab(mapped);
      })
      .catch(() => undefined);
  }

  // -------------------------------------------------------------------------
  // Canvas Locate & Highlight Helpers
  // -------------------------------------------------------------------------
  async function locatePrimitiveById(primId, domain) {
    if (!EDA || !primId) {
      toast("请在嘉立创 EDA 编辑器内打开本插件后点击定位。");
      return false;
    }
    try {
      if (domain === "sch" && EDA.sch_SelectControl) {
        if (typeof EDA.sch_SelectControl.clearSelected === "function") await EDA.sch_SelectControl.clearSelected();
        await EDA.sch_SelectControl.doSelectPrimitives([primId]);
        if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
          await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
        }
        return true;
      }
      if (EDA.pcb_SelectControl) {
        if (typeof EDA.pcb_SelectControl.clearSelected === "function") await EDA.pcb_SelectControl.clearSelected();
        await EDA.pcb_SelectControl.doSelectPrimitives([primId]);
        if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
          await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
        }
        return true;
      }
    } catch (err) {
      toast("定位图元失败: " + (err && err.message ? err.message : String(err)));
    }
    return false;
  }

  async function highlightNetOnPcb(netName) {
    if (!EDA || !EDA.pcb_Net || !netName) return;
    try {
      if (typeof EDA.pcb_Net.unhighlightAllNets === "function") await EDA.pcb_Net.unhighlightAllNets();
      if (typeof EDA.pcb_Net.highlightNet === "function") await EDA.pcb_Net.highlightNet(netName);
      if (typeof EDA.pcb_Net.selectNet === "function") await EDA.pcb_Net.selectNet(netName);
      if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.zoomToSelectedPrimitives === "function") {
        await EDA.dmt_EditorControl.zoomToSelectedPrimitives();
      }
      toast("已高亮网络: " + netName);
    } catch (err) {
      toast("高亮网络失败: " + (err && err.message ? err.message : String(err)));
    }
  }

  async function locateDesignatorsOnCanvas(refList) {
    if (!EDA || !refList || !refList.length) {
      toast("未检测到 EasyEDA 宿主或无可定位位号。");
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
          toast("已在 " + ctx.name + " 画布高亮定位: " + refList.join(", "));
          return true;
        }
      } catch (_e) {}
    }
    toast("当前画布未找到位号: " + refList.join(", "));
    return false;
  }

  async function readPcbOutlineAndComps() {
    let polylines = [];
    let comps = [];
    try {
      if (EDA && EDA.pcb_PrimitivePolyline && typeof EDA.pcb_PrimitivePolyline.getAll === "function") {
        polylines = (await EDA.pcb_PrimitivePolyline.getAll(undefined, 11)) || [];
        if (!polylines.length) {
          const allPl = (await EDA.pcb_PrimitivePolyline.getAll()) || [];
          polylines = allPl.filter((pl) => Number(safeGet(pl, "getState_Layer", "layer", 0)) === 11);
        }
      }
    } catch (_e) {}
    try {
      if (EDA && EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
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

  // =========================================================================
  // TAB 1: Interactive Cross-Section + Stackups + IPC-2152 + Rule Injection
  // =========================================================================
  const stackupSelect = el("stackupSelect");
  (CATALOG.stackups || []).forEach((st) => {
    const opt = document.createElement("option");
    opt.value = st.stackup;
    opt.textContent = st.stackup + " (" + st.layers + "L)";
    stackupSelect.appendChild(opt);
  });

  function currentStackup() {
    const code = stackupSelect.value;
    return (CATALOG.stackups || []).find((x) => x.stackup === code) || (CATALOG.stackups || [])[0] || {};
  }

  let simMode = "cpwg";

  function snapSimulatorToOptimal() {
    const st = currentStackup();
    if (!st.stackup) return;
    const wSl = el("simWidthSlider");
    const gSl = el("simGapSlider");
    if (!wSl || !gSl) return;
    let optW = 13.0;
    let optG = 12.0;
    if (simMode === "cpwg") {
      optW = Number((st.rf_50ohm_cpwg_12mil_gap && st.rf_50ohm_cpwg_12mil_gap.solved_width_mil) || 13.1);
      optG = 12.0;
    } else if (simMode === "microstrip") {
      optW = Number((st.rf_50ohm_microstrip && st.rf_50ohm_microstrip.solved_width_mil) || 14.7);
      optG = 12.0;
    } else if (simMode === "diff90") {
      optW = Number((st.usb_90ohm_diff_7mil_space && st.usb_90ohm_diff_7mil_space.solved_width_mil) || 11.9);
      optG = 7.0;
    } else if (simMode === "diff100") {
      optW = Number((st.eth_can_100ohm_diff_8mil_space && st.eth_can_100ohm_diff_8mil_space.solved_width_mil) || 9.8);
      optG = 8.0;
    }
    wSl.max = String(Math.max(40, Math.ceil(optW * 1.8)));
    wSl.value = String(Math.max(3.5, optW));
    gSl.value = String(Math.max(4.0, Math.min(25, optG)));
    renderInteractiveSimulator();
  }

  function renderInteractiveSimulator() {
    const wrap = el("stackupSvgWrap");
    const wSl = el("simWidthSlider");
    const gSl = el("simGapSlider");
    const lSl = el("simLoadSlider");
    if (!wrap || !wSl || !gSl || !lSl) return;
    const st = currentStackup();
    if (!st.stackup) return;
    const ref = st.rf_50ohm_cpwg_12mil_gap || {};
    const hMil = Number(ref.prepreg_h_mil) || 8.28;
    const er = Number(ref.er) || 4.4;
    const cuOz = String(st.stackup || "").includes("2OZ") ? 2.0 : 1.0;

    const wMil = Number(wSl.value) || 13.0;
    const gapMil = Number(gSl.value) || 12.0;
    const loadA = Number(lSl.value) || 1.5;

    const gapRow = el("simGapRow");
    const gapLabel = el("simGapLabel");
    if (gapRow) gapRow.style.opacity = simMode === "microstrip" ? "0.42" : "1";
    gSl.disabled = simMode === "microstrip";
    if (gapLabel) {
      gapLabel.textContent = (simMode === "diff90" || simMode === "diff100") ? "差分边沿距 S" : "共面铺铜缝 G";
    }

    let targetZ = 50;
    let computedZ = 50;
    if (simMode === "microstrip") {
      targetZ = 50;
      computedZ = Core.calcMicrostripZ0(wMil, hMil, er, cuOz).z0;
    } else if (simMode === "diff90") {
      targetZ = 90;
      computedZ = Core.calcDiffMicrostripZdiff(wMil, gapMil, hMil, er, cuOz).zDiff;
    } else if (simMode === "diff100") {
      targetZ = 100;
      computedZ = Core.calcDiffMicrostripZdiff(wMil, gapMil, hMil, er, cuOz).zDiff;
    } else {
      targetZ = 50;
      computedZ = Core.calcCpwgZ0(wMil, gapMil, hMil, er, cuOz).z0;
    }

    el("simWidthVal").textContent = wMil.toFixed(1) + " mil";
    el("simGapVal").textContent = simMode === "microstrip" ? "无" : (gapMil.toFixed(1) + " mil");
    el("simLoadVal").textContent = loadA.toFixed(1) + " A";

    wrap.innerHTML = Core.renderStackupCrossSectionSvg(st, {
      mode: simMode,
      widthMil: wMil,
      gapMil,
      loadA,
      cuOz,
      computedZ,
      targetZ,
    });

    const ipc = Core.calcIpc2152Metrics({
      widthMil: wMil,
      lengthMil: 1000,
      cuOz,
      isInner: false,
      deltaTC: 20,
      loadA,
    });
    const dtBadge = el("simDtBadge");
    const fill = el("simThermalFill");
    if (dtBadge) {
      dtBadge.textContent = ipc.estDeltaTC.toFixed(1) + " °C";
      dtBadge.style.color = ipc.estDeltaTC <= 20 ? "#15803D" : (ipc.estDeltaTC <= 40 ? "#B45309" : "#DC2626");
    }
    if (fill) {
      const pct = Math.max(4, Math.min(100, (ipc.estDeltaTC / 60) * 100));
      fill.style.width = pct.toFixed(1) + "%";
      fill.style.backgroundColor = ipc.estDeltaTC <= 20 ? "#15803D" : (ipc.estDeltaTC <= 40 ? "#B45309" : "#DC2626");
    }
    if (el("simDropVal")) el("simDropVal").textContent = "压降 ΔV: " + ipc.vDropMv.toFixed(1) + " mV";
    if (el("simImaxVal")) el("simImaxVal").textContent = "20°C载流: " + ipc.iMaxA.toFixed(2) + " A";
  }

  document.querySelectorAll("#simModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#simModeGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      simMode = btn.dataset.simMode || "cpwg";
      snapSimulatorToOptimal();
    });
  });
  if (el("btnSimReset")) el("btnSimReset").addEventListener("click", snapSimulatorToOptimal);
  ["simWidthSlider", "simGapSlider", "simLoadSlider"].forEach((id) => {
    if (el(id)) el(id).addEventListener("input", renderInteractiveSimulator);
  });

  function renderStackup() {
    const st = currentStackup();
    if (!st.stackup) return;
    el("stackupDesc").textContent = st.description || "";
    const cpwg = st.rf_50ohm_cpwg_12mil_gap || {};
    const ms = st.rf_50ohm_microstrip || {};
    const usb = st.usb_90ohm_diff_7mil_space || {};
    const eth = st.eth_can_100ohm_diff_8mil_space || {};

    renderKpis("impKpis", [
      { lbl: "50Ω RF CPWG (12mil 缝)", val: (cpwg.solved_width_mil || "-") + " mil", sub: (cpwg.solved_width_mm || "-") + " mm", cls: "pass" },
      { lbl: "90Ω USB 差分 (7mil 距)", val: (usb.solved_width_mil || "-") + " mil", sub: (usb.solved_width_mm || "-") + " mm" },
      { lbl: "100Ω ETH/CAN/MIPI (8mil)", val: (eth.solved_width_mil || "-") + " mil", sub: (eth.solved_width_mm || "-") + " mm" },
      { lbl: "介质厚 / 介电常数", val: (cpwg.prepreg_h_mil || "-") + " mil", sub: "Er = " + (cpwg.er || "-") },
    ]);

    const rows = [
      ["50Ω 射频共面波导 (CPWG)", "L1-GND 同层地缝 12 mil", cpwg],
      ["50Ω 表层微带线 (Microstrip)", "无共面地缝纯微带", ms],
      ["90Ω USB 2.0 差分对", "边沿耦合线距 7 mil", usb],
      ["100Ω 以太网 / CAN / MIPI 差分", "边沿耦合线距 8 mil", eth],
    ];
    el("impTableBody").innerHTML = rows.map(([name, modeDesc, d]) =>
      "<tr><td><strong>" + escapeHtml(name) + "</strong></td><td>" + escapeHtml(modeDesc) +
      '</td><td class="mono">' + escapeHtml(d.solved_width_mil) +
      '</td><td class="mono">' + escapeHtml(d.solved_width_mm) +
      '</td><td class="mono">' + escapeHtml(d.computed_ohm) + " Ω</td></tr>"
    ).join("");

    const sweep = Array.isArray(st.rf_50ohm_cpwg_gap_sweep) ? st.rf_50ohm_cpwg_gap_sweep : [];
    const sweepBody = el("cpwgSweepBody");
    if (sweepBody) {
      sweepBody.innerHTML = sweep.length
        ? sweep.map((r) => {
          const tagCls = r.within_5pct ? "sev-pass" : (Math.abs(r.delta_pct) <= 8 ? "sev-warn" : "sev-error");
          const advice = r.within_5pct ? "推荐匹配区间" : (r.delta_pct < 0 ? "间隙偏紧，阻抗偏低" : "近似纯微带，略偏高");
          return "<tr>" +
            '<td class="mono">' + escapeHtml(r.trace_width_mil) + " mil</td>" +
            '<td class="mono">' + escapeHtml(r.pour_gap_mil) + " mil</td>" +
            '<td class="mono"><strong>' + escapeHtml(r.computed_ohm) + " Ω</strong></td>" +
            '<td class="mono">' + (r.delta_pct >= 0 ? "+" : "") + escapeHtml(r.delta_pct) + "%</td>" +
            '<td><span class="sev-tag ' + tagCls + '">' + escapeHtml(advice) + "</span></td>" +
            "</tr>";
        }).join("")
        : '<tr><td colspan="5" class="caption">当前叠层未配置间隙扫描。</td></tr>';
    }
  }

  function renderIpc() {
    const w = Math.max(2, Number(el("ipcWidth").value) || 20);
    const len = Math.max(10, Number(el("ipcLen").value) || 1000);
    const cu = Math.max(0.5, Number(el("ipcCu").value) || 1.0);
    const isInner = el("ipcLayer").value === "inner";
    const dt = Math.max(1, Number(el("ipcDt").value) || 20);
    const load = Math.max(0.01, Number(el("ipcLoad").value) || 1.0);

    const thickMil = cu * 1.378;
    const areaSqMil = Math.max(1.0, w * thickMil);
    const k = isInner ? 0.024 : 0.048;
    const iMax = k * Math.pow(dt, 0.44) * Math.pow(areaSqMil, 0.725);
    const opT = 25.0 + dt;
    const rho = 0.6787 * (1.0 + 0.00393 * (opT - 20.0));
    const rDc = (rho * 1e-6) * (len / 1000.0) / (areaSqMil * 1e-6);
    const vDropMv = load * rDc * 1000.0;
    const pLossMw = load * load * rDc * 1000.0;
    const marginOk = iMax >= load;

    renderKpis("ipcKpis", [
      { lbl: "最大允许载流 (ΔT=" + dt + "°C)", val: iMax.toFixed(2) + " A", sub: marginOk ? "裕量充足" : "超过温升限额", cls: marginOk ? "pass" : "err" },
      { lbl: "直流铜箔电阻", val: (rDc * 1000).toFixed(1) + " mΩ", sub: (w * 0.0254).toFixed(3) + " mm 线宽" },
      { lbl: "直流压降 ΔV", val: vDropMv.toFixed(1) + " mV", sub: "负载 " + load.toFixed(2) + " A", cls: vDropMv > 100 ? "warn" : "" },
      { lbl: "铜损发热功耗", val: pLossMw.toFixed(1) + " mW", sub: isInner ? "内层散热折减" : "外层空气对流" },
    ]);
  }

  stackupSelect.addEventListener("change", () => {
    renderStackup();
    snapSimulatorToOptimal();
  });
  ["ipcWidth", "ipcLen", "ipcCu", "ipcLayer", "ipcDt", "ipcLoad"].forEach((id) => {
    el(id).addEventListener("input", renderIpc);
    el(id).addEventListener("change", renderIpc);
  });
  renderStackup();
  snapSimulatorToOptimal();
  renderIpc();

  // Rule Injection
  let plannedRuleItems = [];

  el("btnScanRules").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_Net) {
      el("ruleStatus").className = "notice";
      el("ruleStatus").textContent = "请在嘉立创 EDA 专业版 PCB 页面打开本插件后再点击「扫描当前 PCB 网络」。";
      return;
    }
    let nets = [];
    try {
      if (typeof EDA.pcb_Net.getAllNetsName === "function") nets = (await EDA.pcb_Net.getAllNetsName()) || [];
      else if (typeof EDA.pcb_Net.getAllNetName === "function") nets = (await EDA.pcb_Net.getAllNetName()) || [];
    } catch (err) {
      el("ruleStatus").className = "notice err";
      el("ruleStatus").textContent = "读取 PCB 网络失败（请确认当前位于 PCB 标签页）：" + (err && err.message ? err.message : String(err));
      return;
    }

    const st = currentStackup();
    const usbW = (st.usb_90ohm_diff_7mil_space && st.usb_90ohm_diff_7mil_space.solved_width_mil) || "-";
    const ethW = (st.eth_can_100ohm_diff_8mil_space && st.eth_can_100ohm_diff_8mil_space.solved_width_mil) || "-";
    const rfW = (st.rf_50ohm_cpwg_12mil_gap && st.rf_50ohm_cpwg_12mil_gap.solved_width_mil) || "-";

    const cls = Core.classifyNetsForRules(nets);
    plannedRuleItems = [];
    for (const p of cls.usb90Pairs) {
      plannedRuleItems.push({
        kind: "DIFF_PAIR",
        kindLabel: "差分对 (90Ω)",
        name: p.name,
        pos: p.pos,
        neg: p.neg,
        netsText: p.pos + " / " + p.neg,
        spec: st.stackup + " 推荐 " + usbW + " mil (距 7mil)",
      });
    }
    for (const p of cls.diff100Pairs) {
      plannedRuleItems.push({
        kind: "DIFF_PAIR",
        kindLabel: "差分对 (100Ω)",
        name: p.name,
        pos: p.pos,
        neg: p.neg,
        netsText: p.pos + " / " + p.neg,
        spec: st.stackup + " 推荐 " + ethW + " mil (距 8mil)",
      });
    }
    if (cls.rf50Nets.length) {
      plannedRuleItems.push({
        kind: "NET_CLASS",
        kindLabel: "网络类 (50Ω RF)",
        name: "AEF_RF_50OHM",
        nets: cls.rf50Nets,
        color: { r: 180, g: 35, b: 24, alpha: 1 },
        netsText: cls.rf50Nets.join(", "),
        spec: st.stackup + " CPWG " + rfW + " mil",
      });
    }
    if (cls.powerNets.length) {
      plannedRuleItems.push({
        kind: "NET_CLASS",
        kindLabel: "网络类 (电源轨)",
        name: "AEF_POWER_RAILS",
        nets: cls.powerNets,
        color: { r: 154, g: 91, b: 19, alpha: 1 },
        netsText: cls.powerNets.slice(0, 8).join(", ") + (cls.powerNets.length > 8 ? " 等 " + cls.powerNets.length + " 轨" : ""),
        spec: "建议 18~40 mil 宽主干",
      });
    }
    for (const grp of cls.eqGroups) {
      plannedRuleItems.push({
        kind: "EQ_GROUP",
        kindLabel: "等长网络组",
        name: grp.name,
        nets: grp.nets,
        color: { r: 14, g: 107, b: 71, alpha: 1 },
        netsText: grp.nets.slice(0, 8).join(", ") + (grp.nets.length > 8 ? " 等 " + grp.nets.length + " 网" : ""),
        spec: "推荐等长公差 ±" + grp.tolMil + " mil",
      });
    }

    el("btnApplyRules").disabled = plannedRuleItems.length === 0;
    if (!plannedRuleItems.length) {
      el("ruleStatus").className = "notice";
      el("ruleStatus").textContent = "已扫描 " + cls.totalNets + " 个命名网络，未发现符合命名规范的差分对/高速等长组/射频电源类。";
      el("ruleTableBody").innerHTML = '<tr><td colspan="5" class="caption">无待灌入规则项。</td></tr>';
      return;
    }

    const tiers = Core.classifyImpedanceTiers(nets, st);
    const tierNote = " [四梯队：T1严控=" + (tiers.tier1Rf50.length + tiers.tier1Usb90.length + tiers.tier1Diff100.length) +
      " | T2参考连续=" + tiers.tier2RefNets.length +
      " | T3端接差分(免阻抗条)=" + tiers.tier3IndDiff120.length +
      " | T4开尔文反馈=" + tiers.tier4KelvinFb.length + "]";

    el("ruleStatus").className = "notice ok";
    el("ruleStatus").textContent = "已扫描 " + cls.totalNets + " 个命名网络，自动识别 " + plannedRuleItems.length + " 组可灌入规则；请勾选后点击「灌入选中规则到 PCB」。" + tierNote;
    el("ruleTableBody").innerHTML = plannedRuleItems.map((it, idx) =>
      "<tr>" +
      '<td><input type="checkbox" class="rule-chk" data-idx="' + idx + '" checked /></td>' +
      '<td><span class="sev-tag sev-pass">' + escapeHtml(it.kindLabel) + "</span></td>" +
      '<td class="mono"><strong>' + escapeHtml(it.name) + "</strong></td>" +
      '<td class="mono">' + escapeHtml(it.netsText) + "</td>" +
      '<td class="mono">' + escapeHtml(it.spec) + "</td>" +
      "</tr>"
    ).join("");
  });

  el("chkAllRules").addEventListener("change", () => {
    const v = el("chkAllRules").checked;
    document.querySelectorAll(".rule-chk").forEach((c) => { c.checked = v; });
  });

  el("btnApplyRules").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_Drc || !plannedRuleItems.length) return;
    const selected = Array.from(document.querySelectorAll(".rule-chk"))
      .filter((c) => c.checked)
      .map((c) => plannedRuleItems[Number(c.dataset.idx)]);
    if (!selected.length) {
      toast("请至少勾选一项规则");
      return;
    }

    // Read existing rules to avoid duplicate collisions
    const existingDiff = new Set();
    const existingCls = new Set();
    const existingEq = new Set();
    try {
      const ds = (await EDA.pcb_Drc.getAllDifferentialPairs()) || [];
      if (Array.isArray(ds)) ds.forEach((d) => existingDiff.add(String(d.name || d.differentialPairName || "").toUpperCase()));
    } catch (_e) {}
    try {
      const cs = (await EDA.pcb_Drc.getAllNetClasses()) || [];
      if (Array.isArray(cs)) cs.forEach((c) => existingCls.add(String(c.name || c.netClassName || "").toUpperCase()));
    } catch (_e) {}
    try {
      const eqs = (await EDA.pcb_Drc.getAllEqualLengthNetGroups()) || [];
      if (Array.isArray(eqs)) eqs.forEach((e) => existingEq.add(String(e.name || e.equalLengthNetGroupName || "").toUpperCase()));
    } catch (_e) {}

    let created = 0;
    let skipped = 0;
    let failed = 0;

    for (const item of selected) {
      try {
        if (item.kind === "DIFF_PAIR") {
          if (existingDiff.has(item.name.toUpperCase())) { skipped += 1; continue; }
          const ok = await EDA.pcb_Drc.createDifferentialPair(item.name, item.pos, item.neg);
          if (ok !== false) created += 1; else skipped += 1;
        } else if (item.kind === "NET_CLASS") {
          if (existingCls.has(item.name.toUpperCase())) { skipped += 1; continue; }
          const ok = await EDA.pcb_Drc.createNetClass(item.name, item.nets, item.color);
          if (ok !== false) created += 1; else skipped += 1;
        } else if (item.kind === "EQ_GROUP") {
          if (existingEq.has(item.name.toUpperCase())) { skipped += 1; continue; }
          const ok = await EDA.pcb_Drc.createEqualLengthNetGroup(item.name, item.nets, item.color);
          if (ok !== false) created += 1; else skipped += 1;
        }
      } catch (_e) {
        failed += 1;
      }
    }

    el("ruleStatus").className = failed ? "notice warn" : "notice ok";
    el("ruleStatus").textContent = "规则灌入完成：成功新建 " + created + " 项，已存在跳过 " + skipped + " 项" + (failed ? "，失败 " + failed + " 项" : "") + "。可在「设计 -> 设计规则」中查看。";
    toast("已向 PCB 灌入 " + created + " 项差分/网络类/等长规则");
  });

  // =========================================================================
  // TAB 2: Free-Prototype Pre-Flight + Paid-Via One-Click Fix + Skew + BOM
  // =========================================================================
  // v3.9: Collect BOTH free pads AND component footprint pins (`pcb_PrimitiveComponent.getAllPinsByPrimitiveId`)
  // with exact single-pass rotation (never double-rotating already-rotated width/height).
  async function collectAllBoardPads() {
    const out = [];
    const seen = new Set();
    function pushPad(p, compDes) {
      const pid = String(safeGet(p, "getState_PrimitiveId", "primitiveId", "") || "");
      const x = Number(safeGet(p, "getState_X", "x", NaN));
      const y = Number(safeGet(p, "getState_Y", "y", NaN));
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      const key = pid || (Math.round(x * 10) + "_" + Math.round(y * 10) + "_" + (compDes || ""));
      if (seen.has(key)) return;
      seen.add(key);

      const padInfo = safeGet(p, "getState_Pad", "pad", null);
      const holeInfo = safeGet(p, "getState_Hole", "hole", null);
      const holeD = Array.isArray(holeInfo) && holeInfo.length >= 2 ? Number(holeInfo[1] || 0) : 0;
      const rot = Core.normAngle360(safeGet(p, "getState_Rotation", "rotation", 0));
      let pw = NaN;
      let ph = NaN;
      let alreadyRotated = false;
      if (Array.isArray(padInfo) && padInfo.length >= 3) {
        // EasyEDA Pro V4 getState_Pad() returns local [shape, width, height] before pad rotation
        pw = Number(padInfo[1]);
        ph = Number(padInfo[2] || padInfo[1]);
      } else {
        pw = Number(safeGet(p, "getState_Width", "width", NaN));
        ph = Number(safeGet(p, "getState_Height", "height", NaN));
        alreadyRotated = true;
      }
      if (!Number.isFinite(pw) || pw <= 2) pw = 32;
      if (!Number.isFinite(ph) || ph <= 2) ph = 32;
      if (!alreadyRotated && Math.abs((rot % 180) - 90) < 15) {
        const tmp = pw; pw = ph; ph = tmp;
      }
      const num = String(safeGet(p, "getState_PadNumber", "padNumber", "") || "");
      out.push({
        pid,
        ref: compDes ? (compDes + "." + num) : (num || "(" + Math.round(x) + "," + Math.round(y) + ")"),
        x,
        y,
        w: pw,
        h: ph,
        hw: pw * 0.5,
        hh: ph * 0.5,
        alreadyRotated: true,
        rotation: rot,
        holeD: Number.isFinite(holeD) ? holeD : 0,
        net: String(safeGet(p, "getState_Net", "net", "") || ""),
        layer: Number(safeGet(p, "getState_Layer", "layer", 0)),
      });
    }
    try {
      if (EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
        const freePads = (await EDA.pcb_PrimitivePad.getAll()) || [];
        for (const p of freePads) pushPad(p, "");
      }
    } catch (_e) {}
    try {
      if (
        EDA.pcb_PrimitiveComponent &&
        typeof EDA.pcb_PrimitiveComponent.getAll === "function" &&
        typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId === "function"
      ) {
        const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
        const batchSize = 25;
        for (let i = 0; i < comps.length; i += batchSize) {
          const chunk = comps.slice(i, i + batchSize);
          await Promise.all(chunk.map(async (c) => {
            const cpid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
            const des = String(safeGet(c, "getState_Designator", "designator", "") || "");
            if (!cpid) return;
            try {
              const pins = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cpid)) || [];
              for (const pin of pins) pushPad(pin, des);
            } catch (_e2) {}
          }));
        }
      }
    } catch (_e) {}
    return out;
  }

  let lastPaidViaPids = [];

  el("btnScanPreflight").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveVia) {
      el("dfmStatus").className = "notice";
      el("dfmStatus").textContent = "请在嘉立创 EDA 专业版 PCB 编辑界面打开此插件后点击「扫描当前 PCB 前检」。";
      return;
    }

    const findings = [];
    lastPaidViaPids = [];
    let viaCount = 0;
    let lineCount = 0;
    let layerCount = 0;
    let viaInPadCount = 0;

    const { bbox } = await readPcbOutlineAndComps();
    try {
      if (EDA.pcb_Layer && typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
        layerCount = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 0;
      }
    } catch (_e) {}

    // Check 100x100mm JLCPCB free-prototype threshold
    const freeSizeOk = bbox ? (bbox.widthMm <= 100.05 && bbox.heightMm <= 100.05) : null;
    if (bbox && !freeSizeOk) {
      findings.push({
        sev: "WARN",
        rule: "JLC_FREE_100X100",
        target: "BoardOutline",
        msg: "当前板框 " + bbox.widthMm.toFixed(1) + " × " + bbox.heightMm.toFixed(1) + " mm 超过嘉立创 100 × 100 mm 免费打样券门槛。",
        pid: "",
      });
    }

    const allBoardPads = await collectAllBoardPads();
    const smdPads = allBoardPads.filter((p) => p.holeD <= 0 && (p.layer === 1 || p.layer === 2));

    let viaWallSummary = { drillWallErrors: [], drillWallWarnings: [], slotWarnings: [], maxSlotSpanMm: 0 };
    try {
      const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
      viaCount = vias.length;
      const viaRecords = [];
      for (const v of vias) {
        const pid = safeGet(v, "getState_PrimitiveId", "primitiveId", "");
        const holeMil = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", 0));
        const diamMil = Number(safeGet(v, "getState_Diameter", "diameter", 0));
        const net = String(safeGet(v, "getState_Net", "net", "-") || "-");
        const vx = Number(safeGet(v, "getState_X", "x", NaN));
        const vy = Number(safeGet(v, "getState_Y", "y", NaN));
        if (Number.isFinite(vx) && Number.isFinite(vy)) {
          viaRecords.push({ pid, x: vx, y: vy, diameter: diamMil || 24, holeDiameter: holeMil || 12, net });
        }
        if (holeMil > 0 && (holeMil < 11.7 || diamMil < 19.5)) {
          lastPaidViaPids.push(pid);
          findings.push({
            sev: "WARN",
            rule: "JLC_PAID_MICROVIA",
            target: "Via (" + net + ")",
            msg: "孔径 " + holeMil.toFixed(1) + " mil / 盘径 " + diamMil.toFixed(1) + " mil 低于免费过孔门槛 (12/20 mil)，可能加收小孔工艺费。",
            pid,
          });
        }
      }
      // v3.9: Exact rotated small-SMD pad via-in-pad / annular-ring overlap audit (excludes large thermal EPADs >= 75 mil)
      const vipHits = Core.auditSmallSmdViaInPad(smdPads, viaRecords, { minDamMil: 0.0 });
      viaInPadCount = vipHits.length;
      for (const hit of vipHits.slice(0, 20)) {
        findings.push({
          sev: hit.drillInsidePad ? "ERROR" : "WARN",
          rule: "JLC_SMALL_SMD_VIA_IN_PAD",
          target: "Via (" + hit.net + ")",
          msg: (hit.drillInsidePad ? "钻孔落入旋转小焊盘铜面" : "过孔焊环压进旋转小焊盘边缘") +
            "（焊环距 " + hit.ringGapMil + " mil，钻孔距 " + hit.drillGapMil + " mil），存在回流偷锡/立碑风险，建议外移并留 >= 4 mil 绿油桥。",
          pid: hit.pid,
        });
      }
      // v3.9: Via drill-wall & inner-plane anti-pad Swiss-cheese slot check
      viaWallSummary = Core.auditViaWallAndAntiPadSlots(viaRecords);
      for (const dw of viaWallSummary.drillWallErrors.slice(0, 10)) {
        findings.push({
          sev: "ERROR",
          rule: "JLC_VIA_DRILL_WALL",
          target: dw.nets.join(" / "),
          msg: "不同网过孔孔壁距仅 " + dw.wallMil + " mil (" + dw.wallMm + " mm < 0.254 mm 嘉立创钻孔底线)，存在破壁/CAF 风险。",
          pid: dw.pid,
        });
      }
      for (const sl of viaWallSummary.slotWarnings.slice(0, 8)) {
        findings.push({
          sev: "WARN",
          rule: "VIA_WALL_ANTIPAD_SLOT",
          target: sl.viaCount + " 孔 (" + sl.spanMm + "mm 槽)",
          msg: "一字排开过孔（" + sl.nets.slice(0, 4).join(", ") + "）在内层形成 " + sl.spanMil + " mil (" + sl.spanMm + " mm) 反焊盘连槽，高速/大电流区建议两排交错（>=45 mil）。",
          pid: sl.pid,
        });
      }
    } catch (_e) {}

    try {
      if (EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
        const lines = (await EDA.pcb_PrimitiveLine.getAll()) || [];
        lineCount = lines.length;
        for (const ln of lines) {
          const pid = safeGet(ln, "getState_PrimitiveId", "primitiveId", "");
          const wMil = Number(safeGet(ln, "getState_LineWidth", "lineWidth", 0));
          const net = String(safeGet(ln, "getState_Net", "net", "-") || "-");
          if (wMil > 0 && wMil < 3.9) {
            findings.push({
              sev: "ERROR",
              rule: "JLC_MIN_TRACE_WIDTH",
              target: "Track (" + net + ")",
              msg: "线宽 " + wMil.toFixed(2) + " mil 低于 4 mil 常规四层下限，存在加价或蚀刻断线风险。",
              pid,
            });
          }
        }
      }
    } catch (_e) {}

    el("btnFixPaidVias").disabled = lastPaidViaPids.length === 0;
    const errCnt = findings.filter((f) => f.sev === "ERROR").length;
    const warnCnt = findings.filter((f) => f.sev === "WARN").length;
    el("dfmStatus").className = errCnt ? "notice err" : (warnCnt ? "notice warn" : "notice ok");
    el("dfmStatus").textContent = "前检完成：" + (bbox ? bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + "mm" : "未读到板框") +
      (layerCount ? " (" + layerCount + "层)" : "") + " · " + viaCount + " 过孔 / " + lineCount + " 走线 · " + errCnt + " Error / " + warnCnt + " Warning。";

    renderKpis("dfmKpis", [
      {
        lbl: "板框尺寸 & 免费券",
        val: bbox ? bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + "mm" : "未检测到",
        sub: freeSizeOk === true ? "符合 100×100 免费打样" : (freeSizeOk === false ? "超过 100×100mm" : "请确认板框层"),
        cls: freeSizeOk === true ? "pass" : (freeSizeOk === false ? "warn" : ""),
      },
      {
        lbl: "铜层 / 过孔 / 走线",
        val: (layerCount || "-") + "L / " + viaCount + " 孔",
        sub: lineCount + " 段铜皮走线",
      },
      {
        lbl: "收费微孔 (<12/20mil)",
        val: String(lastPaidViaPids.length),
        sub: lastPaidViaPids.length ? "支持右上角一键修复" : "100% 免费常规过孔",
        cls: lastPaidViaPids.length ? "warn" : "pass",
      },
      {
        lbl: "工艺红线 / 过孔墙槽",
        val: errCnt + "E / " + viaWallSummary.slotWarnings.length + "槽",
        sub: warnCnt + " 项 Warning · 最长连槽 " + viaWallSummary.maxSlotSpanMm.toFixed(1) + " mm",
        cls: errCnt ? "err" : ((warnCnt || viaWallSummary.slotWarnings.length) ? "warn" : "pass"),
      },
    ]);

    if (!findings.length) {
      el("dfmTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 未检出超尺寸、收费微孔或超细走线风险。</td></tr>';
    } else {
      el("dfmTableBody").innerHTML = findings.slice(0, 150).map((f, idx) =>
        "<tr>" +
        '<td><span class="sev-tag ' + (f.sev === "ERROR" ? "sev-error" : "sev-warn") + '">' + f.sev + "</span></td>" +
        '<td class="mono">' + escapeHtml(f.rule) + "</td>" +
        '<td class="mono">' + escapeHtml(f.target) + "</td>" +
        "<td>" + escapeHtml(f.msg) + "</td>" +
        '<td>' + (f.pid ? '<button class="btn btn-sm dfm-loc-btn" data-idx="' + idx + '" type="button">定位图元</button>' : '<span class="caption">-</span>') + "</td>" +
        "</tr>"
      ).join("");
      document.querySelectorAll(".dfm-loc-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = findings[Number(btn.dataset.idx)];
          locatePrimitiveById(item.pid, "pcb");
        });
      });
    }

    // Also audit differential pair & equal-length group trace skew
    const skewRows = [];
    if (EDA.pcb_Drc && EDA.pcb_Net && typeof EDA.pcb_Net.getNetLength === "function") {
      try {
        const diffs = (await EDA.pcb_Drc.getAllDifferentialPairs()) || [];
        if (Array.isArray(diffs)) {
          for (const dp of diffs) {
            const name = dp.name || dp.differentialPairName || "DIFF";
            const pNet = dp.positiveNet || dp.positive || "";
            const nNet = dp.negativeNet || dp.negative || "";
            if (!pNet || !nNet) continue;
            const lp = Number(await EDA.pcb_Net.getNetLength(pNet)) || 0;
            const ln = Number(await EDA.pcb_Net.getNetLength(nNet)) || 0;
            const dl = Math.abs(lp - ln);
            const focusNet = lp < ln ? pNet : nNet;
            skewRows.push({
              kind: "差分对",
              name,
              minL: Math.min(lp, ln),
              maxL: Math.max(lp, ln),
              dl,
              pass: dl <= 20,
              focusNet,
            });
          }
        }
      } catch (_e) {}
      try {
        const eqs = (await EDA.pcb_Drc.getAllEqualLengthNetGroups()) || [];
        if (Array.isArray(eqs)) {
          for (const g of eqs) {
            const name = g.name || g.equalLengthNetGroupName || "EQ";
            const ns = g.nets || [];
            if (!ns.length) continue;
            let minL = Infinity;
            let maxL = -Infinity;
            let minNet = ns[0];
            for (const net of ns) {
              const l = Number(await EDA.pcb_Net.getNetLength(net)) || 0;
              if (l < minL) { minL = l; minNet = net; }
              if (l > maxL) maxL = l;
            }
            const dl = Number.isFinite(minL) ? (maxL - minL) : 0;
            skewRows.push({
              kind: "等长组 (" + ns.length + "网)",
              name,
              minL: Number.isFinite(minL) ? minL : 0,
              maxL: Number.isFinite(maxL) ? maxL : 0,
              dl,
              pass: dl <= 80,
              focusNet: minNet,
            });
          }
        }
      } catch (_e) {}
    }

    if (!skewRows.length) {
      el("skewTableBody").innerHTML = '<tr><td colspan="6" class="caption">当前 PCB 尚未定义差分对或等长网络组（可在 Tab 1 一键灌入后再复测）。</td></tr>';
    } else {
      el("skewTableBody").innerHTML = skewRows.map((r, idx) =>
        "<tr>" +
        "<td>" + escapeHtml(r.kind) + "</td>" +
        '<td class="mono"><strong>' + escapeHtml(r.name) + "</strong></td>" +
        '<td class="mono">' + r.minL.toFixed(1) + " / " + r.maxL.toFixed(1) + "</td>" +
        '<td class="mono">' + r.dl.toFixed(1) + " mil (" + (r.dl * 0.0254).toFixed(2) + " mm)</td>" +
        '<td><span class="sev-tag ' + (r.pass ? "sev-pass" : "sev-warn") + '">' + (r.pass ? "OK" : "SKEW") + "</span></td>" +
        '<td><button class="btn btn-sm skew-loc-btn" data-idx="' + idx + '" type="button">高亮短线</button></td>' +
        "</tr>"
      ).join("");
      document.querySelectorAll(".skew-loc-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = skewRows[Number(btn.dataset.idx)];
          highlightNetOnPcb(item.focusNet);
        });
      });
    }
  });

  el("btnFixPaidVias").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveVia || !lastPaidViaPids.length) return;
    let fixed = 0;
    let failed = 0;
    for (const pid of lastPaidViaPids) {
      try {
        const ok = await EDA.pcb_PrimitiveVia.modify(pid, { holeDiameter: 12.1, diameter: 24.2 });
        if (ok !== false) fixed += 1; else failed += 1;
      } catch (_e) {
        failed += 1;
      }
    }
    el("dfmStatus").className = failed ? "notice warn" : "notice ok";
    el("dfmStatus").textContent = "收费过孔批量修复完成：已将 " + fixed + " 颗小孔升级为免费 24.2/12.1 mil" + (failed ? "（失败 " + failed + " 颗）" : "") + "；建议重新运行 DRC 确认净距，支持 Ctrl+Z 撤销。";
    toast("已升级 " + fixed + " 颗免费规格过孔");
    lastPaidViaPids = [];
    el("btnFixPaidVias").disabled = true;
  });

  // BOM Cost Saver
  function normVal(v) {
    return String(v || "").trim().toUpperCase()
      .replace(/\s+/g, "")
      .replace(/OHM|Ω|ω/g, "R")
      .replace(/ΜF|UF/g, "UF")
      .replace(/NF/g, "NF")
      .replace(/PF/g, "PF");
  }

  function normPkg(fp) {
    const m = String(fp || "").toUpperCase().match(/(0402|0603|0805|1206|1210|SOD-?323|SOD-?123|SMA|SMB|SOT-?23)/);
    return m ? m[1].replace("-", "") : "";
  }

  const basicByLcsc = new Map();
  const basicByValPkg = new Map();
  (CATALOG.basicParts || []).forEach((bp) => {
    if (bp.lcsc) basicByLcsc.set(String(bp.lcsc).toUpperCase(), bp);
    const key = normVal(bp.value) + "|" + normPkg(bp.footprint);
    if (bp.value && !basicByValPkg.has(key)) basicByValPkg.set(key, bp);
  });

  let lastSavableBom = [];

  el("btnScanBom").addEventListener("click", async () => {
    if (!EDA) {
      el("bomStatus").className = "notice";
      el("bomStatus").textContent = "请在嘉立创 EDA 专业版原理图或 PCB 中打开插件后扫描。";
      return;
    }
    let comps = [];
    let domain = "pcb";
    try {
      if (EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.getAll === "function") {
        let sc = await EDA.sch_PrimitiveComponent.getAll(undefined, true).catch(() => null);
        if (!Array.isArray(sc) || !sc.length) sc = await EDA.sch_PrimitiveComponent.getAll();
        if (Array.isArray(sc) && sc.length) { comps = sc; domain = "sch"; }
      }
    } catch (_e) {}
    if (!comps.length) {
      try {
        if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
          const pc = await EDA.pcb_PrimitiveComponent.getAll();
          if (Array.isArray(pc) && pc.length) { comps = pc; domain = "pcb"; }
        }
      } catch (_e) {}
    }

    if (!comps.length) {
      el("bomStatus").className = "notice err";
      el("bomStatus").textContent = "未读取到器件，请确认当前位于原理图或 PCB 标签页。";
      return;
    }

    const savable = [];
    const uniqueExtended = new Set();
    let basicHit = 0;

    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      if (!des || /^(?:FRAME|GND|PWR|TITLE)/i.test(des)) continue;
      const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
      const val = String(safeGet(c, "getState_Name", "value", "") || safeGet(c, "getState_ManufacturerId", "name", "") || "").trim();
      const attrs = safeGet(c, "getState_OtherProperty", "otherProperty", {}) || {};
      const lcsc = String(attrs["Supplier Part"] || attrs.lcsc || safeGet(c, "getState_SupplierId", "supplierId", "") || "").trim().toUpperCase();
      const fp = String(attrs["Supplier Footprint"] || attrs.Footprint || safeGet(c, "getState_FootprintName", "footprintName", "") || "").trim();
      if (lcsc && basicByLcsc.has(lcsc)) {
        basicHit += 1;
        continue;
      }
      const rec = basicByValPkg.get(normVal(val) + "|" + normPkg(fp));
      if (rec && rec.lcsc !== lcsc) {
        uniqueExtended.add(lcsc || (normVal(val) + "|" + normPkg(fp)));
        savable.push({ des, pid, val, fp: normPkg(fp) || fp || "-", lcsc: lcsc || "(未填)", rec });
      }
    }

    lastSavableBom = savable;
    el("btnExportBomCsv").disabled = savable.length === 0;
    const estSave = uniqueExtended.size * 20;
    el("bomStatus").className = savable.length ? "notice warn" : "notice ok";
    el("bomStatus").textContent = "已扫描 " + comps.length + " 个 " + domain.toUpperCase() + " 器件：命中基础库 " + basicHit + " 颗，发现 " + savable.length + " 颗（" + uniqueExtended.size + " 种）可替换基础库省费。";

    renderKpis("bomKpis", [
      { lbl: "扫描器件总数", val: String(comps.length), sub: domain.toUpperCase() + " 当前工程" },
      { lbl: "已命中基础库", val: String(basicHit), sub: "免换料费", cls: "pass" },
      { lbl: "可替换省费种类", val: uniqueExtended.size + " 种", sub: savable.length + " 颗器件", cls: savable.length ? "warn" : "pass" },
      { lbl: "预计可省 SMT 换料费", val: "¥" + estSave, sub: "按 ¥20/种 扩展库估算", cls: estSave > 0 ? "warn" : "pass" },
    ]);

    if (!savable.length) {
      el("bomTableBody").innerHTML = '<tr><td colspan="6"><span class="sev-tag sev-pass">PASS</span> 未发现明显可替换的扩展库阻容料号。</td></tr>';
      return;
    }
    el("bomTableBody").innerHTML = savable.map((r, idx) =>
      "<tr>" +
      '<td class="mono"><strong>' + escapeHtml(r.des) + "</strong></td>" +
      '<td class="mono">' + escapeHtml(r.val) + "</td>" +
      '<td class="mono">' + escapeHtml(r.fp) + "</td>" +
      '<td class="mono">' + escapeHtml(r.lcsc) + "</td>" +
      '<td class="mono">' + escapeHtml(r.rec.lcsc + " (" + r.rec.mpn + ")") + "</td>" +
      '<td><button class="btn btn-sm bom-loc-btn" data-idx="' + idx + '" type="button">画布定位</button></td>' +
      "</tr>"
    ).join("");
    document.querySelectorAll(".bom-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = savable[Number(btn.dataset.idx)];
        locatePrimitiveById(item.pid, domain);
      });
    });
  });

  el("btnExportBomCsv").addEventListener("click", async () => {
    if (!lastSavableBom.length) return;
    const rows = [["Designator", "Value", "Footprint", "Current_LCSC", "Recommended_Basic_LCSC", "Recommended_MPN"]];
    for (const r of lastSavableBom) {
      rows.push([r.des, r.val, r.fp, r.lcsc, r.rec.lcsc, r.rec.mpn]);
    }
    const csv = "\uFEFF" + rows.map((r) => r.map((v) => '"' + String(v || "").replace(/"/g, '""') + '"').join(",")).join("\r\n");
    await saveTextFile(csv, "jlcpcb_basic_bom_savings.csv", "text/csv;charset=utf-8");
  });

  // =========================================================================
  // TAB 3: PCB Craft Toolkit (GND Stitching + L1 Keepout + Silkscreen Doctor)
  // =========================================================================
  let plannedStitchVias = [];

  el("btnPreviewStitch").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveVia) {
      el("stitchStatus").className = "notice";
      el("stitchStatus").textContent = "请在 PCB 页面使用缝合地孔工具。";
      return;
    }
    const { bbox } = await readPcbOutlineAndComps();
    if (!bbox) {
      el("stitchStatus").className = "notice err";
      el("stitchStatus").textContent = "未读取到 PCB 板框或器件范围，无法规划缝合地孔。";
      return;
    }

    const obstacles = { pads: [], vias: [], lines: [], keepouts: [], innerPowerZones: [], hvPads: [] };
    const HV_NET_HINT = /(?:220V|AC_[LNAB]|VAC|MAINS|HV_|RLY\d*_AC|AC_COM|AC_NO)/i;
    try {
      const allPads = await collectAllBoardPads();
      for (const p of allPads) {
        obstacles.pads.push({ x: p.x, y: p.y, hw: p.hw, hh: p.hh });
        if (HV_NET_HINT.test(p.net)) obstacles.hvPads.push({ x: p.x, y: p.y, hw: p.hw, hh: p.hh });
      }
    } catch (_e) {}
    // v3.9: Read real keepout regions (220V HV / RJ45 / crystal / no-via zones)
    try {
      if (EDA.pcb_PrimitiveRegion && typeof EDA.pcb_PrimitiveRegion.getAll === "function") {
        const regs = (await EDA.pcb_PrimitiveRegion.getAll()) || [];
        for (const r of regs) {
          const poly = safeGet(r, "getState_ComplexPolygon", "polygon", null) || safeGet(r, "getState_Polygon", "polygon", null);
          const pts = Core.extractPointsFromPolygonSource(poly);
          if (pts.length >= 2) {
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            for (const [px, py] of pts) {
              if (px < minX) minX = px;
              if (px > maxX) maxX = px;
              if (py < minY) minY = py;
              if (py > maxY) maxY = py;
            }
            if (Number.isFinite(minX)) obstacles.keepouts.push({ minX, minY, maxX, maxY });
          }
        }
      }
    } catch (_e) {}
    // v3.9: Read milled slots (Layer 12 fills) as keepout obstacles
    try {
      if (EDA.pcb_PrimitiveFill && typeof EDA.pcb_PrimitiveFill.getAll === "function") {
        const fills = (await EDA.pcb_PrimitiveFill.getAll()) || [];
        for (const fl of fills) {
          const lay = Number(safeGet(fl, "getState_Layer", "layer", 0));
          if (lay !== 12) continue;
          const poly = safeGet(fl, "getState_Polygon", "polygon", null);
          const pts = Core.extractPointsFromPolygonSource(poly);
          if (pts.length >= 2) {
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            for (const [px, py] of pts) {
              if (px < minX) minX = px;
              if (px > maxX) maxX = px;
              if (py < minY) minY = py;
              if (py > maxY) maxY = py;
            }
            if (Number.isFinite(minX)) obstacles.keepouts.push({ minX, minY, maxX, maxY });
          }
        }
      }
    } catch (_e) {}
    // v3.9: Read non-GND inner power pours (Layer 15/16) to guard narrow power necks from being pinched into islands
    try {
      if (EDA.pcb_PrimitivePour && typeof EDA.pcb_PrimitivePour.getAll === "function") {
        const pours = (await EDA.pcb_PrimitivePour.getAll()) || [];
        for (const pr of pours) {
          const lay = Number(safeGet(pr, "getState_Layer", "layer", 0));
          const pnet = String(safeGet(pr, "getState_Net", "net", "") || "").trim();
          if ((lay !== 15 && lay !== 16) || Core.isGndNet(pnet)) continue;
          const poly = safeGet(pr, "getState_Polygon", "polygon", null);
          const pts = Core.extractPointsFromPolygonSource(poly);
          if (pts.length >= 2) {
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            for (const [px, py] of pts) {
              if (px < minX) minX = px;
              if (px > maxX) maxX = px;
              if (py < minY) minY = py;
              if (py > maxY) maxY = py;
            }
            if (Number.isFinite(minX)) obstacles.innerPowerZones.push({ minX, minY, maxX, maxY, net: pnet });
          }
        }
      }
    } catch (_e) {}
    try {
      const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
      for (const v of vias) {
        const x = Number(safeGet(v, "getState_X", "x", NaN));
        const y = Number(safeGet(v, "getState_Y", "y", NaN));
        const d = Number(safeGet(v, "getState_Diameter", "diameter", 24));
        if (Number.isFinite(x) && Number.isFinite(y)) obstacles.vias.push({ x, y, r: d * 0.5 });
      }
    } catch (_e) {}
    try {
      const lines = (await EDA.pcb_PrimitiveLine.getAll()) || [];
      for (const ln of lines) {
        const x1 = Number(safeGet(ln, "getState_StartX", "startX", NaN));
        const y1 = Number(safeGet(ln, "getState_StartY", "startY", NaN));
        const x2 = Number(safeGet(ln, "getState_EndX", "endX", NaN));
        const y2 = Number(safeGet(ln, "getState_EndY", "endY", NaN));
        const w = Number(safeGet(ln, "getState_LineWidth", "lineWidth", 10));
        if ([x1, y1, x2, y2].every(Number.isFinite)) obstacles.lines.push({ x1, y1, x2, y2, hw: w * 0.5 });
      }
    } catch (_e) {}

    const gridStyle = (el("stGridStyle") && el("stGridStyle").value) || "ortho";
    const plan = Core.planGndStitchVias(bbox, obstacles, {
      pitchMil: Number(el("stPitch").value) || 160,
      edgeInsetMil: Number(el("stInset").value) || 60,
      clearanceMil: Number(el("stClear").value) || 16,
      includeInterior: el("stIncludeInterior").checked,
      interiorPitchMil: Number(el("stIntPitch").value) || 180,
      gridStyle,
      viaDiamMil: 24.2,
      viaHoleMil: 12.1,
    });
    plannedStitchVias = plan.vias;
    el("btnApplyStitch").disabled = plannedStitchVias.length === 0;
    el("stitchStatus").className = plannedStitchVias.length ? "notice ok" : "notice warn";
    el("stitchStatus").textContent = "预览完成（板框 " + bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + "mm，" +
      (gridStyle === "ortho" ? "尺规正交矩阵" : "交错点阵") + "，避开 " + obstacles.keepouts.length + " 处禁布区/铣槽与 " +
      obstacles.innerPowerZones.length + " 块内层电源铜）：计划生成 " + plannedStitchVias.length +
      " 颗免费 24.2/12.1 mil 地孔（板边围栏 " + plan.perimeterCount + " + 内区矩阵 " + plan.interiorCount +
      (plan.skippedInnerPowerNeck ? "，已护航跳过 " + plan.skippedInnerPowerNeck + " 处电源窄颈" : "") + "）。";

    if (plannedStitchVias.length && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.generateIndicatorMarkers === "function") {
      const markers = plannedStitchVias.slice(0, 120).map((v) => ({ type: "circle", x: v.x, y: v.y, radius: 18 }));
      await Promise.resolve(EDA.dmt_EditorControl.generateIndicatorMarkers(markers, { r: 14, g: 107, b: 71, alpha: 0.9 })).catch(() => undefined);
    }
  });

  el("btnApplyStitch").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveVia || !plannedStitchVias.length) return;
    const gndNet = String(el("stNet").value || "GND").trim() || "GND";
    let placed = 0;
    for (let i = 0; i < plannedStitchVias.length; i += 1) {
      const v = plannedStitchVias[i];
      try {
        const res = await EDA.pcb_PrimitiveVia.create(gndNet, v.x, v.y, v.holeDiameter, v.diameter);
        if (res) placed += 1;
      } catch (_e) {}
    }
    if (EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
      await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers()).catch(() => undefined);
    }
    el("stitchStatus").className = "notice ok";
    el("stitchStatus").textContent = "已写入 " + placed + " 颗免费规格 (" + gndNet + " 24.2/12.1 mil) 缝合地孔！请重铺铜并运行 DRC，支持 Ctrl+Z 撤销。";
    toast("已写入 " + placed + " 颗缝合地孔");
    plannedStitchVias = [];
    el("btnApplyStitch").disabled = true;
  });

  // Crystal / Power Inductor L1 No-Pour Keepout Generator
  let keepoutTargets = [];

  async function createL1NoPourRegion(target, marginMil) {
    if (!EDA || !EDA.pcb_PrimitiveRegion || !EDA.pcb_MathPolygon) return false;
    const minX = Math.round((target.minX - marginMil) * 10) / 10;
    const minY = Math.round((target.minY - marginMil) * 10) / 10;
    const maxX = Math.round((target.maxX + marginMil) * 10) / 10;
    const maxY = Math.round((target.maxY + marginMil) * 10) / 10;
    // Verified on live EasyEDA Pro V4.1.128: ['R', left, top, width, height, 0, 0] + ruleType [7] (NO_POURS)
    const poly = EDA.pcb_MathPolygon.createPolygon(["R", minX, maxY, Math.max(10, maxX - minX), Math.max(10, maxY - minY), 0, 0]);
    if (!poly) return false;
    // Layer 1 (TopLayer), ruleType [7] = NO_POURS; NEVER touch L2_GND (layer 15)!
    const reg = await EDA.pcb_PrimitiveRegion.create(1, poly, [7], "AEF_L1_NOPOUR_" + target.des, 8, true);
    return Boolean(reg);
  }

  el("btnScanKeepout").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveComponent) {
      el("keepoutStatus").className = "notice";
      el("keepoutStatus").textContent = "请在 PCB 页面使用晶振/电感禁布区工具。";
      return;
    }
    const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
    keepoutTargets = [];
    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      const name = String(safeGet(c, "getState_Name", "name", "") || "").trim();
      const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
      const isXtal = /^(?:X|Y)\d+$/i.test(des) || /XTAL|CRYSTAL|MHZ|KHZ/i.test(name);
      const isInd = /^L\d+$/i.test(des) && !/LED/i.test(des);
      if (!isXtal && !isInd) continue;

      const cx = Number(safeGet(c, "getState_X", "x", 0));
      const cy = Number(safeGet(c, "getState_Y", "y", 0));
      let minX = cx - 70;
      let minY = cy - 70;
      let maxX = cx + 70;
      let maxY = cy + 70;
      try {
        if (typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId === "function") {
          const pads = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
          if (pads.length >= 2) {
            minX = Infinity; minY = Infinity; maxX = -Infinity; maxY = -Infinity;
            for (const p of pads) {
              const px = Number(safeGet(p, "getState_X", "x", NaN));
              const py = Number(safeGet(p, "getState_Y", "y", NaN));
              if (Number.isFinite(px) && Number.isFinite(py)) {
                minX = Math.min(minX, px - 25);
                maxX = Math.max(maxX, px + 25);
                minY = Math.min(minY, py - 25);
                maxY = Math.max(maxY, py + 25);
              }
            }
          }
        }
      } catch (_e) {}

      keepoutTargets.push({
        des,
        pid,
        kind: isXtal ? "晶振 (ST AN2867)" : "功率电感 (TI SLVA477)",
        name: name || des,
        minX, minY, maxX, maxY,
      });
    }

    el("btnApplyAllKeepout").disabled = keepoutTargets.length === 0;
    if (!keepoutTargets.length) {
      el("keepoutStatus").className = "notice";
      el("keepoutStatus").textContent = "未在当前 PCB 识别到 X*/Y* 晶振或 L* 功率电感。";
      el("keepoutTableBody").innerHTML = '<tr><td colspan="5" class="caption">无匹配目标。</td></tr>';
      return;
    }
    el("keepoutStatus").className = "notice ok";
    el("keepoutStatus").textContent = "已识别 " + keepoutTargets.length + " 颗晶振/功率电感，支持单颗或批量生成 TopLayer (1) 锁定 no-pours 框（严格保留 L2_GND 实心）。";
    el("keepoutTableBody").innerHTML = keepoutTargets.map((t, idx) =>
      "<tr>" +
      '<td class="mono"><strong>' + escapeHtml(t.des) + "</strong></td>" +
      "<td>" + escapeHtml(t.kind + " · " + t.name) + "</td>" +
      '<td class="mono">' + (t.maxX - t.minX).toFixed(0) + "×" + (t.maxY - t.minY).toFixed(0) + " mil</td>" +
      '<td class="mono">L1 no-pours (保 L2_GND)</td>' +
      '<td><button class="btn btn-sm ko-one-btn" data-idx="' + idx + '" type="button">生成禁铺铜框</button></td>' +
      "</tr>"
    ).join("");
    document.querySelectorAll(".ko-one-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const t = keepoutTargets[Number(btn.dataset.idx)];
        const margin = Math.max(4, Number(el("koMargin").value) || 14);
        const ok = await createL1NoPourRegion(t, margin);
        toast(ok ? ("已为 " + t.des + " 生成 L1 禁铺铜框") : ("生成失败: " + t.des));
      });
    });
  });

  el("btnApplyAllKeepout").addEventListener("click", async () => {
    if (!keepoutTargets.length) return;
    const margin = Math.max(4, Number(el("koMargin").value) || 14);
    let okCnt = 0;
    for (const t of keepoutTargets) {
      try {
        if (await createL1NoPourRegion(t, margin)) okCnt += 1;
      } catch (_e) {}
    }
    el("keepoutStatus").className = "notice ok";
    el("keepoutStatus").textContent = "已批量生成 " + okCnt + "/" + keepoutTargets.length + " 处 TopLayer (1) 锁定 no-pours 禁铺铜框（L2_GND 保持完整实心）。";
    toast("已批量生成 " + okCnt + " 处 L1 禁铺铜框");
  });

  // Silkscreen Doctor
  let lastSilkIssues = [];

  el("btnScanSilk").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveString) {
      el("silkStatus").className = "notice";
      el("silkStatus").textContent = "请在 PCB 页面使用丝印医生工具。";
      return;
    }
    const items = [];
    try {
      const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
      for (const s of strs) {
        const layer = Number(safeGet(s, "getState_Layer", "layer", 0));
        if (layer !== 3 && layer !== 4) continue;
        items.push({
          source: "string",
          layer,
          pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
          text: String(safeGet(s, "getState_Text", "text", "") || ""),
          x: Number(safeGet(s, "getState_X", "x", NaN)),
          y: Number(safeGet(s, "getState_Y", "y", NaN)),
          mirror: Boolean(safeGet(s, "getState_Mirror", "mirror", false)),
          rotation: Number(safeGet(s, "getState_Rotation", "rotation", 0)),
          fontSize: Number(safeGet(s, "getState_FontSize", "fontSize", 0)),
          lineWidth: Number(safeGet(s, "getState_LineWidth", "lineWidth", 0)),
        });
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_PrimitiveAttribute && typeof EDA.pcb_PrimitiveAttribute.getAll === "function") {
        const attrs = (await EDA.pcb_PrimitiveAttribute.getAll()) || [];
        for (const a of attrs) {
          const layer = Number(safeGet(a, "getState_Layer", "layer", 0));
          if (layer !== 3 && layer !== 4) continue;
          // Verified on live EasyEDA Pro V4.1.128: getState_ValueVisible() controls visibility
          const visible = safeGet(a, "getState_ValueVisible", "valueVisible", false);
          if (visible !== true) continue;
          items.push({
            source: "attr",
            layer,
            pid: safeGet(a, "getState_PrimitiveId", "primitiveId", ""),
            text: String(safeGet(a, "getState_Value", "value", "") || safeGet(a, "getState_Key", "key", "") || ""),
            x: Number(safeGet(a, "getState_X", "x", NaN)),
            y: Number(safeGet(a, "getState_Y", "y", NaN)),
            mirror: Boolean(safeGet(a, "getState_Mirror", "mirror", false)),
            rotation: Number(safeGet(a, "getState_Rotation", "rotation", 0)),
            fontSize: Number(safeGet(a, "getState_FontSize", "fontSize", 0)),
            lineWidth: Number(safeGet(a, "getState_LineWidth", "lineWidth", 0)),
          });
        }
      }
    } catch (_e) {}

    const minFont = Number(el("silkMinFont").value) || 22;
    const minStroke = Number(el("silkMinStroke").value) || 3.8;
    const issues = Core.auditSilkscreenItems(items, { minFontMil: minFont, minStrokeMil: minStroke });
    lastSilkIssues = issues;

    const fixable = issues.filter((i) => i.kind === "UPSIDE_DOWN" || i.kind === "BOT_WRONG_MIRROR");
    const upsideDown = issues.filter((i) => i.kind === "UPSIDE_DOWN");
    const badMirror = issues.filter((i) => i.kind === "BOT_WRONG_MIRROR");
    el("btnFixSilk").disabled = fixable.length === 0;
    el("silkStatus").className = issues.length ? "notice warn" : "notice ok";
    el("silkStatus").textContent = "已扫描 " + items.length + " 条顶/底层丝印：发现 " + upsideDown.length +
      " 处倒置、" + badMirror.length + " 处 L4 错误镜像、" + (issues.length - fixable.length) + " 处字高/线宽偏小。";

    if (!issues.length) {
      el("silkTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 未发现倒置或过小丝印。</td></tr>';
      return;
    }
    el("silkTableBody").innerHTML = issues.slice(0, 120).map((it, idx) =>
      "<tr>" +
      '<td><span class="sev-tag sev-warn">' + escapeHtml(it.kind) + "</span></td>" +
      '<td class="mono"><strong>' + escapeHtml(it.text) + "</strong></td>" +
      '<td class="mono">' + it.rotation.toFixed(0) + "° / " + it.fontSize.toFixed(1) + " / " + it.lineWidth.toFixed(1) + "</td>" +
      "<td>" + escapeHtml(it.msg) + "</td>" +
      '<td><button class="btn btn-sm silk-loc-btn" data-idx="' + idx + '" type="button">定位</button></td>' +
      "</tr>"
    ).join("");
    document.querySelectorAll(".silk-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = issues[Number(btn.dataset.idx)];
        locatePrimitiveById(item.pid, "pcb");
      });
    });
  });

  el("btnFixSilk").addEventListener("click", async () => {
    if (!EDA || !lastSilkIssues.length) return;
    // Merge patches by pid so an item with both UPSIDE_DOWN + BOT_WRONG_MIRROR is updated once cleanly
    const patchByPid = new Map();
    for (const it of lastSilkIssues) {
      if (it.kind !== "UPSIDE_DOWN" && it.kind !== "BOT_WRONG_MIRROR") continue;
      const prev = patchByPid.get(it.pid) || { source: it.source, patch: {} };
      Object.assign(prev.patch, it.fixPatch || { rotation: it.suggestedRot });
      patchByPid.set(it.pid, prev);
    }
    let fixed = 0;
    for (const [pid, rec] of patchByPid.entries()) {
      try {
        if (rec.source === "attr" && EDA.pcb_PrimitiveAttribute && typeof EDA.pcb_PrimitiveAttribute.modify === "function") {
          const ok = await EDA.pcb_PrimitiveAttribute.modify(pid, rec.patch);
          if (ok !== false) fixed += 1;
        } else if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.modify === "function") {
          const ok = await EDA.pcb_PrimitiveString.modify(pid, rec.patch);
          if (ok !== false) fixed += 1;
        }
      } catch (_e) {}
    }
    el("silkStatus").className = "notice ok";
    el("silkStatus").textContent = "已完成 " + fixed + "/" + patchByPid.size + " 条丝印修复（含 180°->0° 锚点防压盘补偿与 L4 镜像统一，支持 Ctrl+Z 撤销）。";
    toast("已修复 " + fixed + " 条丝印");
  });

  // v3.9: Dual-Side Terminal Silkscreen Enlarger & Pin-Center Aligner
  let plannedTermSilkUpdates = [];

  el("btnScanTermSilk").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveComponent || !EDA.pcb_PrimitiveString) {
      el("termSilkStatus").className = "notice";
      el("termSilkStatus").textContent = "请在 PCB 页面使用端子丝印放大对中工具。";
      return;
    }
    const comps = (await EDA.pcb_PrimitiveComponent.getAll()) || [];
    const terminals = [];
    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      if (!/^(?:CN|J|TB|P|H|CON)\d+/i.test(des)) continue;
      const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
      if (!pid || typeof EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId !== "function") continue;
      try {
        const pads = (await EDA.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
        if (pads.length < 2) continue;
        const pins = pads.map((p) => ({
          number: String(safeGet(p, "getState_PadNumber", "padNumber", "") || ""),
          x: Number(safeGet(p, "getState_X", "x", NaN)),
          y: Number(safeGet(p, "getState_Y", "y", NaN)),
        })).filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
        if (pins.length < 2) continue;
        const xs = pins.map((p) => p.x);
        const ys = pins.map((p) => p.y);
        terminals.push({
          designator: des,
          pins,
          bbox: { minX: Math.min(...xs) - 90, maxX: Math.max(...xs) + 90, minY: Math.min(...ys) - 90, maxY: Math.max(...ys) + 90 },
        });
      } catch (_e) {}
    }

    const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
    const freeStrings = [];
    for (const s of strs) {
      const layer = Number(safeGet(s, "getState_Layer", "layer", 0));
      if (layer !== 3 && layer !== 4) continue;
      const txt = String(safeGet(s, "getState_Text", "text", "") || "").trim();
      if (!txt) continue;
      const x = Number(safeGet(s, "getState_X", "x", NaN));
      const y = Number(safeGet(s, "getState_Y", "y", NaN));
      const fs = Number(safeGet(s, "getState_FontSize", "fontSize", 30));
      const mir = Boolean(safeGet(s, "getState_Mirror", "mirror", false));
      const estW = Core.estimateSilkWidthMil(txt, fs);
      // Approximate visual center from EasyEDA Pro V4 anchor semantics
      const cx = (layer === 4 && !mir) ? (x - estW * 0.5) : (x + estW * 0.5);
      const cy = y - fs * 0.5;
      freeStrings.push({
        pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
        layer, text: txt, x, y, cx, cy, fontSize: fs, mirror: mir,
      });
    }

    const plan = Core.planTerminalSilkAlignment(terminals, freeStrings, {
      targetFontMil: Number(el("termSilkFont").value) || 46,
      targetStrokeMil: Number(el("termSilkStroke").value) || 7.5,
      courtyardMarginMil: Number(el("termSilkGap").value) || 18,
    });
    plannedTermSilkUpdates = plan.updates;
    el("btnApplyTermSilk").disabled = plannedTermSilkUpdates.length === 0;
    el("termSilkStatus").className = plannedTermSilkUpdates.length ? "notice warn" : "notice ok";
    el("termSilkStatus").textContent = "已扫描 " + terminals.length + " 个多脚端子与 " + freeStrings.length +
      " 条顶/底层自由丝印：发现 " + plannedTermSilkUpdates.length + " 处可放大对中/修镜像的端子标识。";

    if (!plannedTermSilkUpdates.length) {
      el("termSilkTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 现有端子丝印已满足对中与目标字号要求。</td></tr>';
      return;
    }
    el("termSilkTableBody").innerHTML = plannedTermSilkUpdates.slice(0, 120).map((u, idx) =>
      "<tr>" +
      '<td class="mono"><strong>' + escapeHtml(u.terminal + "." + (u.pinNumber || "?")) + "</strong></td>" +
      '<td class="mono">' + (u.layer === 3 ? "Top L3" : "Bot L4") + "</td>" +
      '<td class="mono"><strong>' + escapeHtml(u.text) + "</strong></td>" +
      '<td class="mono">漂移 ' + u.driftMil.toFixed(1) + " mil · 字高 " + u.oldFont.toFixed(0) + " → " + u.newFont.toFixed(0) + " mil</td>" +
      '<td><button class="btn btn-sm ts-loc-btn" data-idx="' + idx + '" type="button">定位</button></td>' +
      "</tr>"
    ).join("");
    document.querySelectorAll(".ts-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const u = plannedTermSilkUpdates[Number(btn.dataset.idx)];
        locatePrimitiveById(u.pid, "pcb");
      });
    });
  });

  el("btnApplyTermSilk").addEventListener("click", async () => {
    if (!EDA || !EDA.pcb_PrimitiveString || !plannedTermSilkUpdates.length) return;
    let okCnt = 0;
    for (const u of plannedTermSilkUpdates) {
      try {
        const ok = await EDA.pcb_PrimitiveString.modify(u.pid, u.patch);
        if (ok !== false) okCnt += 1;
      } catch (_e) {}
    }
    el("termSilkStatus").className = "notice ok";
    el("termSilkStatus").textContent = "已完成 " + okCnt + "/" + plannedTermSilkUpdates.length + " 处端子丝印放大对中与共线对齐（支持 Ctrl+Z 撤销）。";
    toast("已放大对中 " + okCnt + " 处端子丝印");
    plannedTermSilkUpdates = [];
    el("btnApplyTermSilk").disabled = true;
  });

  // =========================================================================
  // TAB 3D: Semantic Header / Connector Pin Silkscreen Auto-Labeler (v4.0)
  // =========================================================================
  let plannedPinSilkLabels = [];

  if (el("btnScanPinSilk")) {
    el("btnScanPinSilk").addEventListener("click", async () => {
      if (!EDA) {
        el("pinSilkStatus").className = "notice";
        el("pinSilkStatus").textContent = "请在嘉立创 EDA 专业版 PCB 编辑页打开此插件后点击「扫描排针引脚网名」。";
        return;
      }
      const { comps } = await readPcbOutlineAndComps();
      let allPads = [];
      let allStrings = [];
      try {
        if (EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
          allPads = (await EDA.pcb_PrimitivePad.getAll()) || [];
        }
      } catch (_e) {}
      try {
        if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function") {
          allStrings = (await EDA.pcb_PrimitiveString.getAll()) || [];
        }
      } catch (_e) {}

      // Group pads by component primitiveId / designator heuristic
      const headerRe = /^(?:J|P|CN|H|JP|TB)\d+$/i;
      const padsByComp = new Map();
      for (const p of allPads) {
        const cid = String(safeGet(p, "getState_ComponentPrimitiveId", "componentPrimitiveId", "") || safeGet(p, "getState_ParentPrimitiveId", "parentPrimitiveId", "") || "");
        if (!cid) continue;
        if (!padsByComp.has(cid)) padsByComp.set(cid, []);
        padsByComp.get(cid).push({
          number: String(safeGet(p, "getState_PadNumber", "padNumber", "") || ""),
          net: String(safeGet(p, "getState_Net", "net", "") || ""),
          x: Number(safeGet(p, "getState_X", "x", NaN)),
          y: Number(safeGet(p, "getState_Y", "y", NaN)),
        });
      }

      const headers = [];
      for (const c of comps) {
        const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
        if (!headerRe.test(des)) continue;
        const pid = String(safeGet(c, "getState_PrimitiveId", "primitiveId", "") || "");
        const pins = padsByComp.get(pid) || [];
        if (pins.length >= 2) {
          headers.push({ designator: des, pid, pins });
        }
      }

      const existingStrings = [];
      for (const s of allStrings) {
        const layer = Number(safeGet(s, "getState_Layer", "layer", 0));
        if (layer !== 3 && layer !== 4) continue;
        const txt = String(safeGet(s, "getState_Text", "text", "") || "").trim();
        if (!txt) continue;
        const x = Number(safeGet(s, "getState_X", "x", NaN));
        const y = Number(safeGet(s, "getState_Y", "y", NaN));
        const fs = Number(safeGet(s, "getState_FontSize", "fontSize", 30));
        if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
        existingStrings.push({ layer, text: txt, x, y, cx: x, cy: y - fs * 0.5 });
      }

      const plan = Core.planHeaderPinSemanticSilk(headers, existingStrings, {
        fontSizeMil: Number(el("pinSilkFont").value) || 32,
        lineWidthMil: Number(el("pinSilkStroke").value) || 5.2,
        offsetMil: Number(el("pinSilkOffset").value) || 52,
        layer: 3,
      });
      plannedPinSilkLabels = plan.labels;
      el("btnApplyPinSilk").disabled = plannedPinSilkLabels.length === 0;
      el("pinSilkStatus").className = plannedPinSilkLabels.length ? "notice warn" : "notice ok";
      el("pinSilkStatus").textContent = "已扫描 " + plan.headersScanned + " 个排针/接插件：可自动新增 " + plannedPinSilkLabels.length + " 处语义引脚丝印（已跳过 NC/匿名网及已有同名标注）。";

      if (!plannedPinSilkLabels.length) {
        el("pinSilkTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 当前排针均已具备丝印或无可标注命名网络。</td></tr>';
        return;
      }
      el("pinSilkTableBody").innerHTML = plannedPinSilkLabels.slice(0, 120).map((lb, idx) =>
        "<tr>" +
        '<td class="mono"><strong>' + escapeHtml(lb.header + "." + lb.pinNumber) + "</strong></td>" +
        '<td class="mono">' + escapeHtml(lb.net) + "</td>" +
        '<td class="mono"><strong>' + escapeHtml(lb.text) + "</strong></td>" +
        '<td class="mono">(' + lb.x + ", " + lb.y + ") · " + lb.rotation + "°</td>" +
        '<td><button class="btn btn-sm ps-loc-btn" data-idx="' + idx + '" type="button">定位</button></td>' +
        "</tr>"
      ).join("");
      document.querySelectorAll(".ps-loc-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const lb = plannedPinSilkLabels[Number(btn.dataset.idx)];
          locateDesignatorsOnCanvas([lb.header]);
        });
      });
    });
  }

  if (el("btnApplyPinSilk")) {
    el("btnApplyPinSilk").addEventListener("click", async () => {
      if (!EDA || !EDA.pcb_PrimitiveString || typeof EDA.pcb_PrimitiveString.create !== "function" || !plannedPinSilkLabels.length) {
        el("pinSilkStatus").className = "notice warn";
        el("pinSilkStatus").textContent = "当前 EasyEDA API 不支持创建自由丝印或待写入列表为空。";
        return;
      }
      let okCnt = 0;
      for (const lb of plannedPinSilkLabels) {
        try {
          const res = await EDA.pcb_PrimitiveString.create(
            lb.layer, lb.x, lb.y, lb.text, "default", lb.fontSize, lb.lineWidth, 0, 0, false, lb.rotation, false
          );
          if (res !== false && res !== null && res !== undefined) okCnt += 1;
        } catch (_e) {}
      }
      el("pinSilkStatus").className = "notice ok";
      el("pinSilkStatus").textContent = "已生成 " + okCnt + "/" + plannedPinSilkLabels.length + " 处排针语义引脚丝印（支持 Ctrl+Z 撤销）。";
      toast("已自动标注 " + okCnt + " 个排针脚位丝印");
      plannedPinSilkLabels = [];
      el("btnApplyPinSilk").disabled = true;
    });
  }

  // =========================================================================
  // TAB 4: Schematic Typo Auditor & C11 board_pins.h Exporter
  // =========================================================================
  let scannedMcus = [];
  let currentHeaderCode = "";
  let currentPinMd = "";

  function renderSelectedMcu() {
    const idx = Number(el("mcuSelect").value);
    const mcu = scannedMcus[idx];
    if (!mcu) {
      el("pinHeaderPreview").textContent = "/* 未找到 >= 16 脚芯片 */";
      el("btnCopyHeader").disabled = true;
      el("btnSaveHeader").disabled = true;
      el("btnCopyPinMd").disabled = true;
      return;
    }
    const art = Core.generateBoardPinsArtifacts(mcu.designator, mcu.name || mcu.value, mcu.pins);
    currentHeaderCode = art.headerCode;
    currentPinMd = art.markdownTable;
    el("pinHeaderPreview").textContent = art.headerCode;
    el("btnCopyHeader").disabled = false;
    el("btnSaveHeader").disabled = false;
    el("btnCopyPinMd").disabled = false;
  }

  el("mcuSelect").addEventListener("change", renderSelectedMcu);
  el("btnCopyHeader").addEventListener("click", () => copyText(currentHeaderCode, "已复制 C11 board_pins.h"));
  el("btnSaveHeader").addEventListener("click", () => saveTextFile(currentHeaderCode, "board_pins.h", "text/plain;charset=utf-8"));
  el("btnCopyPinMd").addEventListener("click", () => copyText(currentPinMd, "已复制 Markdown 引脚表"));

  el("btnScanSch").addEventListener("click", async () => {
    if (!EDA) {
      el("schStatus").className = "notice";
      el("schStatus").textContent = "请在嘉立创 EDA 专业版原理图或 PCB 编辑页打开此插件后点击「全页扫描原理图」。";
      return;
    }
    el("schStatus").className = "notice";
    el("schStatus").textContent = "正在读取全工程跨页网表与器件映射...";

    // Build Designator -> primitiveId map from currently open SCH or PCB for Click-to-Locate
    const desToPid = new Map();
    let locateDomain = "sch";
    try {
      if (EDA.sch_PrimitiveComponent && typeof EDA.sch_PrimitiveComponent.getAll === "function") {
        const sc = (await EDA.sch_PrimitiveComponent.getAll().catch(() => null)) || [];
        for (const c of sc) {
          const d = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
          const p = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
          if (d && p) desToPid.set(d.replace(/\.\d+$/, ""), p);
        }
      }
    } catch (_e) {}
    if (!desToPid.size) {
      try {
        if (EDA.pcb_PrimitiveComponent && typeof EDA.pcb_PrimitiveComponent.getAll === "function") {
          const pc = (await EDA.pcb_PrimitiveComponent.getAll().catch(() => null)) || [];
          for (const c of pc) {
            const d = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
            const p = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
            if (d && p) desToPid.set(d, p);
          }
          if (desToPid.size) locateDomain = "pcb";
        }
      } catch (_e) {}
    }

    // Verified on live EasyEDA Pro V4.1.128: sch_Netlist.getNetlist() / pcb_Net.getNetlist() returns full structured JSON with pinInfoMap
    let rawNetlist = null;
    try {
      if (EDA.sch_Netlist && typeof EDA.sch_Netlist.getNetlist === "function") {
        rawNetlist = await EDA.sch_Netlist.getNetlist().catch(() => null);
      }
    } catch (_e) {}
    if (!rawNetlist) {
      try {
        if (EDA.pcb_Net && typeof EDA.pcb_Net.getNetlist === "function") {
          rawNetlist = await EDA.pcb_Net.getNetlist().catch(() => null);
        }
      } catch (_e) {}
    }

    const richComps = Core.parseEasyEdaNetlistJson(rawNetlist, desToPid);
    if (!richComps.length) {
      el("schStatus").className = "notice err";
      el("schStatus").textContent = "未读取到工程网表，请确认已打开包含器件的原理图或 PCB 标签页。";
      return;
    }

    // Group multi-unit chips (e.g. U1.1 + U1.2 + U1.3) for board_pins.h export
    const mergedByDes = new Map();
    for (const c of richComps) {
      const baseDes = c.designator.replace(/\.\d+$/, "");
      if (!mergedByDes.has(baseDes)) {
        mergedByDes.set(baseDes, { designator: baseDes, pid: c.pid, name: c.name, value: c.value, pins: [] });
      }
      const m = mergedByDes.get(baseDes);
      for (const p of c.pins) m.pins.push(p);
    }
    scannedMcus = Array.from(mergedByDes.values())
      .filter((m) => m.pins.length >= 16)
      .sort((a, b) => b.pins.length - a.pins.length);
    if (!scannedMcus.length) {
      // Fallback for small demo boards: show largest IC >= 6 pins
      scannedMcus = Array.from(mergedByDes.values())
        .filter((m) => m.pins.length >= 6 && /^U\d+/i.test(m.designator))
        .sort((a, b) => b.pins.length - a.pins.length);
    }

    el("mcuSelect").innerHTML = "";
    scannedMcus.forEach((m, i) => {
      const opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = m.designator + " (" + (m.name || m.value || "IC") + " · " + m.pins.length + " 脚)";
      el("mcuSelect").appendChild(opt);
    });
    renderSelectedMcu();

    const report = Core.analyzeSchematicData(richComps);
    const rows = [];
    for (const tp of report.suspectedTypos) {
      rows.push({
        sev: "ERROR",
        rule: "SUSPECTED_NET_TYPO",
        ref: tp.hangingRef,
        pid: tp.hangingPid,
        msg: "单端悬空网「" + tp.hangingNet + "」与「" + tp.candidateNet + "」(" + tp.candidateRef + ") 仅相差 " + tp.distance + " 个字符，高度疑似网名拼错！",
      });
    }
    for (const hw of report.hardwareWarnings) {
      rows.push({ sev: hw.sev, rule: hw.rule, ref: hw.ref, pid: hw.pid, msg: hw.msg });
    }
    for (const sp of report.singlePinNets.slice(0, 40)) {
      rows.push({
        sev: "WARN",
        rule: "SINGLE_PIN_NET",
        ref: sp.endpoints[0].designator + "." + sp.endpoints[0].pinNum,
        pid: sp.endpoints[0].pid,
        msg: "网络「" + sp.net + "」仅连接 1 个引脚，若为故意留空请放置 NC 叉号或检查跨页连接符。",
      });
    }

    const errCnt = rows.filter((r) => r.sev === "ERROR").length;
    el("schStatus").className = errCnt ? "notice err" : (rows.length ? "notice warn" : "notice ok");
    el("schStatus").textContent = "跨页网表扫描完成：" + report.totalComponents + " 器件 / " + report.totalNets + " 命名网络 · 疑似拼错 " +
      report.suspectedTypos.length + " 对、硬件防呆 " + report.hardwareWarnings.length + " 项、单端悬空 " + report.singlePinNets.length +
      " 网、缺 LCSC 料号 " + report.missingLcsc.length + " 颗；已识别 " + scannedMcus.length + " 颗可导出引脚芯片。";

    renderKpis("schKpis", [
      { lbl: "疑似网名拼错", val: String(report.suspectedTypos.length), sub: "Levenshtein <= 2", cls: report.suspectedTypos.length ? "err" : "pass" },
      { lbl: "单端悬空网络", val: String(report.singlePinNets.length), sub: "仅 1 个有效端点", cls: report.singlePinNets.length ? "warn" : "pass" },
      { lbl: "硬件防呆提醒", val: String(report.hardwareWarnings.length), sub: "Type-C CC / I2C 上拉", cls: report.hardwareWarnings.length ? "warn" : "pass" },
      { lbl: "未填 LCSC 器件", val: String(report.missingLcsc.length), sub: "共扫描 " + report.totalComponents + " 件", cls: report.missingLcsc.length ? "warn" : "pass" },
    ]);

    if (!rows.length) {
      el("schTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 未检出网名拼错、Type-C CC 或单端悬空问题。</td></tr>';
      return;
    }
    el("schTableBody").innerHTML = rows.slice(0, 150).map((r, idx) =>
      "<tr>" +
      '<td><span class="sev-tag ' + (r.sev === "ERROR" ? "sev-error" : "sev-warn") + '">' + r.sev + "</span></td>" +
      '<td class="mono">' + escapeHtml(r.rule) + "</td>" +
      '<td class="mono"><strong>' + escapeHtml(r.ref) + "</strong></td>" +
      "<td>" + escapeHtml(r.msg) + "</td>" +
      '<td><button class="btn btn-sm sch-loc-btn" data-idx="' + idx + '" type="button">画布定位</button></td>' +
      "</tr>"
    ).join("");
    document.querySelectorAll(".sch-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = rows[Number(btn.dataset.idx)];
        if (item.pid) locatePrimitiveById(item.pid, locateDomain);
        else locateDesignatorsOnCanvas([item.ref.split(".")[0]]);
      });
    });
  });

  // =========================================================================
  // TAB 5: Signoff JSON Report Locator + AI Context Bridge
  // =========================================================================
  const REF_RE = /\b(?:U|R|C|L|D|Q|J|CN|JP|TB|SW|LED|X|Y|F|FB|RLY|TVS|TP)\d+\b/g;

  el("btnClearMarkers").addEventListener("click", async () => {
    if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
      await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers()).catch(() => undefined);
      toast("已清除画布指示标记");
    }
  });

  function extractFindingsFromReport(obj) {
    const out = [];
    function pushList(arr, sev, fallbackGate) {
      if (!Array.isArray(arr)) return;
      for (const item of arr) {
        const msg = typeof item === "string"
          ? item
          : (item.msg || item.message || item.detail || item.reason || JSON.stringify(item));
        const gate = (item && (item.gate || item.code || item.rule || item.check)) || fallbackGate;
        const refs = Array.from(new Set((String(msg).match(REF_RE) || []).concat(item && item.ref ? [String(item.ref)] : [])));
        out.push({ sev, gate: String(gate || "-"), refs, msg: String(msg) });
      }
    }
    if (!obj || typeof obj !== "object") return out;
    pushList(obj.errors, "ERROR", "GATE");
    pushList(obj.warnings, "WARN", "GATE");
    for (const subKey of ["pcb_audit", "signoff", "signoff_audit", "tapeout_signoff", "canvas_audit", "netlist_audit", "physics_audit", "sch_audit", "audit"]) {
      if (obj[subKey] && typeof obj[subKey] === "object") {
        pushList(obj[subKey].errors, "ERROR", subKey.toUpperCase());
        pushList(obj[subKey].warnings, "WARN", subKey.toUpperCase());
      }
    }
    return out;
  }

  function loadReportJson(text, fileName) {
    try {
      const parsed = JSON.parse(text);
      const rows = extractFindingsFromReport(parsed);
      const errCnt = rows.filter((r) => r.sev === "ERROR").length;
      const warnCnt = rows.filter((r) => r.sev === "WARN").length;
      const passed = parsed.passed !== undefined ? Boolean(parsed.passed) : errCnt === 0;

      el("reportStatus").className = passed ? "notice ok" : "notice err";
      el("reportStatus").textContent = "已加载报告「" + fileName + "」：总计 " + rows.length + " 条记录（" + errCnt + " Error / " + warnCnt + " Warning）。";
      renderKpis("reportKpis", [
        { lbl: "签核结论", val: passed ? "PASS" : "FAIL", sub: fileName, cls: passed ? "pass" : "err" },
        { lbl: "阻断 Error", val: String(errCnt), sub: "点击行定位画布", cls: errCnt ? "err" : "pass" },
        { lbl: "提醒 Warning", val: String(warnCnt), sub: "建议复核优化", cls: warnCnt ? "warn" : "pass" },
        { lbl: "含可定位位号条目", val: String(rows.filter((r) => r.refs.length > 0).length), sub: "支持画布自动居中" },
      ]);

      if (!rows.length) {
        el("reportTableBody").innerHTML = '<tr><td colspan="5"><span class="sev-tag sev-pass">PASS</span> 该签核报告零报错、零告警。</td></tr>';
        return;
      }
      el("reportTableBody").innerHTML = rows.slice(0, 200).map((r, idx) =>
        "<tr>" +
        '<td><span class="sev-tag ' + (r.sev === "ERROR" ? "sev-error" : "sev-warn") + '">' + r.sev + "</span></td>" +
        '<td class="mono">' + escapeHtml(r.gate) + "</td>" +
        '<td class="mono">' + escapeHtml(r.refs.slice(0, 4).join(", ") || "-") + "</td>" +
        "<td>" + escapeHtml(r.msg) + "</td>" +
        '<td>' + (r.refs.length ? '<button class="btn btn-sm rep-loc-btn" data-idx="' + idx + '" type="button">画布定位</button>' : '<span class="caption">无位号</span>') + "</td>" +
        "</tr>"
      ).join("");
      document.querySelectorAll(".rep-loc-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = rows[Number(btn.dataset.idx)];
          locateDesignatorsOnCanvas(item.refs);
        });
      });
    } catch (err) {
      el("reportStatus").className = "notice err";
      el("reportStatus").textContent = "JSON 解析失败：" + (err && err.message ? err.message : String(err));
    }
  }

  const drop = el("reportDrop");
  const fileInput = el("reportFile");
  drop.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const f = fileInput.files && fileInput.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => loadReportJson(String(reader.result || ""), f.name);
    reader.readAsText(f, "utf-8");
  });
  drop.addEventListener("dragover", (ev) => { ev.preventDefault(); drop.classList.add("dragover"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("dragover"));
  drop.addEventListener("drop", (ev) => {
    ev.preventDefault();
    drop.classList.remove("dragover");
    const f = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => loadReportJson(String(reader.result || ""), f.name);
    reader.readAsText(f, "utf-8");
  });

  // AI Context Extractor
  let latestAiContext = "";
  el("btnGenAiContext").addEventListener("click", async () => {
    const lines = ["# EasyEDA Pro Board Snapshot (AgentEDA-Flow Companion v4.0.0)"];
    if (!EDA) {
      lines.push("- Mode: Offline Browser Preview (no active EasyEDA host)");
    } else {
      try {
        const doc = EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.getCurrentDocumentInfo === "function"
          ? await EDA.dmt_SelectControl.getCurrentDocumentInfo()
          : null;
        if (doc) lines.push("- Active Document: `" + (doc.name || doc.uuid || "unknown") + "` (type=" + (doc.documentType || "?") + ")");
      } catch (_e) {}
      try {
        const { bbox, comps } = await readPcbOutlineAndComps();
        if (bbox) {
          lines.push("- PCB Outline: `" + bbox.widthMm.toFixed(2) + " × " + bbox.heightMm.toFixed(2) + " mm` (" + bbox.widthMil.toFixed(0) + " × " + bbox.heightMil.toFixed(0) + " mil)");
        }
        if (comps.length) lines.push("- PCB Components: `" + comps.length + "`");
        if (EDA.pcb_Layer && typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
          const lc = await EDA.pcb_Layer.getTheNumberOfCopperLayers();
          if (lc) lines.push("- Copper Layers: `" + lc + "L`");
        }
        if (EDA.pcb_Net && typeof EDA.pcb_Net.getAllNetsName === "function") {
          const nets = (await EDA.pcb_Net.getAllNetsName()) || [];
          const cls = Core.classifyNetsForRules(nets);
          lines.push("- Named Nets: `" + cls.totalNets + "` (Power=" + cls.powerNets.length + ", USB90=" + cls.usb90Pairs.length + ", Diff100=" + cls.diff100Pairs.length + ", RF50=" + cls.rf50Nets.length + ", EqGroups=" + cls.eqGroups.length + ")");
          if (cls.powerNets.length) lines.push("- Power Rails: `" + cls.powerNets.join(", ") + "`");
          if (cls.usb90Pairs.length || cls.diff100Pairs.length) {
            lines.push("- Diff Pairs: `" + [...cls.usb90Pairs, ...cls.diff100Pairs].map((d) => d.pos + "/" + d.neg).join(", ") + "`");
          }
        }
      } catch (_e) {}
    }
    const st = currentStackup();
    if (st.stackup) {
      lines.push("- Selected Stackup: `" + st.stackup + "` (50Ω CPWG=" + (st.rf_50ohm_cpwg_12mil_gap && st.rf_50ohm_cpwg_12mil_gap.solved_width_mil) + " mil, 90Ω USB=" + (st.usb_90ohm_diff_7mil_space && st.usb_90ohm_diff_7mil_space.solved_width_mil) + " mil, 100Ω Diff=" + (st.eth_can_100ohm_diff_8mil_space && st.eth_can_100ohm_diff_8mil_space.solved_width_mil) + " mil)");
    }
    latestAiContext = lines.join("\n");
    el("aiContextBox").textContent = latestAiContext;
    el("btnCopyAiContext").disabled = false;
    toast("已提取当前工程 AI 诊断上下文");
  });

  el("btnCopyAiContext").addEventListener("click", () => copyText(latestAiContext, "已复制 AI 诊断上下文"));
  el("btnCopyCmd").addEventListener("click", () => copyText(el("cliSnippet").textContent || "", "已复制 AgentEDA-Flow 快速接入命令"));

  // =========================================================================
  // TAB 0: Whole-Board X-Ray Health Cockpit + Batch Fix + HTML Report Export
  // =========================================================================
  let lastCockpitState = null;
  let cockpitFilter = "all";

  if (el("cockpitRadarWrap")) {
    el("cockpitRadarWrap").innerHTML = Core.renderHealthRadarSvg(null);
  }

  function renderCockpitState(state) {
    lastCockpitState = state;
    if (!state) {
      el("cockpitScoreVal").textContent = "--";
      el("cockpitGradePill").textContent = "待体检";
      el("cockpitGradePill").className = "grade-pill";
      el("cockpitRadarWrap").innerHTML = Core.renderHealthRadarSvg(null);
      return;
    }
    const h = state.health;
    el("cockpitScoreVal").textContent = String(h.score);
    const gp = el("cockpitGradePill");
    gp.textContent = "评级 " + h.grade;
    gp.className = "grade-pill " + (h.score >= 85 ? "pass" : (h.score >= 65 ? "warn" : "err"));
    el("cockpitRadarWrap").innerHTML = Core.renderHealthRadarSvg(h);

    const errCnt = state.findings.filter((f) => f.sev === "ERROR").length;
    const warnCnt = state.findings.filter((f) => f.sev === "WARN").length;
    const s = state.boardSummary || {};
    renderKpis("cockpitKpis", [
      {
        lbl: "板框尺寸 & 免费券",
        val: s.outline || "未检出",
        sub: s.freeSizeOk === true ? "符合 100×100mm" : (s.freeSizeOk === false ? "超出免费券" : "来自报告/待扫"),
        cls: s.freeSizeOk === true ? "pass" : (s.freeSizeOk === false ? "warn" : ""),
      },
      {
        lbl: "铜层 / 器件 / 过孔",
        val: (s.layers ? s.layers + "L" : "-") + " / " + (s.components != null ? s.components : "-"),
        sub: (s.vias != null ? s.vias : "-") + " 颗过孔",
      },
      {
        lbl: "预计可省打样费用",
        val: "¥" + h.savings.totalRmb,
        sub: "BOM ¥" + h.savings.bomRmb + " · 微孔 ¥" + h.savings.microviaRmb,
        cls: h.savings.totalRmb > 0 ? "warn" : "pass",
      },
      {
        lbl: "待修问题汇总",
        val: errCnt + "E / " + warnCnt + "W",
        sub: "共 " + state.findings.length + " 条记录",
        cls: errCnt ? "err" : (warnCnt ? "warn" : "pass"),
      },
    ]);

    const fx = state.fixables || { paidViaPids: [], silkPatches: [], keepoutTargets: [], pinSilkLabels: [] };
    if (el("cntFixPaidVias")) el("cntFixPaidVias").textContent = String(fx.paidViaPids.length);
    if (el("cntFixSilk")) el("cntFixSilk").textContent = String(fx.silkPatches.length);
    if (el("cntFixKeepout")) el("cntFixKeepout").textContent = String(fx.keepoutTargets.length);
    if (el("cntFixPinSilk")) el("cntFixPinSilk").textContent = String(fx.pinSilkLabels.length);
    const totalFixable = fx.paidViaPids.length + fx.silkPatches.length + fx.keepoutTargets.length + fx.pinSilkLabels.length;
    el("btnCockpitBatchFix").disabled = !EDA || totalFixable === 0;
    el("btnCockpitExportHtml").disabled = false;
    el("btnCockpitMarkCanvas").disabled = !EDA || state.findings.length === 0;

    renderCockpitTable();
  }

  function renderCockpitTable() {
    const tbody = el("cockpitTableBody");
    if (!tbody || !lastCockpitState) return;
    const all = lastCockpitState.findings || [];
    const filtered = cockpitFilter === "all" ? all : all.filter((f) => f.sev === cockpitFilter);
    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="6"><span class="sev-tag sev-pass">PASS</span> 当前筛选下无问题条目。</td></tr>';
      return;
    }
    tbody.innerHTML = filtered.slice(0, 160).map((f, idx) =>
      "<tr>" +
      '<td><span class="sev-tag ' + (f.sev === "ERROR" ? "sev-error" : "sev-warn") + '">' + escapeHtml(f.sev) + "</span></td>" +
      '<td class="mono">' + escapeHtml(f.dim || "-") + "</td>" +
      '<td class="mono">' + escapeHtml(f.rule || "-") + "</td>" +
      '<td class="mono"><strong>' + escapeHtml(f.target || "-") + "</strong></td>" +
      "<td>" + escapeHtml(f.msg || "-") + "</td>" +
      '<td>' + ((f.pid || (f.refs && f.refs.length))
        ? '<button class="btn btn-sm ck-loc-btn" data-idx="' + idx + '" type="button">定位</button>'
        : '<span class="caption">-</span>') + "</td>" +
      "</tr>"
    ).join("");
    tbody.querySelectorAll(".ck-loc-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = filtered[Number(btn.dataset.idx)];
        if (item.pid) locatePrimitiveById(item.pid, item.domain || "pcb");
        else if (item.refs && item.refs.length) locateDesignatorsOnCanvas(item.refs);
      });
    });
  }

  document.querySelectorAll("[data-ck-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cockpitFilter = btn.dataset.ckFilter || "all";
      document.querySelectorAll("[data-ck-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderCockpitTable();
    });
  });

  async function runCockpitScan() {
    if (!EDA) {
      el("cockpitStatus").className = "notice warn";
      el("cockpitStatus").textContent = "当前为独立浏览器预览模式，无法读取实时画布；可点击「导入 JSON 生成报告」离线体验完整体检驾驶舱。";
      return;
    }
    el("cockpitStatus").className = "notice";
    el("cockpitStatus").textContent = "正在并行执行 6 维整板 X-Ray 扫描（DFM / 过孔墙 / BOM / 丝印 / 禁布区 / 排针 / 网表）...";

    let docName = "ActiveBoard";
    try {
      if (EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.getCurrentDocumentInfo === "function") {
        const d = await EDA.dmt_SelectControl.getCurrentDocumentInfo();
        if (d) docName = d.name || d.uuid || docName;
      }
    } catch (_e) {}

    const { bbox, comps } = await readPcbOutlineAndComps();
    let layerCount = 0;
    try {
      if (EDA.pcb_Layer && typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
        layerCount = Number(await EDA.pcb_Layer.getTheNumberOfCopperLayers()) || 0;
      }
    } catch (_e) {}

    const allPads = await collectAllBoardPads();
    const smdPads = allPads.filter((p) => p.holeD <= 0 && (p.layer === 1 || p.layer === 2));

    const findings = [];
    const paidViaPids = [];
    const silkPatchMap = new Map();
    const keepoutTargets = [];
    let pinSilkLabels = [];
    let viaCount = 0;
    let viaSlotWarnings = 0;
    let skewWarnings = 0;
    let silkUpsideDown = 0;
    let silkBadMirror = 0;
    let silkTinyCount = 0;
    let bomSavableKinds = 0;
    let schTypoCount = 0;
    let schSinglePinCount = 0;
    let schHwWarnings = 0;
    let missingLcscCount = 0;

    const freeSizeOk = bbox ? (bbox.widthMm <= 100.05 && bbox.heightMm <= 100.05) : null;
    if (bbox && !freeSizeOk) {
      findings.push({
        sev: "WARN", dim: "成本", rule: "JLC_FREE_100X100", target: "BoardOutline",
        msg: "板框 " + bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + " mm 超过 100×100mm 免费打样门槛。",
      });
    }

    // 1. Vias & drill-wall & small-SMD via-in-pad
    try {
      if (EDA.pcb_PrimitiveVia && typeof EDA.pcb_PrimitiveVia.getAll === "function") {
        const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
        viaCount = vias.length;
        const recs = [];
        for (const v of vias) {
          const pid = safeGet(v, "getState_PrimitiveId", "primitiveId", "");
          const h = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", 0));
          const d = Number(safeGet(v, "getState_Diameter", "diameter", 0));
          const net = String(safeGet(v, "getState_Net", "net", "-") || "-");
          const vx = Number(safeGet(v, "getState_X", "x", NaN));
          const vy = Number(safeGet(v, "getState_Y", "y", NaN));
          if (Number.isFinite(vx) && Number.isFinite(vy)) recs.push({ pid, x: vx, y: vy, diameter: d || 24, holeDiameter: h || 12, net });
          if (h > 0 && (h < 11.7 || d < 19.5)) {
            paidViaPids.push(pid);
            findings.push({
              sev: "WARN", dim: "成本", rule: "JLC_PAID_MICROVIA", target: "Via(" + net + ")", pid,
              msg: "孔径 " + h.toFixed(1) + "/" + d.toFixed(1) + " mil 低于免费门槛，可一键升级为 24.2/12.1 mil。",
            });
          }
        }
        const vip = Core.auditSmallSmdViaInPad(smdPads, recs, { minDamMil: 0.0 });
        for (const hit of vip.slice(0, 15)) {
          findings.push({
            sev: hit.drillInsidePad ? "ERROR" : "WARN", dim: "DFM", rule: "JLC_SMALL_SMD_VIA_IN_PAD",
            target: hit.padRef, pid: hit.pid,
            msg: (hit.drillInsidePad ? "钻孔落入小焊盘铜面" : "焊环压进小焊盘边缘") + "（环距 " + hit.ringGapMil + " mil）。",
          });
        }
        const vw = Core.auditViaWallAndAntiPadSlots(recs);
        viaSlotWarnings = vw.slotWarnings.length;
        for (const dw of vw.drillWallErrors.slice(0, 10)) {
          findings.push({
            sev: "ERROR", dim: "DFM", rule: "JLC_VIA_DRILL_WALL", target: dw.nets.join("/"), pid: dw.pid,
            msg: "不同网过孔孔壁距 " + dw.wallMil + " mil (< 0.254mm 红线)。",
          });
        }
        for (const sl of vw.slotWarnings.slice(0, 8)) {
          findings.push({
            sev: "WARN", dim: "SI", rule: "VIA_WALL_ANTIPAD_SLOT", target: sl.viaCount + "孔/" + sl.spanMm + "mm", pid: sl.pid,
            msg: "密集过孔形成 " + sl.spanMm + " mm 反焊盘连槽，建议交错排布。",
          });
        }
      }
    } catch (_e) {}

    // 2. Min track width
    try {
      if (EDA.pcb_PrimitiveLine && typeof EDA.pcb_PrimitiveLine.getAll === "function") {
        const lines = (await EDA.pcb_PrimitiveLine.getAll()) || [];
        for (const ln of lines) {
          const w = Number(safeGet(ln, "getState_LineWidth", "lineWidth", 0));
          if (w > 0 && w < 3.9) {
            findings.push({
              sev: "ERROR", dim: "DFM", rule: "JLC_MIN_TRACE_WIDTH",
              target: String(safeGet(ln, "getState_Net", "net", "Track") || "Track"),
              pid: safeGet(ln, "getState_PrimitiveId", "primitiveId", ""),
              msg: "线宽 " + w.toFixed(2) + " mil 低于 4 mil 常规下限。",
            });
          }
        }
      }
    } catch (_e) {}

    // 3. Diff-pair skew quick check
    try {
      if (EDA.pcb_Drc && EDA.pcb_Net && typeof EDA.pcb_Net.getNetLength === "function") {
        const diffs = (await EDA.pcb_Drc.getAllDifferentialPairs()) || [];
        if (Array.isArray(diffs)) {
          for (const dp of diffs) {
            const pNet = dp.positiveNet || dp.positive || "";
            const nNet = dp.negativeNet || dp.negative || "";
            if (!pNet || !nNet) continue;
            const dl = Math.abs((Number(await EDA.pcb_Net.getNetLength(pNet)) || 0) - (Number(await EDA.pcb_Net.getNetLength(nNet)) || 0));
            if (dl > 20) {
              skewWarnings += 1;
              findings.push({
                sev: "WARN", dim: "SI", rule: "DIFF_SKEW", target: dp.name || pNet,
                msg: "差分对线长偏差 " + dl.toFixed(1) + " mil (> 20 mil)。",
              });
            }
          }
        }
      }
    } catch (_e) {}

    // 4. Silkscreen + Header semantic labels + Existing L1 no-pours
    let existingRegionNames = new Set();
    try {
      if (EDA.pcb_PrimitiveRegion && typeof EDA.pcb_PrimitiveRegion.getAll === "function") {
        const regs = (await EDA.pcb_PrimitiveRegion.getAll()) || [];
        for (const r of regs) {
          existingRegionNames.add(String(safeGet(r, "getState_Name", "name", "") || "").toUpperCase());
        }
      }
    } catch (_e) {}
    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      const name = String(safeGet(c, "getState_Name", "name", "") || "").trim();
      const pid = safeGet(c, "getState_PrimitiveId", "primitiveId", "");
      const isXtal = /^(?:X|Y)\d+$/i.test(des) || /XTAL|CRYSTAL|MHZ|KHZ/i.test(name);
      const isInd = /^L\d+$/i.test(des) && !/LED/i.test(des);
      if ((isXtal || isInd) && !existingRegionNames.has(("AEF_L1_NOPOUR_" + des).toUpperCase())) {
        const cx = Number(safeGet(c, "getState_X", "x", 0));
        const cy = Number(safeGet(c, "getState_Y", "y", 0));
        keepoutTargets.push({ des, pid, minX: cx - 70, minY: cy - 70, maxX: cx + 70, maxY: cy + 70 });
        findings.push({
          sev: "WARN", dim: "SI", rule: "MISSING_L1_NOPOUR", target: des, pid,
          msg: (isXtal ? "晶振" : "功率电感") + "缺少 L1 no-pours 禁铺铜框（保 L2_GND 实心）。",
        });
      }
    }

    const silkItems = [];
    const existingStrings = [];
    try {
      if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.getAll === "function") {
        const strs = (await EDA.pcb_PrimitiveString.getAll()) || [];
        for (const s of strs) {
          const layer = Number(safeGet(s, "getState_Layer", "layer", 0));
          if (layer !== 3 && layer !== 4) continue;
          const txt = String(safeGet(s, "getState_Text", "text", "") || "");
          const x = Number(safeGet(s, "getState_X", "x", NaN));
          const y = Number(safeGet(s, "getState_Y", "y", NaN));
          const fs = Number(safeGet(s, "getState_FontSize", "fontSize", 0));
          existingStrings.push({ layer, text: txt, x, y, cx: x, cy: y - fs * 0.5 });
          silkItems.push({
            source: "string", layer, pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
            text: txt, x, y, mirror: Boolean(safeGet(s, "getState_Mirror", "mirror", false)),
            rotation: Number(safeGet(s, "getState_Rotation", "rotation", 0)),
            fontSize: fs, lineWidth: Number(safeGet(s, "getState_LineWidth", "lineWidth", 0)),
          });
        }
      }
      if (EDA.pcb_PrimitiveAttribute && typeof EDA.pcb_PrimitiveAttribute.getAll === "function") {
        const attrs = (await EDA.pcb_PrimitiveAttribute.getAll()) || [];
        for (const a of attrs) {
          const layer = Number(safeGet(a, "getState_Layer", "layer", 0));
          if (layer !== 3 && layer !== 4) continue;
          if (safeGet(a, "getState_ValueVisible", "valueVisible", false) !== true) continue;
          silkItems.push({
            source: "attr", layer, pid: safeGet(a, "getState_PrimitiveId", "primitiveId", ""),
            text: String(safeGet(a, "getState_Value", "value", "") || safeGet(a, "getState_Key", "key", "") || ""),
            x: Number(safeGet(a, "getState_X", "x", NaN)), y: Number(safeGet(a, "getState_Y", "y", NaN)),
            mirror: Boolean(safeGet(a, "getState_Mirror", "mirror", false)),
            rotation: Number(safeGet(a, "getState_Rotation", "rotation", 0)),
            fontSize: Number(safeGet(a, "getState_FontSize", "fontSize", 0)),
            lineWidth: Number(safeGet(a, "getState_LineWidth", "lineWidth", 0)),
          });
        }
      }
    } catch (_e) {}
    const silkIssues = Core.auditSilkscreenItems(silkItems, { minFontMil: 22, minStrokeMil: 3.8 });
    for (const si of silkIssues) {
      if (si.kind === "UPSIDE_DOWN") silkUpsideDown += 1;
      else if (si.kind === "BOT_WRONG_MIRROR") silkBadMirror += 1;
      else silkTinyCount += 1;
      if (si.kind === "UPSIDE_DOWN" || si.kind === "BOT_WRONG_MIRROR") {
        const prev = silkPatchMap.get(si.pid) || { pid: si.pid, source: si.source, patch: {} };
        Object.assign(prev.patch, si.fixPatch || { rotation: si.suggestedRot });
        silkPatchMap.set(si.pid, prev);
      }
    }
    if (silkUpsideDown || silkBadMirror) {
      findings.push({
        sev: "WARN", dim: "丝印", rule: "SILK_ORIENTATION", target: (silkUpsideDown + silkBadMirror) + " 处",
        msg: "发现 " + silkUpsideDown + " 处倒置丝印与 " + silkBadMirror + " 处 L4 错误镜像，支持一键扶正。",
      });
    }

    // Header semantic pin labels
    const padsByRef = new Map();
    for (const p of allPads) {
      const m = String(p.ref || "").match(/^([A-Z]+\d+)\.(.+)$/i);
      if (!m) continue;
      const hd = m[1].toUpperCase();
      if (!padsByRef.has(hd)) padsByRef.set(hd, []);
      padsByRef.get(hd).push({ number: m[2], net: p.net, x: p.x, y: p.y });
    }
    const headers = [];
    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim().toUpperCase();
      if (/^(?:J|P|CN|H|JP|TB)\d+$/i.test(des) && padsByRef.has(des)) {
        headers.push({ designator: des, pins: padsByRef.get(des) });
      }
    }
    pinSilkLabels = Core.planHeaderPinSemanticSilk(headers, existingStrings, { layer: 3 }).labels;

    // 5. BOM basic-part savings
    const uniqExt = new Set();
    for (const c of comps) {
      const des = String(safeGet(c, "getState_Designator", "designator", "") || "").trim();
      if (!des || /^(?:FRAME|GND|PWR|TITLE)/i.test(des)) continue;
      const val = String(safeGet(c, "getState_Name", "value", "") || safeGet(c, "getState_ManufacturerId", "name", "") || "").trim();
      const attrs = safeGet(c, "getState_OtherProperty", "otherProperty", {}) || {};
      const lcsc = String(attrs["Supplier Part"] || attrs.lcsc || safeGet(c, "getState_SupplierId", "supplierId", "") || "").trim().toUpperCase();
      const fp = String(attrs["Supplier Footprint"] || attrs.Footprint || safeGet(c, "getState_FootprintName", "footprintName", "") || "").trim();
      if (!lcsc || !/^C\d{4,}$/.test(lcsc)) missingLcscCount += 1;
      if (lcsc && basicByLcsc.has(lcsc)) continue;
      const rec = basicByValPkg.get(normVal(val) + "|" + normPkg(fp));
      if (rec && rec.lcsc !== lcsc) uniqExt.add(lcsc || (normVal(val) + "|" + normPkg(fp)));
    }
    bomSavableKinds = uniqExt.size;
    if (bomSavableKinds) {
      findings.push({
        sev: "WARN", dim: "成本", rule: "BOM_EXTENDED_SAVABLE", target: bomSavableKinds + " 种料",
        msg: "发现 " + bomSavableKinds + " 种扩展库阻容可替换为立创基础库，预计省换料费 ¥" + (bomSavableKinds * 20) + "。",
      });
    }

    // 6. Optional schematic/netlist typo check
    try {
      let rawNl = null;
      if (EDA.sch_Netlist && typeof EDA.sch_Netlist.getNetlist === "function") rawNl = await EDA.sch_Netlist.getNetlist().catch(() => null);
      if (!rawNl && EDA.pcb_Net && typeof EDA.pcb_Net.getNetlist === "function") rawNl = await EDA.pcb_Net.getNetlist().catch(() => null);
      if (rawNl) {
        const rich = Core.parseEasyEdaNetlistJson(rawNl, new Map());
        const sr = Core.analyzeSchematicData(rich);
        schTypoCount = sr.suspectedTypos.length;
        schSinglePinCount = sr.singlePinNets.length;
        schHwWarnings = sr.hardwareWarnings.length;
        for (const tp of sr.suspectedTypos.slice(0, 10)) {
          findings.push({
            sev: "ERROR", dim: "网表", rule: "SUSPECTED_NET_TYPO", target: tp.hangingRef, refs: [tp.hangingRef.split(".")[0]],
            msg: "悬空网「" + tp.hangingNet + "」疑似与「" + tp.candidateNet + "」拼写不一致。",
          });
        }
      }
    } catch (_e) {}

    const dfmErrors = findings.filter((f) => f.dim === "DFM" && f.sev === "ERROR").length;
    const dfmWarnings = findings.filter((f) => f.dim === "DFM" && f.sev === "WARN").length;
    const health = Core.computeBoardHealthScore({
      dfmErrors, dfmWarnings, paidViaCount: paidViaPids.length, bomSavableKinds,
      over100mm: freeSizeOk === false, skewWarnings, viaSlotWarnings,
      keepoutMissing: keepoutTargets.length, silkUpsideDown, silkBadMirror,
      silkTinyCount, headerPinsMissing: pinSilkLabels.length, schTypoCount,
      schSinglePinCount, schHwWarnings, missingLcscCount,
    });

    el("cockpitStatus").className = dfmErrors || schTypoCount ? "notice err" : (findings.length ? "notice warn" : "notice ok");
    el("cockpitStatus").textContent = "整板体检完成（" + docName + "）：综合得分 " + health.score + "/100（" + health.grade + "），预计可省 ¥" + health.savings.totalRmb + "。";

    renderCockpitState({
      docName,
      generatedAt: new Date().toLocaleString("zh-CN"),
      boardSummary: {
        outline: bbox ? (bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + "mm") : null,
        freeSizeOk, layers: layerCount || null, components: comps.length, vias: viaCount,
      },
      health,
      findings,
      fixables: {
        paidViaPids,
        silkPatches: Array.from(silkPatchMap.values()),
        keepoutTargets,
        pinSilkLabels,
      },
    });
  }

  function loadCockpitFromReport(rawText, fileName) {
    try {
      const parsed = JSON.parse(rawText);
      const rawRows = extractFindingsFromReport(parsed);
      const findings = rawRows.map((r) => {
        const g = String(r.gate || "").toUpperCase();
        let dim = "DFM";
        if (/SILK|TERM|LEGEND/.test(g)) dim = "丝印";
        else if (/BOM|COST|MICROVIA|100X100|LCSC/.test(g)) dim = "成本";
        else if (/SKEW|RF|CPWG|IMP|SLOT|PLANE|KEEPOUT|DECAP|CORNER|SI/.test(g)) dim = "SI";
        else if (/TYPO|NET|SCH|PIN|CC|I2C/.test(g)) dim = "网表";
        return {
          sev: r.sev, dim, rule: r.gate, target: (r.refs && r.refs.slice(0, 3).join(",")) || "-",
          refs: r.refs || [], msg: r.msg,
        };
      });
      const dfmErrors = findings.filter((f) => f.dim === "DFM" && f.sev === "ERROR").length;
      const dfmWarnings = findings.filter((f) => f.dim === "DFM" && f.sev === "WARN").length;
      const paidViaCount = findings.filter((f) => /MICROVIA|PAID_VIA/i.test(f.rule)).length;
      const skewWarnings = findings.filter((f) => /SKEW|CORNER|DECAP/i.test(f.rule)).length;
      const viaSlotWarnings = findings.filter((f) => /SLOT/i.test(f.rule)).length;
      const silkUpsideDown = findings.filter((f) => /SILK/i.test(f.rule)).length;
      const schTypoCount = findings.filter((f) => /TYPO/i.test(f.rule)).length;
      const schSinglePinCount = findings.filter((f) => /SINGLE_PIN/i.test(f.rule)).length;
      const bomSavableKinds = (parsed.bom_savings && Number(parsed.bom_savings.savable_kinds)) ||
        findings.filter((f) => /BOM_EXTENDED/i.test(f.rule)).length;
      const summaryObj = parsed.summary || {};
      const layers = Number(parsed.copper_layers || summaryObj.layers || (parsed.pcb_audit && parsed.pcb_audit.summary && parsed.pcb_audit.summary.layers) || 0) || null;
      const components = parsed.component_count != null ? Number(parsed.component_count) : (summaryObj.component_count != null ? Number(summaryObj.component_count) : null);
      const vias = parsed.via_count != null ? Number(parsed.via_count) : (summaryObj.via_count != null ? Number(summaryObj.via_count) : null);

      const health = Core.computeBoardHealthScore({
        dfmErrors, dfmWarnings, paidViaCount, bomSavableKinds,
        over100mm: Boolean(parsed.over_100mm), skewWarnings, viaSlotWarnings,
        silkUpsideDown, schTypoCount, schSinglePinCount,
      });

      el("cockpitStatus").className = health.score >= 85 ? "notice ok" : (health.score >= 65 ? "notice warn" : "notice err");
      el("cockpitStatus").textContent = "已从「" + fileName + "」导入体检数据：综合得分 " + health.score + "/100（" + health.grade + "），共 " + findings.length + " 条记录。";
      renderCockpitState({
        docName: parsed.title || parsed.board_name || fileName.replace(/\.json$/i, ""),
        generatedAt: new Date().toLocaleString("zh-CN"),
        boardSummary: {
          outline: parsed.outline_mm ? (parsed.outline_mm.width + "×" + parsed.outline_mm.height + "mm") : (parsed.outline || "-"),
          freeSizeOk: parsed.over_100mm === undefined ? null : !parsed.over_100mm,
          layers, components, vias,
        },
        health,
        findings,
        fixables: { paidViaPids: [], silkPatches: [], keepoutTargets: [], pinSilkLabels: [] },
      });
    } catch (err) {
      el("cockpitStatus").className = "notice err";
      el("cockpitStatus").textContent = "JSON 解析失败：" + (err && err.message ? err.message : String(err));
    }
  }

  // Expose helper for automated headless Edge verification without altering offline behavior
  window.AgentEdaCockpit = { loadFromReport: loadCockpitFromReport };

  if (el("btnCockpitScan")) el("btnCockpitScan").addEventListener("click", runCockpitScan);
  if (el("btnCockpitImportJson") && el("cockpitJsonFile")) {
    el("btnCockpitImportJson").addEventListener("click", () => el("cockpitJsonFile").click());
    el("cockpitJsonFile").addEventListener("change", () => {
      const f = el("cockpitJsonFile").files && el("cockpitJsonFile").files[0];
      if (!f) return;
      const rd = new FileReader();
      rd.onload = () => loadCockpitFromReport(String(rd.result || ""), f.name);
      rd.readAsText(f, "utf-8");
    });
  }
  if (el("btnCockpitMarkCanvas")) {
    el("btnCockpitMarkCanvas").addEventListener("click", async () => {
      if (!lastCockpitState || !EDA) return;
      const refs = [];
      for (const f of lastCockpitState.findings) {
        if (f.refs) refs.push(...f.refs);
        else if (f.target && /^[A-Z]+\d+/i.test(f.target)) refs.push(f.target.split(".")[0]);
      }
      const uniq = Array.from(new Set(refs)).slice(0, 30);
      if (uniq.length) await locateDesignatorsOnCanvas(uniq);
      else toast("当前问题无可供画布标红的器件位号");
    });
  }
  if (el("btnCockpitClearMarks")) {
    el("btnCockpitClearMarks").addEventListener("click", async () => {
      if (EDA && EDA.dmt_EditorControl && typeof EDA.dmt_EditorControl.removeIndicatorMarkers === "function") {
        await Promise.resolve(EDA.dmt_EditorControl.removeIndicatorMarkers()).catch(() => undefined);
        toast("已清除画布标红标记");
      }
    });
  }
  if (el("btnCockpitExportHtml")) {
    el("btnCockpitExportHtml").addEventListener("click", async () => {
      if (!lastCockpitState) return;
      const html = Core.generateHealthReportHtml(lastCockpitState);
      const safeName = String(lastCockpitState.docName || "board").replace(/[^a-zA-Z0-9_-]+/g, "_");
      await saveTextFile(html, safeName + "_health_report.html", "text/html;charset=utf-8");
    });
  }
  if (el("btnCockpitBatchFix")) {
    el("btnCockpitBatchFix").addEventListener("click", async () => {
      if (!EDA || !lastCockpitState || !lastCockpitState.fixables) return;
      const fx = lastCockpitState.fixables;
      const log = [];
      if (el("chkFixPaidVias").checked && fx.paidViaPids.length && EDA.pcb_PrimitiveVia) {
        let n = 0;
        for (const pid of fx.paidViaPids) {
          try { if ((await EDA.pcb_PrimitiveVia.modify(pid, { holeDiameter: 12.1, diameter: 24.2 })) !== false) n += 1; } catch (_e) {}
        }
        log.push("收费孔→免费孔 " + n + "/" + fx.paidViaPids.length);
      }
      if (el("chkFixSilk").checked && fx.silkPatches.length) {
        let n = 0;
        for (const rec of fx.silkPatches) {
          try {
            if (rec.source === "attr" && EDA.pcb_PrimitiveAttribute) {
              if ((await EDA.pcb_PrimitiveAttribute.modify(rec.pid, rec.patch)) !== false) n += 1;
            } else if (EDA.pcb_PrimitiveString) {
              if ((await EDA.pcb_PrimitiveString.modify(rec.pid, rec.patch)) !== false) n += 1;
            }
          } catch (_e) {}
        }
        log.push("丝印扶正/修镜像 " + n + "/" + fx.silkPatches.length);
      }
      if (el("chkFixKeepout").checked && fx.keepoutTargets.length) {
        let n = 0;
        for (const t of fx.keepoutTargets) {
          try { if (await createL1NoPourRegion(t, 14)) n += 1; } catch (_e) {}
        }
        log.push("L1 禁铺框 " + n + "/" + fx.keepoutTargets.length);
      }
      if (el("chkFixPinSilk").checked && fx.pinSilkLabels.length && EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.create === "function") {
        let n = 0;
        for (const lb of fx.pinSilkLabels) {
          try {
            const ok = await EDA.pcb_PrimitiveString.create(
              lb.layer, lb.x, lb.y, lb.text, "default", lb.fontSize, lb.lineWidth, 0, 0, false, lb.rotation, false
            );
            if (ok !== false && ok != null) n += 1;
          } catch (_e) {}
        }
        log.push("排针语义丝印 " + n + "/" + fx.pinSilkLabels.length);
      }
      toast(log.length ? ("批量修复完成：" + log.join(" · ")) : "未勾选可执行项");
      el("cockpitStatus").className = "notice ok";
      el("cockpitStatus").textContent = "批量修复完成（" + (log.join(" · ") || "无") + "），正在复核分数（支持 Ctrl+Z 撤销）...";
      await runCockpitScan();
    });
  }

  // =========================================================================
  // TAB 6: Optional Local Studio AI Copilot Chat Cabin (explicit opt-in)
  // =========================================================================
  let studioPollTimer = null;
  let studioMode = "free";
  let studioChatHasMessages = false;
  const studioLogLines = [];

  function appendStudioLog(line) {
    const stamp = new Date().toLocaleTimeString();
    studioLogLines.unshift("[" + stamp + "] " + line);
    if (studioLogLines.length > 40) studioLogLines.length = 40;
    const box = el("studioBridgeLog");
    if (box) box.textContent = studioLogLines.join("\n");
  }

  function setStudioStatus(cls, text, badge) {
    const stEl = el("studioBridgeStatus");
    const bdEl = el("studioConnBadge");
    if (stEl) {
      stEl.className = "notice mt-10" + (cls ? " " + cls : "");
      stEl.textContent = text;
    }
    if (bdEl && badge) bdEl.textContent = badge;
  }

  function populateStudioProjects(projects) {
    const sel = el("studioProjectSelect");
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = '<option value="">自动关联 / 新建工程</option>';
    (projects || []).forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.project_id;
      opt.textContent = p.name || p.project_id;
      opt.title = (p.name || p.project_id) + " (" + (p.stage || "requirements") + ")";
      sel.appendChild(opt);
    });
    if (cur && (projects || []).some((p) => p.project_id === cur)) sel.value = cur;
    else if ((projects || []).length === 1) sel.value = projects[0].project_id;
  }

  function appendChatBubble(role, text, metaText, suggestedActions) {
    const thread = el("studioChatThread");
    if (!thread) return;
    if (!studioChatHasMessages) {
      thread.innerHTML = "";
      studioChatHasMessages = true;
    }
    const wrap = document.createElement("div");
    wrap.className = "chat-msg " + role;

    const bubble = document.createElement("div");
    bubble.className = "chat-bubble";
    if (role === "assistant") {
      bubble.innerHTML = Core.renderSafeMarkdownLite(text);
      bubble.querySelectorAll(".ref-chip").forEach((chip) => {
        chip.addEventListener("click", () => {
          const ref = chip.dataset.ref;
          if (ref) locateDesignatorsOnCanvas([ref]);
        });
      });
    } else {
      bubble.textContent = text;
    }
    wrap.appendChild(bubble);

    if (role === "assistant" && Array.isArray(suggestedActions) && suggestedActions.length) {
      const actRow = document.createElement("div");
      actRow.className = "chat-actions";
      suggestedActions.forEach((act) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm";
        btn.textContent = act.label || act.action;
        btn.addEventListener("click", async () => {
          const norm = Core.normalizeStudioBridgeAction(act);
          if (norm.ok) {
            await executeBridgeAction(norm);
            appendStudioLog("对话动作触发：" + norm.action);
          }
        });
        actRow.appendChild(btn);
      });
      wrap.appendChild(actRow);
    }

    if (metaText) {
      const meta = document.createElement("div");
      meta.className = "chat-meta";
      meta.textContent = metaText;
      wrap.appendChild(meta);
    }

    thread.appendChild(wrap);
    thread.scrollTop = thread.scrollHeight;
  }

  document.querySelectorAll("#studioModeGroup .seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      studioMode = btn.dataset.studioMode || "free";
      document.querySelectorAll("#studioModeGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  function getValidatedStudioCreds() {
    const check = Core.validateLoopbackStudioUrl(el("studioUrlInput") ? el("studioUrlInput").value : "");
    const token = String((el("studioTokenInput") && el("studioTokenInput").value) || "").trim();
    if (!check.ok) return { ok: false, error: check.error };
    if (!token) return { ok: false, error: "请先粘贴 Studio 提供的配对令牌（X-AEF-Token）" };
    return { ok: true, url: check.url, token };
  }

  async function studioFetch(path, opts, creds) {
    const headers = Object.assign({ Accept: "application/json", "X-AEF-Token": creds.token }, (opts && opts.headers) || {});
    const init = Object.assign({}, opts || {}, { headers });
    const resp = await fetch(creds.url + path, init);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error((data && data.error) || ("HTTP " + resp.status));
    return data;
  }

  async function collectCanvasSnapshot() {
    const info = { doc: "offline-preview", componentCount: 0, selectedRefs: [], liveDrcCount: 0 };
    if (!EDA) return Core.buildStudioCanvasSnapshot(info);
    try {
      if (EDA.dmt_SelectControl && typeof EDA.dmt_SelectControl.getCurrentDocumentInfo === "function") {
        const doc = await EDA.dmt_SelectControl.getCurrentDocumentInfo();
        if (doc) {
          info.doc = doc.name || doc.uuid || "active-doc";
          info.documentType = doc.documentType || null;
        }
      }
    } catch (_e) {}
    try {
      const { bbox, comps } = await readPcbOutlineAndComps();
      if (bbox) info.outlineMm = { width: Number(bbox.widthMm.toFixed(2)), height: Number(bbox.heightMm.toFixed(2)) };
      info.componentCount = comps.length;
    } catch (_e) {}
    try {
      if (EDA.pcb_Layer && typeof EDA.pcb_Layer.getTheNumberOfCopperLayers === "function") {
        info.copperLayers = await EDA.pcb_Layer.getTheNumberOfCopperLayers();
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_Net && typeof EDA.pcb_Net.getAllNetsName === "function") {
        const nets = (await EDA.pcb_Net.getAllNetsName()) || [];
        const cls = Core.classifyNetsForRules(nets);
        info.netsSummary = { total: cls.totalNets, power: cls.powerNets.length, usb90: cls.usb90Pairs.length, diff100: cls.diff100Pairs.length, rf50: cls.rf50Nets.length };
      }
    } catch (_e) {}
    try {
      if (EDA.pcb_Drc && typeof EDA.pcb_Drc.check === "function") {
        const drc = await EDA.pcb_Drc.check(false, false, true);
        if (Array.isArray(drc)) info.liveDrcCount = drc.length;
      }
    } catch (_e) {}
    return Core.buildStudioCanvasSnapshot(info);
  }

  async function executeBridgeAction(norm) {
    if (norm.action === "highlight_locate") {
      if (norm.params.refs && norm.params.refs.length) {
        await locateDesignatorsOnCanvas(norm.params.refs);
        return { ok: true, action: norm.action, focused: norm.params.refs };
      }
      return { ok: false, error: "缺少待定位位号 refs" };
    }
    const tabMap = {
      apply_rules: "impedance",
      fix_microvias: "preflight",
      add_stitch_vias: "craft",
      add_keepout: "craft",
      fix_silkscreen: "craft",
      label_header_pins: "craft",
    };
    const targetTab = tabMap[norm.action];
    if (targetTab) {
      switchTab(targetTab);
      toast("已切换至对应工作台，请确认执行「" + norm.action + "」");
      return { ok: true, action: norm.action, switched_to_tab: targetTab, requires_user_confirm: true };
    }
    return { ok: false, error: "未实现的桥接动作：" + norm.action };
  }

  function stopStudioPolling() {
    if (studioPollTimer) {
      clearInterval(studioPollTimer);
      studioPollTimer = null;
    }
    const btn = el("btnStudioPollToggle");
    if (btn) btn.textContent = "开启指令轮询";
  }

  async function sendStudioChat(promptText) {
    const msg = String(promptText != null ? promptText : (el("studioChatInput") ? el("studioChatInput").value : "")).trim();
    if (!msg) return;
    const creds = getValidatedStudioCreds();
    if (!creds.ok) {
      setStudioStatus("err", creds.error, "未连接");
      return;
    }
    const sendBtn = el("btnStudioChatSend");
    const inp = el("studioChatInput");
    if (inp && promptText == null) inp.value = "";
    appendChatBubble("user", msg, "模式：" + (studioMode === "free" ? "自由协驾" : "严审把关"));
    if (sendBtn) {
      sendBtn.disabled = true;
      sendBtn.textContent = "思考中...";
    }
    try {
      const payload = {
        message: msg,
        project_id: (el("studioProjectSelect") && el("studioProjectSelect").value) || "",
        mode: studioMode,
      };
      if (el("chkStudioAttachCtx") && el("chkStudioAttachCtx").checked) {
        payload.canvas_snapshot = await collectCanvasSnapshot();
        if (lastCockpitState && lastCockpitState.health) {
          payload.cockpit_summary = {
            score: lastCockpitState.health.score,
            grade: lastCockpitState.health.grade,
            savings_rmb: lastCockpitState.health.savings.totalRmb,
            top_findings: lastCockpitState.findings.slice(0, 8).map((f) => ({
              sev: f.sev, rule: f.rule, target: f.target, msg: f.msg,
            })),
          };
        }
      }
      const res = await studioFetch("/api/plugin/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }, creds);
      if (res && res.ok) {
        const metaParts = [res.project_name || res.project_id || "Studio"];
        if (res.copilot_mode) metaParts.push(res.copilot_mode === "free" ? "自由协驾" : "严审把关");
        if (res.usage && res.usage.total_tokens) metaParts.push(res.usage.total_tokens + " tokens");
        appendChatBubble("assistant", res.content || "(空回复)", metaParts.join(" · "), res.suggested_actions || []);
        setStudioStatus("ok", "对话完成（工程：" + (res.project_name || res.project_id) + "）。", "本机已配对");
        appendStudioLog("对话回复成功 -> refs=" + ((res.refs || []).length));
      } else {
        appendChatBubble("error", (res && res.message) || "Studio 返回异常状态", res && res.code ? String(res.code) : "ERROR");
        appendStudioLog("对话中断：" + ((res && res.code) || "ERROR"));
      }
    } catch (err) {
      appendChatBubble("error", "请求失败：" + (err && err.message ? err.message : String(err)), "NETWORK");
      appendStudioLog("对话失败：" + (err && err.message ? err.message : String(err)));
    } finally {
      if (sendBtn) {
        sendBtn.disabled = false;
        sendBtn.textContent = "发送";
      }
    }
  }

  document.querySelectorAll(".quick-ask-btn").forEach((btn) => {
    btn.addEventListener("click", () => sendStudioChat(btn.dataset.prompt || btn.textContent));
  });
  if (el("btnStudioChatSend")) {
    el("btnStudioChatSend").addEventListener("click", () => sendStudioChat());
  }
  if (el("studioChatInput")) {
    el("studioChatInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        sendStudioChat();
      }
    });
  }

  if (el("btnStudioTest")) {
    el("btnStudioTest").addEventListener("click", async () => {
      const creds = getValidatedStudioCreds();
      if (!creds.ok) {
        setStudioStatus("err", creds.error, "配置有误");
        return;
      }
      try {
        const res = await studioFetch("/api/plugin/ping", { method: "GET" }, creds);
        populateStudioProjects(res.projects || []);
        setStudioStatus(
          "ok",
          "配对成功：Studio v" + (res.studio_version || "4.0.0") + "（" + (res.author || "Jeason Liu") + " " + (res.github_handle || "@linxi27667") + " · " + ((res.projects || []).length) + " 个工程）",
          "本机已配对"
        );
        appendStudioLog("鉴权配对成功 -> " + creds.url + " (v" + res.studio_version + ")");
      } catch (err) {
        setStudioStatus("err", "配对失败：" + (err && err.message ? err.message : String(err)), "未连接");
        appendStudioLog("配对失败：" + (err && err.message ? err.message : String(err)));
      }
    });
  }

  if (el("btnStudioPushCtx")) {
    el("btnStudioPushCtx").addEventListener("click", async () => {
      const creds = getValidatedStudioCreds();
      if (!creds.ok) {
        setStudioStatus("err", creds.error, "未连接");
        return;
      }
      try {
        const snap = await collectCanvasSnapshot();
        await studioFetch("/api/plugin/context", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(snap),
        }, creds);
        setStudioStatus("ok", "已上报当前画布上下文（器件 " + snap.component_count + "，DRC " + snap.live_drc_count + "）。", "本机已配对");
        appendStudioLog("上报画布快照：doc=" + snap.doc + " comps=" + snap.component_count);
      } catch (err) {
        setStudioStatus("err", "上报失败：" + (err && err.message ? err.message : String(err)), "未连接");
      }
    });
  }

  if (el("btnStudioPollToggle")) {
    el("btnStudioPollToggle").addEventListener("click", () => {
      if (studioPollTimer) {
        stopStudioPolling();
        appendStudioLog("已停止轮询指令队列");
        return;
      }
      const creds = getValidatedStudioCreds();
      if (!creds.ok) {
        setStudioStatus("err", creds.error, "未连接");
        return;
      }
      el("btnStudioPollToggle").textContent = "停止指令轮询";
      appendStudioLog("开始轮询本机指令队列（每 2.5 秒）");
      studioPollTimer = setInterval(async () => {
        try {
          const res = await studioFetch("/api/plugin/actions/poll", { method: "GET" }, creds);
          const actions = (res && res.actions) || [];
          for (const raw of actions) {
            const norm = Core.normalizeStudioBridgeAction(raw);
            if (!norm.ok) {
              appendStudioLog("忽略非法指令：" + norm.error);
              continue;
            }
            const out = await executeBridgeAction(norm);
            appendStudioLog("执行 " + norm.action + " -> " + (out.ok ? "完成" : out.error));
            if (norm.id) {
              await studioFetch("/api/plugin/actions/" + encodeURIComponent(norm.id) + "/result", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(out),
              }, creds).catch(() => undefined);
            }
          }
        } catch (err) {
          appendStudioLog("轮询异常：" + (err && err.message ? err.message : String(err)));
        }
      }, 2500);
    });
  }

  if (el("btnStudioDisconnect")) {
    el("btnStudioDisconnect").addEventListener("click", () => {
      stopStudioPolling();
      if (el("studioTokenInput")) el("studioTokenInput").value = "";
      setStudioStatus("", "已断开本机桥接并清空令牌，恢复纯离线模式。", "默认未连接");
      appendStudioLog("已手动断开连接");
    });
  }
})();
