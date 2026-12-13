/* AgentEDA-Flow Companion UI & EasyEDA Pro Host Controller (v3.8.0)
 * Pure offline vanilla JS, zero external network requests, zero CDNs.
 */
(function () {
  "use strict";

  const CATALOG = window.AGENT_EDA_CATALOG || { version: "3.8.0", stackups: [], basicParts: [] };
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
  el("verPill").textContent = "v" + (CATALOG.version || "3.8.0");
  el("envMeta").textContent = EDA ? "EasyEDA Pro 宿主已就绪（零权限离线模式）" : "独立浏览器预览模式（只读）";

  const tabBtns = Array.from(document.querySelectorAll(".tab-btn"));
  const panels = Array.from(document.querySelectorAll(".panel"));
  function switchTab(tabId) {
    tabBtns.forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
    panels.forEach((p) => p.classList.toggle("active", p.id === "panel-" + tabId));
  }
  tabBtns.forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  const urlTab = new URLSearchParams(window.location.search).get("tab");
  const tabAlias = { bom: "preflight", dfm: "preflight" };
  const resolvedTab = tabAlias[urlTab] || urlTab;
  if (resolvedTab && ["impedance", "preflight", "craft", "schaudit", "report"].includes(resolvedTab)) {
    switchTab(resolvedTab);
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
  // TAB 1: 17 Stackups + IPC-2152 + One-Click Rule Injection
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

  stackupSelect.addEventListener("change", renderStackup);
  ["ipcWidth", "ipcLen", "ipcCu", "ipcLayer", "ipcDt", "ipcLoad"].forEach((id) => {
    el(id).addEventListener("input", renderIpc);
    el(id).addEventListener("change", renderIpc);
  });
  renderStackup();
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

    el("ruleStatus").className = "notice ok";
    el("ruleStatus").textContent = "已扫描 " + cls.totalNets + " 个命名网络，自动识别 " + plannedRuleItems.length + " 组可灌入规则；请勾选后点击「灌入选中规则到 PCB」。";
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

    let pads = [];
    try {
      if (EDA.pcb_PrimitivePad && typeof EDA.pcb_PrimitivePad.getAll === "function") {
        pads = (await EDA.pcb_PrimitivePad.getAll()) || [];
      }
    } catch (_e) {}
    const smdPads = pads.map((p) => ({
      x: Number(safeGet(p, "getState_X", "x", NaN)),
      y: Number(safeGet(p, "getState_Y", "y", NaN)),
      layer: Number(safeGet(p, "getState_Layer", "layer", 0)),
    })).filter((p) => Number.isFinite(p.x) && (p.layer === 1 || p.layer === 2));

    try {
      const vias = (await EDA.pcb_PrimitiveVia.getAll()) || [];
      viaCount = vias.length;
      for (const v of vias) {
        const pid = safeGet(v, "getState_PrimitiveId", "primitiveId", "");
        const holeMil = Number(safeGet(v, "getState_HoleDiameter", "holeDiameter", 0));
        const diamMil = Number(safeGet(v, "getState_Diameter", "diameter", 0));
        const net = String(safeGet(v, "getState_Net", "net", "-") || "-");
        const vx = Number(safeGet(v, "getState_X", "x", NaN));
        const vy = Number(safeGet(v, "getState_Y", "y", NaN));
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
        if (Number.isFinite(vx) && smdPads.length) {
          for (const sp of smdPads) {
            const dx = vx - sp.x;
            const dy = vy - sp.y;
            if (dx * dx + dy * dy < 100) {
              viaInPadCount += 1;
              if (viaInPadCount <= 20) {
                findings.push({
                  sev: "WARN",
                  rule: "JLC_VIA_IN_PAD",
                  target: "Via (" + net + ")",
                  msg: "过孔坐标 (" + vx.toFixed(0) + "," + vy.toFixed(0) + ") 紧贴/落入 SMD 焊盘中心，建议保留 >= 7.5 mil 阻焊堤防回流偷锡或树脂塞孔加价。",
                  pid,
                });
              }
              break;
            }
          }
        }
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
        lbl: "工艺红线 Error",
        val: String(errCnt),
        sub: warnCnt + " 项 Warning / " + viaInPadCount + " 处近盘孔",
        cls: errCnt ? "err" : (warnCnt ? "warn" : "pass"),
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

    const obstacles = { pads: [], vias: [], lines: [], keepouts: [] };
    try {
      const pads = (await EDA.pcb_PrimitivePad.getAll()) || [];
      for (const p of pads) {
        const x = Number(safeGet(p, "getState_X", "x", NaN));
        const y = Number(safeGet(p, "getState_Y", "y", NaN));
        if (Number.isFinite(x) && Number.isFinite(y)) obstacles.pads.push({ x, y, r: 22 });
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

    const plan = Core.planGndStitchVias(bbox, obstacles, {
      pitchMil: Number(el("stPitch").value) || 250,
      edgeInsetMil: Number(el("stInset").value) || 75,
      clearanceMil: Number(el("stClear").value) || 18,
      includeInterior: el("stIncludeInterior").checked,
      interiorPitchMil: Number(el("stIntPitch").value) || 280,
      viaDiamMil: 24.2,
      viaHoleMil: 12.1,
    });
    plannedStitchVias = plan.vias;
    el("btnApplyStitch").disabled = plannedStitchVias.length === 0;
    el("stitchStatus").className = plannedStitchVias.length ? "notice ok" : "notice warn";
    el("stitchStatus").textContent = "预览完成（板框 " + bbox.widthMm.toFixed(1) + "×" + bbox.heightMm.toFixed(1) + "mm）：计划生成 " +
      plannedStitchVias.length + " 颗免费 24.2/12.1 mil 地孔（板边围栏 " + plan.perimeterCount + " + 内区交错 " + plan.interiorCount + "）。";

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
          pid: safeGet(s, "getState_PrimitiveId", "primitiveId", ""),
          text: String(safeGet(s, "getState_Text", "text", "") || ""),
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
            pid: safeGet(a, "getState_PrimitiveId", "primitiveId", ""),
            text: String(safeGet(a, "getState_Value", "value", "") || safeGet(a, "getState_Key", "key", "") || ""),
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
    // Attach source for modify dispatch
    const srcByPid = new Map(items.map((x) => [x.pid, x.source]));
    issues.forEach((is) => { is.source = srcByPid.get(is.pid) || "string"; });
    lastSilkIssues = issues;

    const upsideDown = issues.filter((i) => i.kind === "UPSIDE_DOWN");
    el("btnFixSilk").disabled = upsideDown.length === 0;
    el("silkStatus").className = issues.length ? "notice warn" : "notice ok";
    el("silkStatus").textContent = "已扫描 " + items.length + " 条顶/底层丝印：发现 " + upsideDown.length + " 处倒置、" + (issues.length - upsideDown.length) + " 处字高/线宽偏小。";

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
    const upsideDown = lastSilkIssues.filter((i) => i.kind === "UPSIDE_DOWN");
    let fixed = 0;
    for (const it of upsideDown) {
      try {
        if (it.source === "attr" && EDA.pcb_PrimitiveAttribute && typeof EDA.pcb_PrimitiveAttribute.modify === "function") {
          const ok = await EDA.pcb_PrimitiveAttribute.modify(it.pid, { rotation: it.suggestedRot });
          if (ok !== false) fixed += 1;
        } else if (EDA.pcb_PrimitiveString && typeof EDA.pcb_PrimitiveString.modify === "function") {
          const ok = await EDA.pcb_PrimitiveString.modify(it.pid, { rotation: it.suggestedRot });
          if (ok !== false) fixed += 1;
        }
      } catch (_e) {}
    }
    el("silkStatus").className = "notice ok";
    el("silkStatus").textContent = "已一键扶正 " + fixed + "/" + upsideDown.length + " 条倒置丝印（支持 Ctrl+Z 撤销）。";
    toast("已扶正 " + fixed + " 条倒置丝印");
  });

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
    const lines = ["# EasyEDA Pro Board Snapshot (AgentEDA-Flow Companion v3.8.0)"];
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
})();
