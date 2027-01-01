/**
 * agent-eda-flow · Zero-CDN Interactive Multi-Layer PCB Trace Inspector
 * Renders 100% of real parsed tracks, vias, pads, solid FILLs, pours,
 * component bodies, and silkscreen from docs/assets/pcb_viewer/<board>.json.
 */
(function () {
  "use strict";

  const BOARD_CATALOG = [
    { id: "titanedge", label: "TitanEdge-S31 6L", layers: 6, tracks: 3276, status: "verified", url: "assets/pcb_viewer/titanedge.json" },
    { id: "esp32p4", label: "ESP32-P4+C6 6L", layers: 6, tracks: 2957, status: "verified", url: "assets/pcb_viewer/esp32p4.json" },
    { id: "pocketedge", label: "PocketEdge-S3 6L", layers: 6, tracks: 678, status: "verified", url: "assets/pcb_viewer/pocketedge.json" },
    { id: "minipsu", label: "MiniPSU-PD65 4L", layers: 4, tracks: 507, status: "verified", url: "assets/pcb_viewer/minipsu.json" },
    { id: "taishanpi", label: "RK3588 泰山派 12L", labelEn: "TaishanPi RK3588 12L", layers: 12, tracks: 20111, status: "wip", url: "assets/pcb_viewer/taishanpi.json" },
  ];

  const I18N = {
    zh: {
      loading: "正在载入真实 PCB 铜层与全部走线…",
      loadErr: "载入板卡数据失败，请重试。",
      retry: "重试",
      fit: "复位视图",
      flip: "翻面",
      xray: "X 光透视",
      modeLayers: "分铜层配色",
      modeCandis: "Candis 原色",
      replay: "回放布线",
      pause: "暂停",
      clearSel: "清除高亮",
      fullscreen: "全屏",
      exitFullscreen: "退出全屏",
      tabLayers: "图层叠层",
      tabNets: "网络探针",
      tabComps: "器件定位",
      presets: "快速图层",
      presetAll: "全层",
      presetSig: "仅信号层",
      presetTop: "仅顶层 L1",
      presetBot: "仅底层 Bot",
      presetInner: "仅内层",
      solo: "独显",
      displayOpts: "显示要素",
      optTracks: "走线 (Tracks)",
      optVias: "过孔 (Vias)",
      optPads: "焊盘 (Pads)",
      optFills: "功率铜块 (FILL)",
      optPours: "铺铜轮廓 (Pour)",
      optBodies: "器件外框",
      optRefdes: "位号标签",
      optSilk: "功能丝印",
      catTitle: "一键高亮关键网类",
      catAll: "全部",
      catDiff: "高速差分",
      catRf: "50Ω RF",
      catPower: "电源主干",
      catClk: "时钟/晶振",
      catGnd: "GND 地网",
      searchNet: "搜索网络名（如 USB / RF / CAN / DDR / 3V3）",
      searchComp: "搜索器件位号、型号或 LCSC 编号（如 U1 / ESP32）",
      noResults: "无匹配项",
      netCardTitle: "当前高亮网络",
      netLen: "实走铜长",
      netSegs: "走线段数",
      netVias: "过孔数量",
      netWidth: "线宽范围",
      netLayers: "穿过铜层",
      netComps: "连接器件",
      compCardTitle: "当前定位器件",
      compNets: "关联网络（点击高亮）",
      hint: "滚轮缩放 · 拖拽平移 · 点击任意走线/焊盘/过孔高亮整网",
      wipBadge: "压测进行中",
      verifiedBadge: "真机闭环",
      tracksUnit: "段线",
      viasUnit: "孔",
      zoomLbl: "缩放",
      sideTop: "顶视 TOP",
      sideBot: "底视 BOT",
      catActive: "当前网类高亮",
      netsCount: "条网络",
      segsLabel: "段",
      layerLbl: "层",
      widthLbl: "宽",
      hoverHint: "移动光标到任意走线、过孔或器件查看实时参数",
      noNetsForComp: "无已命名网络",
      copyLink: "分享链接",
      copied: "已复制",
    },
    en: {
      loading: "Loading real PCB copper layers & all traces…",
      loadErr: "Failed to load board geometry. Please retry.",
      retry: "Retry",
      fit: "Fit",
      flip: "Flip",
      xray: "X-Ray",
      modeLayers: "Layer Colors",
      modeCandis: "Candis Native",
      replay: "Replay Route",
      pause: "Pause",
      clearSel: "Clear",
      fullscreen: "Fullscreen",
      exitFullscreen: "Exit Full",
      tabLayers: "Layers",
      tabNets: "Net Probe",
      tabComps: "Parts",
      presets: "Quick Layers",
      presetAll: "All",
      presetSig: "Signal Only",
      presetTop: "Top L1",
      presetBot: "Bottom",
      presetInner: "Inner",
      solo: "Solo",
      displayOpts: "Visibility",
      optTracks: "Tracks",
      optVias: "Vias",
      optPads: "Pads",
      optFills: "Power FILL",
      optPours: "Pour Outlines",
      optBodies: "Part Bodies",
      optRefdes: "RefDes",
      optSilk: "Silkscreen",
      catTitle: "Quick Net Category Highlight",
      catAll: "All",
      catDiff: "HS Diff",
      catRf: "50Ω RF",
      catPower: "Power",
      catClk: "Clock/XTAL",
      catGnd: "GND",
      searchNet: "Filter nets (e.g. USB / RF / CAN / DDR / 3V3)",
      searchComp: "Search refdes, MPN, or LCSC (e.g. U1 / ESP32)",
      noResults: "No matches",
      netCardTitle: "Selected Net",
      netLen: "Copper Length",
      netSegs: "Segments",
      netVias: "Vias",
      netWidth: "Width Range",
      netLayers: "Layers",
      netComps: "Connected Parts",
      compCardTitle: "Selected Part",
      compNets: "Connected Nets (click to highlight)",
      hint: "Scroll to zoom · Drag to pan · Click any trace/pad/via to trace its net",
      wipBadge: "WIP Stress",
      verifiedBadge: "Closed",
      tracksUnit: "tracks",
      viasUnit: "vias",
      zoomLbl: "Zoom",
      sideTop: "TOP View",
      sideBot: "BOT View",
      catActive: "Category Highlight",
      netsCount: "nets",
      segsLabel: "seg",
      layerLbl: "L",
      widthLbl: "W",
      hoverHint: "Hover any trace, via, or component for live coordinates",
      noNetsForComp: "No named nets",
      copyLink: "Share",
      copied: "Copied",
    },
  };

  const GRID_N = 64;
  const MIL_TO_MM = 0.0254;
  const BASE_COLORS = {
    diff: "#22FF88",
    rf: "#FFE047",
    power: "#FB923C",
    clk: "#C084FC",
    gnd: "#94A3B8",
  };

  const state = {
    lang: "zh",
    boardId: "titanedge",
    data: null,
    index: null,
    cache: new Map(),
    loading: false,
    error: null,
    sideTab: "layers",
    colorMode: "layers",
    xray: false,
    flipped: false,
    visibleLayers: new Set(),
    showTracks: true,
    showVias: true,
    showPads: true,
    showFills: true,
    showPours: true,
    showBodies: true,
    showRefdes: true,
    showSilk: true,
    selectedNet: -1,
    selectedComp: -1,
    activeCategory: null,
    netQuery: "",
    compQuery: "",
    hoverInfo: null,
    cursorWorld: null,
    // Camera: world coords (mil, Y-up) at canvas center + pixels per mil
    cx: 0,
    cy: 0,
    scale: 0.3,
    fitScale: 0.3,
    // Drag / touch
    dragging: false,
    dragMoved: false,
    lastPx: 0,
    lastPy: 0,
    pinchDist: 0,
    // Animation
    animCam: null,
    // Routing replay
    replayActive: false,
    replayProgress: 1.0,
    replayLastTs: 0,
    replayRaf: 0,
    renderRaf: 0,
    initialNetParam: null,
    initialLayerParam: null,
  };

  let els = {};

  function t(key) {
    const dict = I18N[state.lang] || I18N.zh;
    return dict[key] !== undefined ? dict[key] : key;
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function buildSpatialIndex(data) {
    const [bx0, by0, bx1, by1] = data.bbox;
    const bw = Math.max(1, bx1 - bx0);
    const bh = Math.max(1, by1 - by0);
    const cellW = bw / GRID_N;
    const cellH = bh / GRID_N;

    const trackBuckets = Array.from({ length: GRID_N * GRID_N }, () => []);
    const viaBuckets = Array.from({ length: GRID_N * GRID_N }, () => []);
    const padBuckets = Array.from({ length: GRID_N * GRID_N }, () => []);

    const clampG = (v) => clamp(Math.floor(v), 0, GRID_N - 1);

    const netStats = data.nets.map(() => ({
      lenMil: 0,
      segs: 0,
      vias: 0,
      minW: Infinity,
      maxW: 0,
      layers: new Set(),
      comps: new Set(),
      bbox: [Infinity, Infinity, -Infinity, -Infinity],
    }));

    const compNets = data.c.map(() => new Set());
    const layerMap = new Map();
    data.layers.forEach((l) => layerMap.set(l.id, l));

    const layerOrder = new Map();
    // Draw order: inner layers bottom-to-top, then Bot (2), then Top (1)
    let ord = 0;
    for (let i = data.layers.length - 1; i >= 0; i -= 1) {
      const lid = data.layers[i].id;
      if (lid !== 1 && lid !== 2) layerOrder.set(lid, ord++);
    }
    layerOrder.set(2, ord++);
    layerOrder.set(1, ord++);

    // Index tracks & compute net stats
    const catSets = {};
    Object.keys(data.ng || {}).forEach((k) => {
      catSets[k] = new Set(data.ng[k]);
    });

    for (let i = 0; i < data.t.length; i += 1) {
      const tr = data.t[i];
      const [lid, x1, y1, x2, y2, w, ni] = tr;
      const gx0 = clampG((Math.min(x1, x2) - w - bx0) / cellW);
      const gx1 = clampG((Math.max(x1, x2) + w - bx0) / cellW);
      const gy0 = clampG((Math.min(y1, y2) - w - by0) / cellH);
      const gy1 = clampG((Math.max(y1, y2) + w - by0) / cellH);
      for (let gy = gy0; gy <= gy1; gy += 1) {
        const row = gy * GRID_N;
        for (let gx = gx0; gx <= gx1; gx += 1) {
          trackBuckets[row + gx].push(i);
        }
      }
      if (ni >= 0 && netStats[ni]) {
        const ns = netStats[ni];
        ns.segs += 1;
        ns.lenMil += Math.hypot(x2 - x1, y2 - y1);
        if (w < ns.minW) ns.minW = w;
        if (w > ns.maxW) ns.maxW = w;
        ns.layers.add(lid);
        ns.bbox[0] = Math.min(ns.bbox[0], x1, x2);
        ns.bbox[1] = Math.min(ns.bbox[1], y1, y2);
        ns.bbox[2] = Math.max(ns.bbox[2], x1, x2);
        ns.bbox[3] = Math.max(ns.bbox[3], y1, y2);
      }
    }

    // Index vias
    for (let i = 0; i < data.v.length; i += 1) {
      const [vx, vy, vd, , ni] = data.v[i];
      const r = vd * 0.6;
      const gx0 = clampG((vx - r - bx0) / cellW);
      const gx1 = clampG((vx + r - bx0) / cellW);
      const gy0 = clampG((vy - r - by0) / cellH);
      const gy1 = clampG((vy + r - by0) / cellH);
      for (let gy = gy0; gy <= gy1; gy += 1) {
        const row = gy * GRID_N;
        for (let gx = gx0; gx <= gx1; gx += 1) {
          viaBuckets[row + gx].push(i);
        }
      }
      if (ni >= 0 && netStats[ni]) {
        const ns = netStats[ni];
        ns.vias += 1;
        ns.bbox[0] = Math.min(ns.bbox[0], vx);
        ns.bbox[1] = Math.min(ns.bbox[1], vy);
        ns.bbox[2] = Math.max(ns.bbox[2], vx);
        ns.bbox[3] = Math.max(ns.bbox[3], vy);
      }
    }

    // Index pads & link comps <-> nets
    for (let i = 0; i < data.p.length; i += 1) {
      const pd = data.p[i];
      const [, px, py, pw, ph, , , , ni, ci] = pd;
      const r = Math.max(pw, ph) * 0.6;
      const gx0 = clampG((px - r - bx0) / cellW);
      const gx1 = clampG((px + r - bx0) / cellW);
      const gy0 = clampG((py - r - by0) / cellH);
      const gy1 = clampG((py + r - by0) / cellH);
      for (let gy = gy0; gy <= gy1; gy += 1) {
        const row = gy * GRID_N;
        for (let gx = gx0; gx <= gx1; gx += 1) {
          padBuckets[row + gx].push(i);
        }
      }
      if (ni >= 0 && netStats[ni]) {
        const ns = netStats[ni];
        if (ci >= 0 && data.c[ci]) {
          ns.comps.add(ci);
          compNets[ci].add(ni);
        }
        ns.bbox[0] = Math.min(ns.bbox[0], px);
        ns.bbox[1] = Math.min(ns.bbox[1], py);
        ns.bbox[2] = Math.max(ns.bbox[2], px);
        ns.bbox[3] = Math.max(ns.bbox[3], py);
      }
    }

    // Precompute deterministic replay order (indices into data.t):
    // 0: power, 1: rf, 2: diff, 3: clk, 4: top, 5: inner, 6: bot
    const replayOrder = Array.from({ length: data.t.length }, (_, i) => i);
    const rankOf = (ti) => {
      const tr = data.t[ti];
      const lid = tr[0];
      const ni = tr[6];
      if (catSets.power && catSets.power.has(ni)) return 0;
      if (catSets.rf && catSets.rf.has(ni)) return 1;
      if (catSets.diff && catSets.diff.has(ni)) return 2;
      if (catSets.clk && catSets.clk.has(ni)) return 3;
      if (lid === 1) return 4;
      if (lid === 2) return 6;
      return 5;
    };
    replayOrder.sort((a, b) => rankOf(a) - rankOf(b) || a - b);

    // Pre-sort tracks by layer draw order
    const tracksByLayer = new Map();
    data.layers.forEach((l) => tracksByLayer.set(l.id, []));
    for (let i = 0; i < data.t.length; i += 1) {
      const lid = data.t[i][0];
      if (!tracksByLayer.has(lid)) tracksByLayer.set(lid, []);
      tracksByLayer.get(lid).push(i);
    }

    return {
      bx0,
      by0,
      bw,
      bh,
      cellW,
      cellH,
      trackBuckets,
      viaBuckets,
      padBuckets,
      netStats,
      compNets,
      layerMap,
      layerOrder,
      catSets,
      replayOrder,
      tracksByLayer,
      drawLayersOrdered: [...data.layers].sort(
        (a, b) => (layerOrder.get(a.id) || 0) - (layerOrder.get(b.id) || 0)
      ),
    };
  }

  function screenToWorld(sx, sy, w, h) {
    const dx = (sx - w / 2) / state.scale;
    const dy = (sy - h / 2) / state.scale;
    const wx = state.flipped ? state.cx - dx : state.cx + dx;
    const wy = state.cy - dy;
    return [wx, wy];
  }

  function worldToScreen(wx, wy, w, h) {
    const dx = state.flipped ? state.cx - wx : wx - state.cx;
    const dy = state.cy - wy;
    return [w / 2 + dx * state.scale, h / 2 + dy * state.scale];
  }

  function applyWorldTransform(ctx, w, h) {
    ctx.translate(w / 2, h / 2);
    ctx.scale(state.flipped ? -state.scale : state.scale, -state.scale);
    ctx.translate(-state.cx, -state.cy);
  }

  function fitToBoard() {
    if (!state.data || !els.canvas) return;
    const rect = els.canvas.getBoundingClientRect();
    const w = Math.max(200, rect.width);
    const h = Math.max(200, rect.height);
    const [bx0, by0, bx1, by1] = state.data.bbox;
    const bw = Math.max(10, bx1 - bx0);
    const bh = Math.max(10, by1 - by0);
    const pad = 0.88;
    state.scale = Math.min((w * pad) / bw, (h * pad) / bh);
    state.fitScale = state.scale;
    state.cx = (bx0 + bx1) / 2;
    state.cy = (by0 + by1) / 2;
    state.animCam = null;
    scheduleRender();
  }

  function flyToBox(bbox) {
    if (!bbox || !isFinite(bbox[0]) || !els.canvas) return;
    const rect = els.canvas.getBoundingClientRect();
    const w = Math.max(200, rect.width);
    const h = Math.max(200, rect.height);
    const x0 = bbox[0];
    const y0 = bbox[1];
    const x1 = bbox[2];
    const y1 = bbox[3];
    const bw = Math.max(180, x1 - x0);
    const bh = Math.max(180, y1 - y0);
    const targetScale = clamp(Math.min((w * 0.62) / bw, (h * 0.62) / bh), state.fitScale * 0.9, state.fitScale * 18);
    state.animCam = {
      sx: state.cx,
      sy: state.cy,
      ss: state.scale,
      tx: (x0 + x1) / 2,
      ty: (y0 + y1) / 2,
      ts: targetScale,
      start: performance.now(),
      dur: 380,
    };
    scheduleRender();
  }

  function netMatchesFocus(ni) {
    if (state.selectedNet >= 0) return ni === state.selectedNet;
    if (state.activeCategory && state.index) {
      const set = state.index.catSets[state.activeCategory];
      return set ? set.has(ni) : false;
    }
    return false;
  }

  function hasFocus() {
    return state.selectedNet >= 0 || Boolean(state.activeCategory);
  }

  function getTrackColor(lid, ni) {
    if (state.colorMode === "candis") {
      const sc = state.data.nc && state.data.nc[String(ni)];
      if (sc) return sc;
      if (lid === 1) return "#E04040";
      if (lid === 2) return "#3B82F6";
      const lobj = state.index.layerMap.get(lid);
      return lobj ? lobj.color : "#94A3B8";
    }
    const lobj = state.index.layerMap.get(lid);
    return lobj ? lobj.color : "#94A3B8";
  }

  function tracePolyPath(ctx, pts) {
    if (!pts || pts.length < 3) return;
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (let i = 1; i < pts.length; i += 1) {
      ctx.lineTo(pts[i][0], pts[i][1]);
    }
    ctx.closePath();
  }

  function scheduleRender() {
    if (state.renderRaf) return;
    state.renderRaf = requestAnimationFrame(() => {
      state.renderRaf = 0;
      renderFrame();
    });
  }

  function renderFrame() {
    const canvas = els.canvas;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(100, Math.round(rect.width));
    const h = Math.max(100, Math.round(rect.height));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== w * dpr || canvas.height !== h * dpr) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
    }

    // Handle camera animation
    if (state.animCam) {
      const now = performance.now();
      const k = clamp((now - state.animCam.start) / state.animCam.dur, 0, 1);
      const ease = 1 - Math.pow(1 - k, 3);
      state.cx = state.animCam.sx + (state.animCam.tx - state.animCam.sx) * ease;
      state.cy = state.animCam.sy + (state.animCam.ty - state.animCam.sy) * ease;
      state.scale = state.animCam.ss + (state.animCam.ts - state.animCam.ss) * ease;
      if (k >= 1) state.animCam = null;
      else scheduleRender();
    }

    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // Background stage
    ctx.fillStyle = state.xray ? "#06080C" : "#0B0F14";
    ctx.fillRect(0, 0, w, h);

    const data = state.data;
    const idx = state.index;
    if (!data || !idx) return;

    const minPxW = 1 / Math.max(state.scale, 0.001);
    const focusOn = hasFocus();
    const maxReplayTracks =
      state.replayProgress >= 0.999
        ? data.t.length
        : Math.floor(data.t.length * state.replayProgress);
    const replaySet =
      maxReplayTracks < data.t.length
        ? new Set(idx.replayOrder.slice(0, maxReplayTracks))
        : null;

    ctx.save();
    applyWorldTransform(ctx, w, h);

    // 1. Board Substrate
    const [bx0, by0, bx1, by1] = data.bbox;
    if (data.outline && data.outline.length >= 3) {
      tracePolyPath(ctx, data.outline);
      if (data.cutouts && data.cutouts.length) {
        data.cutouts.forEach((poly) => {
          if (poly.length < 3) return;
          ctx.moveTo(poly[0][0], poly[0][1]);
          for (let i = 1; i < poly.length; i += 1) ctx.lineTo(poly[i][0], poly[i][1]);
          ctx.closePath();
        });
      }
      ctx.fillStyle = state.xray
        ? "#0C1017"
        : state.colorMode === "candis"
        ? "#0B1D36"
        : "#0D1A15";
      ctx.fill("evenodd");
      ctx.lineWidth = Math.max(2, minPxW * 1.3);
      ctx.strokeStyle = state.xray ? "#334155" : "#2D6A4F";
      tracePolyPath(ctx, data.outline);
      ctx.stroke();
    } else {
      ctx.fillStyle = state.xray ? "#0C1017" : "#0D1A15";
      ctx.fillRect(bx0, by0, bx1 - bx0, by1 - by0);
      ctx.lineWidth = Math.max(2, minPxW * 1.3);
      ctx.strokeStyle = "#2D6A4F";
      ctx.strokeRect(bx0, by0, bx1 - bx0, by1 - by0);
    }

    // Cutout rings
    if (data.cutouts && data.cutouts.length) {
      ctx.lineWidth = Math.max(1.5, minPxW * 1.0);
      ctx.strokeStyle = "#D4A359";
      data.cutouts.forEach((poly) => {
        tracePolyPath(ctx, poly);
        ctx.fillStyle = "#06080C";
        ctx.fill();
        ctx.stroke();
      });
    }

    // 2. Subtle engineering grid on zoom
    if (state.scale > 0.42) {
      const step = state.scale > 1.8 ? 50 : 100;
      ctx.beginPath();
      const gx0 = Math.floor(bx0 / step) * step;
      const gy0 = Math.floor(by0 / step) * step;
      for (let x = gx0; x <= bx1; x += step) {
        ctx.moveTo(x, by0);
        ctx.lineTo(x, by1);
      }
      for (let y = gy0; y <= by1; y += step) {
        ctx.moveTo(bx0, y);
        ctx.lineTo(bx1, y);
      }
      ctx.strokeStyle = "rgba(148,163,184,0.08)";
      ctx.lineWidth = minPxW * 0.8;
      ctx.stroke();
    }

    // 3. Pours (subtle translucent + outline)
    if (state.showPours && data.pr && data.pr.length) {
      for (let i = 0; i < data.pr.length; i += 1) {
        const [lid, ni, pts] = data.pr[i];
        if (!state.visibleLayers.has(lid)) continue;
        const lobj = idx.layerMap.get(lid);
        const col = lobj ? lobj.color : "#64748B";
        const isHit = focusOn && netMatchesFocus(ni);
        tracePolyPath(ctx, pts);
        if (state.colorMode === "candis" && (lid === 1 || lid === 2)) {
          ctx.globalAlpha = focusOn ? (isHit ? 0.24 : 0.04) : state.xray ? 0.04 : 0.14;
          ctx.fillStyle = lid === 1 ? "#CC2222" : "#2563EB";
        } else {
          ctx.globalAlpha = focusOn ? (isHit ? 0.20 : 0.025) : state.xray ? 0.03 : 0.055;
          ctx.fillStyle = col;
        }
        ctx.fill();
        ctx.globalAlpha = focusOn ? (isHit ? 0.85 : 0.09) : 0.35;
        ctx.strokeStyle = isHit ? "#FFFFFF" : col;
        ctx.lineWidth = Math.max(1.5, minPxW * (isHit ? 1.5 : 0.8));
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    // 4. Solid Power FILL blocks
    if (state.showFills && data.f && data.f.length) {
      for (let i = 0; i < data.f.length; i += 1) {
        const [lid, ni, pts] = data.f[i];
        if (!state.visibleLayers.has(lid)) continue;
        const col = getTrackColor(lid, ni);
        const isHit = focusOn && netMatchesFocus(ni);
        tracePolyPath(ctx, pts);
        ctx.globalAlpha = focusOn ? (isHit ? 0.72 : 0.08) : state.xray ? 0.22 : 0.34;
        ctx.fillStyle = isHit ? "#FFFFFF" : col;
        ctx.fill();
        ctx.globalAlpha = focusOn ? (isHit ? 0.95 : 0.14) : 0.7;
        ctx.strokeStyle = isHit ? "#FFFFFF" : col;
        ctx.lineWidth = Math.max(1.5, minPxW * (isHit ? 1.6 : 0.9));
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    // 5. ALL Tracks (batch by layer + color for blazing 60fps even on 20k tracks!)
    const highlightTracks = [];
    if (state.showTracks) {
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      const minTrackWorld = Math.max(0.8, minPxW * (state.scale < 0.22 ? 1.05 : 1.15));

      for (const layerObj of idx.drawLayersOrdered) {
        const lid = layerObj.id;
        if (!state.visibleLayers.has(lid)) continue;
        const idList = idx.tracksByLayer.get(lid);
        if (!idList || !idList.length) continue;

        // Group by color+width-bucket to minimize canvas stroke calls
        const groups = new Map();
        for (let k = 0; k < idList.length; k += 1) {
          const ti = idList[k];
          if (replaySet && !replaySet.has(ti)) continue;
          const tr = data.t[ti];
          const ni = tr[6];
          if (focusOn && netMatchesFocus(ni)) {
            highlightTracks.push(tr);
            continue;
          }
          const col = getTrackColor(lid, ni);
          const rw = Math.max(tr[5], minTrackWorld);
          const wb = Math.round(rw * 2) / 2;
          const key = col + "|" + wb;
          let arr = groups.get(key);
          if (!arr) {
            arr = { col, w: wb, segs: [] };
            groups.set(key, arr);
          }
          arr.segs.push(tr);
        }

        ctx.globalAlpha = focusOn ? 0.11 : state.xray ? 0.78 : 0.92;
        groups.forEach((g) => {
          ctx.beginPath();
          for (let j = 0; j < g.segs.length; j += 1) {
            const s = g.segs[j];
            ctx.moveTo(s[1], s[2]);
            ctx.lineTo(s[3], s[4]);
          }
          ctx.strokeStyle = g.col;
          ctx.lineWidth = g.w;
          ctx.stroke();
        });
      }
      ctx.globalAlpha = 1;
    }

    // 6. Pads
    if (state.showPads && data.p && data.p.length) {
      for (let i = 0; i < data.p.length; i += 1) {
        const [lid, px, py, pw, ph, rot, shape, holeD, ni, ci] = data.p[i];
        if (lid !== 12 && !state.visibleLayers.has(lid)) continue;
        const isNetHit = focusOn && netMatchesFocus(ni);
        const isCompHit = state.selectedComp >= 0 && ci === state.selectedComp;
        const dim = focusOn && !isNetHit && !isCompHit;

        ctx.save();
        ctx.translate(px, py);
        if (rot) ctx.rotate((rot * Math.PI) / 180);
        ctx.globalAlpha = dim ? 0.16 : 0.95;
        ctx.fillStyle = isNetHit
          ? "#FFF7AA"
          : isCompHit
          ? "#6EE7B7"
          : lid === 12
          ? "#D6A854"
          : lid === 1
          ? "#D9B05F"
          : "#689CE8";
        if (shape === 1) {
          ctx.beginPath();
          ctx.ellipse(0, 0, pw / 2, ph / 2, 0, 0, Math.PI * 2);
          ctx.fill();
        } else {
          ctx.fillRect(-pw / 2, -ph / 2, pw, ph);
        }
        if (holeD > 0) {
          ctx.fillStyle = "#080B10";
          ctx.beginPath();
          ctx.arc(0, 0, holeD / 2, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }
      ctx.globalAlpha = 1;
    }

    // 7. Vias
    const highlightVias = [];
    if (state.showVias && data.v && data.v.length) {
      const showViaRatio = state.replayProgress >= 0.999 ? 1 : clamp((state.replayProgress - 0.12) / 0.88, 0, 1);
      const vMax = Math.floor(data.v.length * showViaRatio);
      // Batch normal vias
      ctx.globalAlpha = focusOn ? 0.14 : 0.92;
      ctx.fillStyle = "#B8C4D4";
      ctx.beginPath();
      for (let i = 0; i < vMax; i += 1) {
        const v = data.v[i];
        if (focusOn && netMatchesFocus(v[4])) {
          highlightVias.push(v);
          continue;
        }
        const r = Math.max(v[2] / 2, minPxW * 1.4);
        ctx.moveTo(v[0] + r, v[1]);
        ctx.arc(v[0], v[1], r, 0, Math.PI * 2);
      }
      ctx.fill();

      // Drill holes when visible
      if (state.scale > 0.16) {
        ctx.fillStyle = "#070A0F";
        ctx.beginPath();
        for (let i = 0; i < vMax; i += 1) {
          const v = data.v[i];
          if (focusOn && netMatchesFocus(v[4])) continue;
          const r = v[3] / 2;
          if (r * state.scale < 0.7) continue;
          ctx.moveTo(v[0] + r, v[1]);
          ctx.arc(v[0], v[1], r, 0, Math.PI * 2);
        }
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    }

    // 8. Highlighted Tracks & Vias TOP PASS (razor-sharp visibility!)
    if (highlightTracks.length) {
      const hMinW = Math.max(2.0, minPxW * 2.2);
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      // Subtle dark halo for contrast
      ctx.beginPath();
      for (let i = 0; i < highlightTracks.length; i += 1) {
        const tr = highlightTracks[i];
        ctx.moveTo(tr[1], tr[2]);
        ctx.lineTo(tr[3], tr[4]);
      }
      ctx.strokeStyle = "rgba(0,0,0,0.65)";
      ctx.lineWidth = Math.max(5.5, hMinW + minPxW * 2.5);
      ctx.stroke();

      // Color by category or pure bright layer/white
      if (state.selectedNet >= 0) {
        ctx.strokeStyle = "#FFFFFF";
        ctx.lineWidth = Math.max(3.5, hMinW + minPxW * 0.4);
        ctx.stroke();
        // Inner colored core per layer
        const perL = new Map();
        for (let i = 0; i < highlightTracks.length; i += 1) {
          const tr = highlightTracks[i];
          if (!perL.has(tr[0])) perL.set(tr[0], []);
          perL.get(tr[0]).push(tr);
        }
        perL.forEach((segs, lid) => {
          const lobj = idx.layerMap.get(lid);
          ctx.beginPath();
          for (let j = 0; j < segs.length; j += 1) {
            const tr = segs[j];
            ctx.moveTo(tr[1], tr[2]);
            ctx.lineTo(tr[3], tr[4]);
          }
          ctx.strokeStyle = lobj ? lobj.color : "#34D399";
          ctx.lineWidth = Math.max(2.2, hMinW * 0.72);
          ctx.stroke();
        });
      } else {
        const catCol = BASE_COLORS[state.activeCategory] || "#FFFFFF";
        ctx.strokeStyle = catCol;
        ctx.lineWidth = Math.max(2.8, hMinW);
        ctx.stroke();
      }
    }

    if (highlightVias.length) {
      const catCol =
        state.selectedNet >= 0
          ? "#FFFFFF"
          : BASE_COLORS[state.activeCategory] || "#FFFFFF";
      for (let i = 0; i < highlightVias.length; i += 1) {
        const v = highlightVias[i];
        const r = Math.max(v[2] / 2 + minPxW * 1.4, minPxW * 3.2);
        ctx.beginPath();
        ctx.arc(v[0], v[1], r, 0, Math.PI * 2);
        ctx.fillStyle = catCol;
        ctx.fill();
        ctx.lineWidth = minPxW * 1.2;
        ctx.strokeStyle = "#06080C";
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(v[0], v[1], Math.max(v[3] / 2, minPxW * 1.2), 0, Math.PI * 2);
        ctx.fillStyle = "#06080C";
        ctx.fill();
      }
    }

    // 9. Component body outlines
    if (state.showBodies && data.c && data.c.length) {
      for (let i = 0; i < data.c.length; i += 1) {
        const c = data.c[i];
        const lid = c[1];
        if (!state.visibleLayers.has(lid)) continue;
        const isSel = i === state.selectedComp;
        const isHov = state.hoverInfo && state.hoverInfo.type === "comp" && state.hoverInfo.index === i;
        const bx = c[4];
        const by = c[5];
        const bw = c[6] - c[4];
        const bh = c[7] - c[5];
        if (bw <= 0 || bh <= 0) continue;

        ctx.globalAlpha = isSel || isHov ? 1 : focusOn ? 0.16 : 0.5;
        ctx.strokeStyle = isSel
          ? "#34D399"
          : isHov
          ? "#FBBF24"
          : lid === 1
          ? "#E2E8F0"
          : "#38BDF8";
        ctx.lineWidth = Math.max(1.2, minPxW * (isSel || isHov ? 2.1 : 0.9));
        ctx.strokeRect(bx, by, bw, bh);
        if (isSel) {
          ctx.fillStyle = "rgba(52,211,153,0.12)";
          ctx.fillRect(bx, by, bw, bh);
        }
      }
      ctx.globalAlpha = 1;
    }

    ctx.restore();

    // 10. Screen-space crisp RefDes & standalone silkscreen (never upside-down!)
    if (state.showRefdes && data.c && data.c.length) {
      ctx.save();
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = '600 10px ui-monospace, "Cascadia Mono", Consolas, monospace';
      for (let i = 0; i < data.c.length; i += 1) {
        const c = data.c[i];
        const lid = c[1];
        if (!state.visibleLayers.has(lid)) continue;
        const isSel = i === state.selectedComp;
        const bwPx = (c[6] - c[4]) * state.scale;
        const bhPx = (c[7] - c[5]) * state.scale;
        if (!isSel && Math.max(bwPx, bhPx) < 34) continue;
        const [sx, sy] = worldToScreen(c[2], c[3], w, h);
        if (sx < -40 || sx > w + 40 || sy < -20 || sy > h + 20) continue;
        ctx.fillStyle = isSel ? "#6EE7B7" : lid === 1 ? "rgba(241,245,249,0.88)" : "rgba(125,211,252,0.88)";
        ctx.strokeStyle = "rgba(6,8,12,0.85)";
        ctx.lineWidth = 2.5;
        ctx.strokeText(c[0], sx, sy);
        ctx.fillText(c[0], sx, sy);
      }
      ctx.restore();
    }

    if (state.showSilk && state.scale > 0.28 && data.s && data.s.length) {
      const topOnlyVisible = state.visibleLayers.has(1) && !state.visibleLayers.has(2);
      const botOnlyVisible = state.visibleLayers.has(2) && !state.visibleLayers.has(1);
      ctx.save();
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      for (let i = 0; i < data.s.length; i += 1) {
        const s = data.s[i];
        const isTopSilk = s[0] === 3;
        const lid = isTopSilk ? 1 : 2;
        if (!state.visibleLayers.has(lid)) continue;
        // Show only active face silkscreen unless single-side soloed (prevents top/bot overlap)
        if (!topOnlyVisible && !botOnlyVisible) {
          if (state.flipped && isTopSilk) continue;
          if (!state.flipped && !isTopSilk) continue;
        }
        const [sx, sy] = worldToScreen(s[1], s[2], w, h);
        if (sx < -120 || sx > w + 120 || sy < -30 || sy > h + 30) continue;
        const fpx = clamp(s[4] * state.scale * 0.9, 9, 18);
        ctx.font = `700 ${fpx.toFixed(1)}px ui-monospace, "Cascadia Mono", Consolas, monospace`;
        ctx.fillStyle = isTopSilk ? "rgba(253,224,71,0.82)" : "rgba(134,239,172,0.82)";
        ctx.strokeStyle = "rgba(6,8,12,0.75)";
        ctx.lineWidth = 2;
        ctx.strokeText(s[3], sx, sy);
        ctx.fillText(s[3], sx, sy);
      }
      ctx.restore();
    }

    // Update live telemetry zoom pill
    if (els.telemetry) {
      updateTelemetryText();
    }
  }

  function distToSeg(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const l2 = dx * dx + dy * dy;
    if (l2 === 0) return Math.hypot(px - x1, py - y1);
    const k = clamp(((px - x1) * dx + (py - y1) * dy) / l2, 0, 1);
    return Math.hypot(px - (x1 + k * dx), py - (y1 + k * dy));
  }

  function hitTest(wx, wy) {
    const data = state.data;
    const idx = state.index;
    if (!data || !idx) return null;

    const tol = Math.max(8, 8 / Math.max(state.scale, 0.01));
    const gx = clamp(Math.floor((wx - idx.bx0) / idx.cellW), 0, GRID_N - 1);
    const gy = clamp(Math.floor((wy - idx.by0) / idx.cellH), 0, GRID_N - 1);

    const cells = [];
    for (let dy = -1; dy <= 1; dy += 1) {
      for (let dx = -1; dx <= 1; dx += 1) {
        const nx = gx + dx;
        const ny = gy + dy;
        if (nx >= 0 && nx < GRID_N && ny >= 0 && ny < GRID_N) {
          cells.push(ny * GRID_N + nx);
        }
      }
    }

    // 1. Vias (highest click priority)
    if (state.showVias) {
      let best = null;
      let bestD = Infinity;
      const seen = new Set();
      for (const ci of cells) {
        for (const vi of idx.viaBuckets[ci]) {
          if (seen.has(vi)) continue;
          seen.add(vi);
          const v = data.v[vi];
          const d = Math.hypot(wx - v[0], wy - v[1]);
          if (d <= Math.max(v[2] / 2, tol * 0.75) && d < bestD) {
            bestD = d;
            best = { type: "via", index: vi, netIdx: v[4] };
          }
        }
      }
      if (best) return best;
    }

    // 2. Tracks (visible layers, prefer Top over Bot over Inner)
    if (state.showTracks) {
      let best = null;
      let bestScore = Infinity;
      const seen = new Set();
      for (const ci of cells) {
        for (const ti of idx.trackBuckets[ci]) {
          if (seen.has(ti)) continue;
          seen.add(ti);
          const tr = data.t[ti];
          if (!state.visibleLayers.has(tr[0])) continue;
          const d = distToSeg(wx, wy, tr[1], tr[2], tr[3], tr[4]);
          const hitR = Math.max(tr[5] / 2 + 2, tol * 0.7);
          if (d <= hitR) {
            const lBias = tr[0] === 1 ? 0 : tr[0] === 2 ? 0.5 : 1.0;
            const sc = d + lBias;
            if (sc < bestScore) {
              bestScore = sc;
              best = { type: "track", index: ti, layerId: tr[0], width: tr[5], netIdx: tr[6] };
            }
          }
        }
      }
      if (best) return best;
    }

    // 3. Pads
    if (state.showPads) {
      const seen = new Set();
      for (const ci of cells) {
        for (const pi of idx.padBuckets[ci]) {
          if (seen.has(pi)) continue;
          seen.add(pi);
          const pd = data.p[pi];
          if (pd[0] !== 12 && !state.visibleLayers.has(pd[0])) continue;
          if (Math.abs(wx - pd[1]) <= pd[3] / 2 + 2 && Math.abs(wy - pd[2]) <= pd[4] / 2 + 2) {
            return { type: "pad", index: pi, layerId: pd[0], netIdx: pd[8], compIdx: pd[9] };
          }
        }
      }
    }

    // 4. Component body bbox (smallest containing box)
    let bestComp = null;
    let bestArea = Infinity;
    for (let i = 0; i < data.c.length; i += 1) {
      const c = data.c[i];
      if (!state.visibleLayers.has(c[1])) continue;
      if (wx >= c[4] && wx <= c[6] && wy >= c[5] && wy <= c[7]) {
        const area = (c[6] - c[4]) * (c[7] - c[5]);
        if (area < bestArea) {
          bestArea = area;
          bestComp = { type: "comp", index: i };
        }
      }
    }
    return bestComp;
  }

  function updateTelemetryText() {
    if (!els.telemetry || !state.data) return;
    const zoomPct = Math.round((state.scale / Math.max(state.fitScale, 0.001)) * 100);
    let coords = "--";
    if (state.cursorWorld) {
      const [wx, wy] = state.cursorWorld;
      coords = `X ${(wx * MIL_TO_MM).toFixed(2)} mm · Y ${(wy * MIL_TO_MM).toFixed(2)} mm (${Math.round(wx)}, ${Math.round(wy)} mil)`;
    }
    let hitTxt = t("hoverHint");
    const h = state.hoverInfo;
    if (h) {
      if (h.type === "track") {
        const lobj = state.index.layerMap.get(h.layerId);
        const net = h.netIdx >= 0 ? state.data.nets[h.netIdx] : "(unnet)";
        hitTxt = `${net} · ${lobj ? lobj.name : "L" + h.layerId} · ${t("widthLbl")} ${h.width} mil`;
      } else if (h.type === "via") {
        const net = h.netIdx >= 0 ? state.data.nets[h.netIdx] : "(unnet)";
        const v = state.data.v[h.index];
        hitTxt = `VIA ${net} · Ø${v[2]}/${v[3]} mil`;
      } else if (h.type === "pad") {
        const net = h.netIdx >= 0 ? state.data.nets[h.netIdx] : "(NC)";
        const c = state.data.c[h.compIdx];
        hitTxt = `PAD ${c ? c[0] : ""} · ${net}`;
      } else if (h.type === "comp") {
        const c = state.data.c[h.index];
        hitTxt = `${c[0]} · ${c[13] || c[12]}${c[14] ? " · " + c[14] : ""}`;
      }
    }
    els.telemetry.innerHTML =
      `<span class="pv-tel-main">${esc(hitTxt)}</span>` +
      `<span class="pv-tel-right mono num">${esc(coords)} · ${t("zoomLbl")} ${zoomPct}% · ${state.flipped ? t("sideBot") : t("sideTop")}</span>`;
  }

  function renderBoardStrip() {
    if (!els.boardStrip) return;
    els.boardStrip.innerHTML = BOARD_CATALOG.map((b) => {
      const label = state.lang === "en" && b.labelEn ? b.labelEn : b.label;
      const badge = b.status === "wip" ? t("wipBadge") : t("verifiedBadge");
      const active = b.id === state.boardId ? " active" : "";
      const bcls = b.status === "wip" ? "wip" : "ok";
      return (
        `<button type="button" class="pv-board-btn${active}" data-board="${esc(b.id)}">` +
        `<span class="pv-board-name">${esc(label)}</span>` +
        `<span class="pv-board-meta mono num">${b.layers}L · ${b.tracks.toLocaleString()} ${t("tracksUnit")} · <em class="pv-btag ${bcls}">${esc(badge)}</em></span>` +
        `</button>`
      );
    }).join("");
    els.boardStrip.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => loadBoard(btn.dataset.board);
    });
  }

  function renderToolbar() {
    if (!els.toolbar) return;
    const isReplaying = state.replayActive;
    els.toolbar.innerHTML =
      `<div class="pv-tb-group">` +
      `<button type="button" class="pv-tb-btn" data-act="zoom-in" title="Zoom In">+</button>` +
      `<button type="button" class="pv-tb-btn" data-act="zoom-out" title="Zoom Out">−</button>` +
      `<button type="button" class="pv-tb-btn" data-act="fit">${esc(t("fit"))}</button>` +
      `<button type="button" class="pv-tb-btn${state.flipped ? " active" : ""}" data-act="flip">${esc(t("flip"))} (R)</button>` +
      `<button type="button" class="pv-tb-btn${state.xray ? " active" : ""}" data-act="xray">${esc(t("xray"))}</button>` +
      `</div>` +
      `<div class="pv-tb-group">` +
      `<button type="button" class="pv-tb-btn${state.colorMode === "layers" ? " active" : ""}" data-act="mode-layers">${esc(t("modeLayers"))}</button>` +
      `<button type="button" class="pv-tb-btn${state.colorMode === "candis" ? " active" : ""}" data-act="mode-candis">${esc(t("modeCandis"))}</button>` +
      `<button type="button" class="pv-tb-btn pv-tb-accent${isReplaying ? " active" : ""}" data-act="replay">${isReplaying ? "❚❚ " + esc(t("pause")) : "▶ " + esc(t("replay"))}</button>` +
      `<input type="range" class="pv-scrubber" min="0" max="1000" value="${Math.round(state.replayProgress * 1000)}" aria-label="Routing progress">` +
      `${hasFocus() || state.selectedComp >= 0 ? `<button type="button" class="pv-tb-btn" data-act="clear">${esc(t("clearSel"))}</button>` : ""}` +
      `<button type="button" class="pv-tb-btn" data-act="share">${esc(t("copyLink"))}</button>` +
      `<button type="button" class="pv-tb-btn" data-act="fs">${esc(document.fullscreenElement === els.root ? t("exitFullscreen") : t("fullscreen"))}</button>` +
      `</div>`;

    els.toolbar.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        const act = btn.dataset.act;
        if (act === "zoom-in") zoomBy(1.35);
        else if (act === "zoom-out") zoomBy(1 / 1.35);
        else if (act === "fit") fitToBoard();
        else if (act === "flip") { state.flipped = !state.flipped; renderToolbar(); scheduleRender(); }
        else if (act === "xray") { state.xray = !state.xray; renderToolbar(); scheduleRender(); }
        else if (act === "mode-layers") { state.colorMode = "layers"; renderToolbar(); scheduleRender(); }
        else if (act === "mode-candis") { state.colorMode = "candis"; renderToolbar(); scheduleRender(); }
        else if (act === "replay") toggleReplay();
        else if (act === "clear") { state.selectedNet = -1; state.selectedComp = -1; state.activeCategory = null; renderAllUI(); scheduleRender(); }
        else if (act === "share") copyShareLink(btn);
        else if (act === "fs") toggleFullscreen();
      };
    });

    const scrub = els.toolbar.querySelector(".pv-scrubber");
    if (scrub) {
      scrub.oninput = () => {
        stopReplay();
        state.replayProgress = Number(scrub.value) / 1000;
        scheduleRender();
      };
    }
  }

  function copyShareLink(btn) {
    const url = new URL(window.location.href);
    url.searchParams.set("board", state.boardId);
    if (state.selectedNet >= 0 && state.data) url.searchParams.set("net", state.data.nets[state.selectedNet]);
    else url.searchParams.delete("net");
    url.searchParams.set("mode", state.colorMode);
    url.searchParams.set("lang", state.lang);
    url.hash = "explorer";
    const text = url.toString();
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => {
        btn.textContent = t("copied");
        setTimeout(() => { btn.textContent = t("copyLink"); }, 1400);
      }).catch(() => {});
    }
  }

  function toggleFullscreen() {
    if (!els.root) return;
    if (document.fullscreenElement === els.root) {
      document.exitFullscreen().catch(() => {});
    } else if (els.root.requestFullscreen) {
      els.root.requestFullscreen().catch(() => {});
    }
  }

  function stopReplay() {
    state.replayActive = false;
    if (state.replayRaf) {
      cancelAnimationFrame(state.replayRaf);
      state.replayRaf = 0;
    }
  }

  function toggleReplay() {
    if (!state.data) return;
    if (state.replayActive) {
      stopReplay();
      renderToolbar();
      return;
    }
    if (state.replayProgress >= 0.99) state.replayProgress = 0;
    state.replayActive = true;
    state.replayLastTs = performance.now();
    renderToolbar();
    const tick = (ts) => {
      if (!state.replayActive) return;
      const dt = Math.min(0.1, (ts - state.replayLastTs) / 1000);
      state.replayLastTs = ts;
      state.replayProgress = Math.min(1, state.replayProgress + dt / 6.5);
      const scrub = els.toolbar && els.toolbar.querySelector(".pv-scrubber");
      if (scrub) scrub.value = String(Math.round(state.replayProgress * 1000));
      renderFrame();
      if (state.replayProgress >= 1) {
        stopReplay();
        renderToolbar();
        return;
      }
      state.replayRaf = requestAnimationFrame(tick);
    };
    state.replayRaf = requestAnimationFrame(tick);
  }

  function zoomBy(factor, ax, ay) {
    if (!els.canvas || !state.data) return;
    const rect = els.canvas.getBoundingClientRect();
    const w = rect.width;
    const h = rect.height;
    const px = ax !== undefined ? ax : w / 2;
    const py = ay !== undefined ? ay : h / 2;
    const before = screenToWorld(px, py, w, h);
    state.scale = clamp(state.scale * factor, state.fitScale * 0.45, state.fitScale * 40);
    const after = screenToWorld(px, py, w, h);
    state.cx += before[0] - after[0];
    state.cy += before[1] - after[1];
    state.animCam = null;
    scheduleRender();
  }

  function renderSideTabs() {
    if (!els.sideTabs) return;
    const tabs = [
      ["layers", t("tabLayers")],
      ["nets", t("tabNets")],
      ["comps", t("tabComps")],
    ];
    els.sideTabs.innerHTML = tabs
      .map(
        ([id, lbl]) =>
          `<button type="button" class="pv-stab${state.sideTab === id ? " active" : ""}" data-st="${id}">${esc(lbl)}</button>`
      )
      .join("");
    els.sideTabs.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        state.sideTab = btn.dataset.st;
        renderSideTabs();
        renderSideBody();
      };
    });
  }

  function renderActiveInspectorCard() {
    if (!state.data || !state.index) return "";
    if (state.selectedNet >= 0) {
      const ni = state.selectedNet;
      const name = state.data.nets[ni];
      const st = state.index.netStats[ni];
      const lNames = [...st.layers]
        .sort((a, b) => a - b)
        .map((lid) => {
          const lo = state.index.layerMap.get(lid);
          return `<span class="pv-lchip" style="border-color:${lo ? lo.color : "#64748B"};color:${lo ? lo.color : "#CBD5E1"}">${esc(lo ? lo.name : "L" + lid)}</span>`;
        })
        .join("");
      const compsList = [...st.comps]
        .slice(0, 18)
        .map((ci) => state.data.c[ci][0])
        .join(", ");
      const wRange =
        st.minW === Infinity
          ? "—"
          : st.minW === st.maxW
          ? `${st.minW} mil`
          : `${st.minW}–${st.maxW} mil`;
      return (
        `<div class="pv-detail-card">` +
        `<div class="pv-detail-head"><span>${esc(t("netCardTitle"))}</span><button type="button" class="pv-mini-btn" data-act="clear-net">×</button></div>` +
        `<div class="pv-detail-title mono">${esc(name)}</div>` +
        `<div class="pv-detail-grid mono num">` +
        `<div><span>${esc(t("netLen"))}</span><strong>${(st.lenMil * MIL_TO_MM).toFixed(2)} mm</strong></div>` +
        `<div><span>${esc(t("netSegs"))}</span><strong>${st.segs}</strong></div>` +
        `<div><span>${esc(t("netVias"))}</span><strong>${st.vias}</strong></div>` +
        `<div><span>${esc(t("netWidth"))}</span><strong>${esc(wRange)}</strong></div>` +
        `</div>` +
        `<div class="pv-detail-sub">${esc(t("netLayers"))}: <div class="pv-chip-row">${lNames || "—"}</div></div>` +
        `<div class="pv-detail-sub">${esc(t("netComps"))} (${st.comps.size}): <span class="mono">${esc(compsList || "—")}${st.comps.size > 18 ? " …" : ""}</span></div>` +
        `</div>`
      );
    }
    if (state.selectedComp >= 0) {
      const c = state.data.c[state.selectedComp];
      const netSet = state.index.compNets[state.selectedComp];
      const netChips = [...netSet]
        .slice(0, 20)
        .map((ni) => `<button type="button" class="pv-net-chip mono" data-ni="${ni}">${esc(state.data.nets[ni])}</button>`)
        .join("");
      return (
        `<div class="pv-detail-card">` +
        `<div class="pv-detail-head"><span>${esc(t("compCardTitle"))}</span><button type="button" class="pv-mini-btn" data-act="clear-comp">×</button></div>` +
        `<div class="pv-detail-title mono">${esc(c[0])} · ${esc(c[1] === 1 ? "TOP" : "BOT")}</div>` +
        `<div class="pv-detail-sub">${esc(c[13] || "—")}${c[14] ? ` <span class="mono">(${esc(c[14])})</span>` : ""}</div>` +
        `<div class="pv-detail-sub mono">${esc(c[12] || "")}</div>` +
        `<div class="pv-detail-sub">${esc(t("compNets"))}: <div class="pv-chip-row">${netChips || esc(t("noNetsForComp"))}</div></div>` +
        `</div>`
      );
    }
    return "";
  }

  function bindDetailCardEvents(container) {
    const cn = container.querySelector('[data-act="clear-net"]');
    if (cn) cn.onclick = () => { state.selectedNet = -1; renderAllUI(); scheduleRender(); };
    const cc = container.querySelector('[data-act="clear-comp"]');
    if (cc) cc.onclick = () => { state.selectedComp = -1; renderAllUI(); scheduleRender(); };
    container.querySelectorAll(".pv-net-chip").forEach((btn) => {
      btn.onclick = () => {
        selectNetByIdx(Number(btn.dataset.ni), true);
      };
    });
  }

  function renderSideBody() {
    if (!els.sideBody) return;
    if (!state.data || !state.index) {
      els.sideBody.innerHTML = `<div class="pv-empty">${esc(state.error ? t("loadErr") : t("loading"))}</div>`;
      return;
    }

    const detailHtml = renderActiveInspectorCard();

    if (state.sideTab === "layers") {
      const layerRows = state.data.layers
        .map((l) => {
          const on = state.visibleLayers.has(l.id);
          return (
            `<div class="pv-layer-row${on ? "" : " off"}">` +
            `<label class="pv-layer-chk">` +
            `<input type="checkbox" data-lid="${l.id}"${on ? " checked" : ""}>` +
            `<span class="pv-ldot" style="background:${l.color}"></span>` +
            `<span class="pv-lname mono">${esc(l.name)}</span>` +
            `</label>` +
            `<span class="pv-lcnt mono num">${l.tracks} ${t("segsLabel")}</span>` +
            `<button type="button" class="pv-solo-btn" data-solo="${l.id}">${esc(t("solo"))}</button>` +
            `</div>`
          );
        })
        .join("");

      const stackBars = state.data.layers
        .map((l) => {
          const on = state.visibleLayers.has(l.id);
          return `<button type="button" class="pv-stack-bar${on ? " on" : ""}" style="background:${on ? l.color : "#232A33"}" data-solo="${l.id}" title="${esc(l.name)} (${l.tracks})"></button>`;
        })
        .join("");

      const toggles = [
        ["showTracks", t("optTracks")],
        ["showVias", t("optVias")],
        ["showPads", t("optPads")],
        ["showFills", t("optFills")],
        ["showPours", t("optPours")],
        ["showBodies", t("optBodies")],
        ["showRefdes", t("optRefdes")],
        ["showSilk", t("optSilk")],
      ]
        .map(
          ([key, lbl]) =>
            `<label class="pv-opt-chk"><input type="checkbox" data-opt="${key}"${state[key] ? " checked" : ""}><span>${esc(lbl)}</span></label>`
        )
        .join("");

      els.sideBody.innerHTML =
        detailHtml +
        `<div class="pv-sec-lbl">${esc(t("presets"))}</div>` +
        `<div class="pv-preset-row">` +
        `<button type="button" class="pv-chip" data-preset="all">${esc(t("presetAll"))}</button>` +
        `<button type="button" class="pv-chip" data-preset="sig">${esc(t("presetSig"))}</button>` +
        `<button type="button" class="pv-chip" data-preset="top">${esc(t("presetTop"))}</button>` +
        `<button type="button" class="pv-chip" data-preset="bot">${esc(t("presetBot"))}</button>` +
        `<button type="button" class="pv-chip" data-preset="inner">${esc(t("presetInner"))}</button>` +
        `</div>` +
        `<div class="pv-stack-viz" aria-label="Physical stackup">${stackBars}</div>` +
        `<div class="pv-layer-list">${layerRows}</div>` +
        `<div class="pv-sec-lbl">${esc(t("displayOpts"))}</div>` +
        `<div class="pv-opt-grid">${toggles}</div>`;

      bindDetailCardEvents(els.sideBody);
      els.sideBody.querySelectorAll("input[data-lid]").forEach((inp) => {
        inp.onchange = () => {
          const lid = Number(inp.dataset.lid);
          if (inp.checked) state.visibleLayers.add(lid);
          else state.visibleLayers.delete(lid);
          renderSideBody();
          scheduleRender();
        };
      });
      els.sideBody.querySelectorAll("[data-solo]").forEach((btn) => {
        btn.onclick = () => {
          const lid = Number(btn.dataset.solo);
          state.visibleLayers = new Set([lid]);
          renderSideBody();
          scheduleRender();
        };
      });
      els.sideBody.querySelectorAll("[data-preset]").forEach((btn) => {
        btn.onclick = () => {
          const p = btn.dataset.preset;
          if (p === "all") state.visibleLayers = new Set(state.data.layers.map((l) => l.id));
          else if (p === "sig") state.visibleLayers = new Set(state.data.layers.filter((l) => l.tracks > 0).map((l) => l.id));
          else if (p === "top") state.visibleLayers = new Set([1]);
          else if (p === "bot") state.visibleLayers = new Set([2]);
          else if (p === "inner") state.visibleLayers = new Set(state.data.layers.filter((l) => l.id !== 1 && l.id !== 2).map((l) => l.id));
          renderSideBody();
          scheduleRender();
        };
      });
      els.sideBody.querySelectorAll("input[data-opt]").forEach((inp) => {
        inp.onchange = () => {
          state[inp.dataset.opt] = inp.checked;
          scheduleRender();
        };
      });
    } else if (state.sideTab === "nets") {
      const ng = state.data.ng || {};
      const cats = [
        ["diff", t("catDiff"), (ng.diff || []).length, BASE_COLORS.diff],
        ["rf", t("catRf"), (ng.rf || []).length, BASE_COLORS.rf],
        ["power", t("catPower"), (ng.power || []).length, BASE_COLORS.power],
        ["clk", t("catClk"), (ng.clk || []).length, BASE_COLORS.clk],
        ["gnd", t("catGnd"), (ng.gnd || []).length, BASE_COLORS.gnd],
      ];
      const catHtml = cats
        .map(
          ([k, lbl, cnt, col]) =>
            `<button type="button" class="pv-cat-btn${state.activeCategory === k ? " active" : ""}" data-cat="${k}">` +
            `<span class="pv-cdot" style="background:${col}"></span>${esc(lbl)} <em class="mono num">${cnt}</em></button>`
        )
        .join("");

      const q = state.netQuery.trim().toLowerCase();
      const filtered = [];
      for (let i = 0; i < state.data.nets.length; i += 1) {
        const name = state.data.nets[i];
        if (q && !name.toLowerCase().includes(q)) continue;
        if (!q && state.activeCategory && !(state.index.catSets[state.activeCategory] && state.index.catSets[state.activeCategory].has(i))) continue;
        const st = state.index.netStats[i];
        filtered.push({ i, name, segs: st.segs, vias: st.vias, len: st.lenMil });
      }
      filtered.sort((a, b) => b.segs - a.segs || a.name.localeCompare(b.name));

      const listHtml = filtered.length
        ? filtered
            .slice(0, 140)
            .map(
              (item) =>
                `<button type="button" class="pv-list-row${state.selectedNet === item.i ? " active" : ""}" data-ni="${item.i}">` +
                `<span class="pv-list-name mono">${esc(item.name)}</span>` +
                `<span class="pv-list-meta mono num">${item.segs} ${t("segsLabel")} · ${item.vias} ${t("viasUnit")}</span>` +
                `</button>`
            )
            .join("")
        : `<div class="pv-empty">${esc(t("noResults"))}</div>`;

      els.sideBody.innerHTML =
        detailHtml +
        `<div class="pv-sec-lbl">${esc(t("catTitle"))}</div>` +
        `<div class="pv-cat-row">${catHtml}</div>` +
        `<input type="search" class="pv-search" id="pv-net-search" placeholder="${esc(t("searchNet"))}" value="${esc(state.netQuery)}">` +
        `<div class="pv-list-head mono num">${filtered.length} ${esc(t("netsCount"))}</div>` +
        `<div class="pv-list">${listHtml}</div>`;

      bindDetailCardEvents(els.sideBody);
      els.sideBody.querySelectorAll("[data-cat]").forEach((btn) => {
        btn.onclick = () => {
          const cat = btn.dataset.cat;
          state.selectedNet = -1;
          state.selectedComp = -1;
          state.activeCategory = state.activeCategory === cat ? null : cat;
          renderToolbar();
          renderSideBody();
          scheduleRender();
        };
      });
      const inp = els.sideBody.querySelector("#pv-net-search");
      if (inp) {
        inp.oninput = () => {
          state.netQuery = inp.value;
          const pos = inp.selectionStart;
          renderSideBody();
          const ni = els.sideBody.querySelector("#pv-net-search");
          if (ni) { ni.focus(); ni.setSelectionRange(pos, pos); }
        };
      }
      els.sideBody.querySelectorAll("[data-ni]").forEach((btn) => {
        btn.onclick = () => selectNetByIdx(Number(btn.dataset.ni), true);
      });
    } else {
      const q = state.compQuery.trim().toLowerCase();
      const filtered = [];
      for (let i = 0; i < state.data.c.length; i += 1) {
        const c = state.data.c[i];
        const hay = `${c[0]} ${c[12]} ${c[13]} ${c[14]}`.toLowerCase();
        if (q && !hay.includes(q)) continue;
        filtered.push({ i, c });
      }
      const listHtml = filtered.length
        ? filtered
            .slice(0, 140)
            .map(
              ({ i, c }) =>
                `<button type="button" class="pv-list-row${state.selectedComp === i ? " active" : ""}" data-ci="${i}">` +
                `<span class="pv-list-name mono"><strong>${esc(c[0])}</strong> <small>${esc(c[13] || c[12])}</small></span>` +
                `<span class="pv-list-meta mono">${c[1] === 1 ? "TOP" : "BOT"}</span>` +
                `</button>`
            )
            .join("")
        : `<div class="pv-empty">${esc(t("noResults"))}</div>`;

      els.sideBody.innerHTML =
        detailHtml +
        `<input type="search" class="pv-search" id="pv-comp-search" placeholder="${esc(t("searchComp"))}" value="${esc(state.compQuery)}">` +
        `<div class="pv-list-head mono num">${filtered.length} / ${state.data.c.length}</div>` +
        `<div class="pv-list">${listHtml}</div>`;

      bindDetailCardEvents(els.sideBody);
      const inp = els.sideBody.querySelector("#pv-comp-search");
      if (inp) {
        inp.oninput = () => {
          state.compQuery = inp.value;
          const pos = inp.selectionStart;
          renderSideBody();
          const ci = els.sideBody.querySelector("#pv-comp-search");
          if (ci) { ci.focus(); ci.setSelectionRange(pos, pos); }
        };
      }
      els.sideBody.querySelectorAll("[data-ci]").forEach((btn) => {
        btn.onclick = () => selectCompByIdx(Number(btn.dataset.ci), true);
      });
    }
  }

  function renderAllUI() {
    renderBoardStrip();
    renderToolbar();
    renderSideTabs();
    renderSideBody();
    updateTelemetryText();
  }

  function selectNetByIdx(ni, zoom) {
    if (!state.data || ni < 0 || ni >= state.data.nets.length) return;
    state.selectedNet = ni;
    state.selectedComp = -1;
    state.activeCategory = null;
    const st = state.index.netStats[ni];
    if (st && zoom && isFinite(st.bbox[0])) {
      flyToBox(st.bbox);
    }
    state.sideTab = "nets";
    renderAllUI();
    scheduleRender();
  }

  function selectCompByIdx(ci, zoom) {
    if (!state.data || ci < 0 || ci >= state.data.c.length) return;
    state.selectedComp = ci;
    state.selectedNet = -1;
    state.activeCategory = null;
    const c = state.data.c[ci];
    if (zoom) {
      const pad = 260;
      flyToBox([c[4] - pad, c[5] - pad, c[6] + pad, c[7] + pad]);
    }
    state.sideTab = "comps";
    renderAllUI();
    scheduleRender();
  }

  function selectNet(name) {
    if (!state.data || !name) return false;
    const ni = state.data.nets.indexOf(name);
    if (ni >= 0) {
      selectNetByIdx(ni, true);
      return true;
    }
    const lower = name.toLowerCase();
    const partial = state.data.nets.findIndex((n) => n.toLowerCase().includes(lower));
    if (partial >= 0) {
      selectNetByIdx(partial, true);
      return true;
    }
    return false;
  }

  function showOverlay(msg, isError) {
    if (!els.overlay) return;
    if (!msg) {
      els.overlay.hidden = true;
      els.overlay.innerHTML = "";
      return;
    }
    els.overlay.hidden = false;
    els.overlay.innerHTML =
      `<div class="pv-ov-box">` +
      `<span>${esc(msg)}</span>` +
      (isError ? `<button type="button" class="pv-tb-btn pv-tb-accent" id="pv-retry-btn">${esc(t("retry"))}</button>` : "") +
      `</div>`;
    const rb = els.overlay.querySelector("#pv-retry-btn");
    if (rb) rb.onclick = () => loadBoard(state.boardId);
  }

  async function loadBoard(boardId) {
    const meta = BOARD_CATALOG.find((b) => b.id === boardId) || BOARD_CATALOG[0];
    stopReplay();
    state.boardId = meta.id;
    state.selectedNet = -1;
    state.selectedComp = -1;
    state.activeCategory = null;
    state.hoverInfo = null;
    state.replayProgress = 1.0;
    state.flipped = false;
    state.error = null;
    renderBoardStrip();

    try {
      let cached = state.cache.get(meta.id);
      if (!cached) {
        state.loading = true;
        showOverlay(t("loading"), false);
        const resp = await fetch(meta.url);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        const index = buildSpatialIndex(data);
        cached = { data, index };
        state.cache.set(meta.id, cached);
      }
      state.data = cached.data;
      state.index = cached.index;
      state.visibleLayers = new Set(cached.data.layers.map((l) => l.id));
      state.loading = false;
      showOverlay(null, false);
      fitToBoard();

      if (state.initialLayerParam) {
        const lid = Number(state.initialLayerParam);
        state.initialLayerParam = null;
        if (state.visibleLayers.has(lid)) state.visibleLayers = new Set([lid]);
      }
      if (state.initialNetParam) {
        const nm = state.initialNetParam;
        state.initialNetParam = null;
        selectNet(nm);
      }
      renderAllUI();
      scheduleRender();
    } catch (err) {
      state.loading = false;
      state.error = err;
      showOverlay(t("loadErr"), true);
      renderAllUI();
    }
  }

  function bindCanvasEvents() {
    const canvas = els.canvas;
    if (!canvas) return;

    canvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const rect = canvas.getBoundingClientRect();
        const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
        zoomBy(factor, e.clientX - rect.left, e.clientY - rect.top);
      },
      { passive: false }
    );

    canvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 && e.pointerType === "mouse") return;
      canvas.setPointerCapture(e.pointerId);
      state.dragging = true;
      state.dragMoved = false;
      state.lastPx = e.clientX;
      state.lastPy = e.clientY;
    });

    canvas.addEventListener("pointermove", (e) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      if (state.dragging) {
        const dx = e.clientX - state.lastPx;
        const dy = e.clientY - state.lastPy;
        if (Math.hypot(dx, dy) > 2) state.dragMoved = true;
        state.lastPx = e.clientX;
        state.lastPy = e.clientY;
        state.cx += (state.flipped ? dx : -dx) / Math.max(state.scale, 0.001);
        state.cy += dy / Math.max(state.scale, 0.001);
        state.animCam = null;
        scheduleRender();
      } else if (state.data && !state.loading) {
        const world = screenToWorld(sx, sy, rect.width, rect.height);
        state.cursorWorld = world;
        const prev = state.hoverInfo;
        const hit = hitTest(world[0], world[1]);
        state.hoverInfo = hit;
        canvas.style.cursor = hit ? "pointer" : "grab";
        updateTelemetryText();
        const prevKey = prev ? `${prev.type}:${prev.index}` : "";
        const hitKey = hit ? `${hit.type}:${hit.index}` : "";
        if (prevKey !== hitKey) scheduleRender();
      }
    });

    canvas.addEventListener("pointerup", (e) => {
      if (!state.dragging) return;
      state.dragging = false;
      if (!state.dragMoved && state.data) {
        const rect = canvas.getBoundingClientRect();
        const world = screenToWorld(e.clientX - rect.left, e.clientY - rect.top, rect.width, rect.height);
        const hit = hitTest(world[0], world[1]);
        if (!hit) {
          state.selectedNet = -1;
          state.selectedComp = -1;
          state.activeCategory = null;
          renderAllUI();
          scheduleRender();
        } else if (hit.type === "comp") {
          selectCompByIdx(hit.index, false);
        } else if (hit.netIdx >= 0) {
          selectNetByIdx(hit.netIdx, false);
        }
      }
    });

    canvas.addEventListener("pointerleave", () => {
      state.cursorWorld = null;
      state.hoverInfo = null;
      updateTelemetryText();
    });

    // Touch pinch zoom
    canvas.addEventListener(
      "touchstart",
      (e) => {
        if (e.touches.length === 2) {
          const dx = e.touches[0].clientX - e.touches[1].clientX;
          const dy = e.touches[0].clientY - e.touches[1].clientY;
          state.pinchDist = Math.hypot(dx, dy);
        }
      },
      { passive: true }
    );
    canvas.addEventListener(
      "touchmove",
      (e) => {
        if (e.touches.length === 2 && state.pinchDist > 0) {
          e.preventDefault();
          const dx = e.touches[0].clientX - e.touches[1].clientX;
          const dy = e.touches[0].clientY - e.touches[1].clientY;
          const nd = Math.hypot(dx, dy);
          const rect = canvas.getBoundingClientRect();
          const mx = (e.touches[0].clientX + e.touches[1].clientX) / 2 - rect.left;
          const my = (e.touches[0].clientY + e.touches[1].clientY) / 2 - rect.top;
          zoomBy(nd / state.pinchDist, mx, my);
          state.pinchDist = nd;
        }
      },
      { passive: false }
    );

    window.addEventListener("resize", () => {
      if (state.data) {
        const rect = canvas.getBoundingClientRect();
        const [bx0, by0, bx1, by1] = state.data.bbox;
        state.fitScale = Math.min((Math.max(200, rect.width) * 0.88) / (bx1 - bx0), (Math.max(200, rect.height) * 0.88) / (by1 - by0));
      }
      scheduleRender();
    });

    document.addEventListener("fullscreenchange", () => {
      renderToolbar();
      setTimeout(() => { fitToBoard(); }, 60);
    });

    document.addEventListener("keydown", (e) => {
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      if (e.key === "f" || e.key === "F") fitToBoard();
      else if (e.key === "r" || e.key === "R") { state.flipped = !state.flipped; renderToolbar(); scheduleRender(); }
    });
  }

  function init(opts) {
    els = opts || {};
    if (opts.lang) state.lang = opts.lang;
    const params = new URLSearchParams(window.location.search);
    const qBoard = params.get("board");
    const qMode = params.get("mode");
    const qNet = params.get("net");
    const qLayer = params.get("layer");
    if (qMode === "candis" || qMode === "layers") state.colorMode = qMode;
    if (qNet) state.initialNetParam = qNet;
    if (qLayer) state.initialLayerParam = qLayer;

    bindCanvasEvents();
    const startBoard =
      qBoard && BOARD_CATALOG.some((b) => b.id === qBoard)
        ? qBoard
        : opts.defaultBoard || "titanedge";
    loadBoard(startBoard);
  }

  function setLang(lang) {
    state.lang = lang === "en" ? "en" : "zh";
    renderAllUI();
  }

  window.AgentEdaPcbViewer = {
    init,
    loadBoard,
    selectNet,
    setLang,
    fitToBoard,
    catalog: BOARD_CATALOG,
  };
})();
