/* AgentEDA-Flow Companion Core Logic & Pure Hardware Algorithms (v3.9.0)
 * Works both inside EasyEDA Pro iframe (`window.AgentEdaCore`) and Node.js tests (`module.exports`).
 * Zero external dependencies, zero network calls.
 */
(function (root, factory) {
  const exportsObj = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = exportsObj;
  }
  if (root) {
    root.AgentEdaCore = exportsObj;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const GND_RE = /^(?:GND|AGND|DGND|PGND|VSS|VSSA|AVSS|DVSS|GND_.*|.*_GND|COM|RTN)$/i;
  const NON_PWR_SUFFIX_RE = /(?:_EN|_FB|_SW|_LX|_PG|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|_DRV|_GATE|_PWM|_STAT|_FAULT|_GOOD|_OK|_MODE|_SYNC|_RST|_CLK|_DATA|_SDA|_SCL|_INT|_IRQ|_CS|_TX|_RX|_DN|_DP|_DM|_LED|_DIV|_ADC|_DAC|_SHDN|_SLEEP|_WAKE)$/i;
  const PWR_RE = /^(?:VDD|VCC|VPP|VBUS|VBAT|VREF|VIN|VOUT|AVDD|DVDD|PVDD|VDDA|3V3|5V|12V|24V|1V8|1V2|2V5|3V8|\+?\d+(?:\.\d+)?V\d*)(?:$|_)/i;
  const RF_RE = /^(?:RF_|ANT|WIFI_ANT|BLE_ANT|GNSS_RF|4G_RF|50OHM|LORA_RF|SUBG_RF)|(?:_RF|_ANT|_50OHM)$/i;
  const ANON_NET_RE = /^(?:\$\d*N\d+|NET\d+|N\$\d+|UNCONNECTED.*|NC|DNC|N\/C)$/i;

  function isGndNet(name) {
    return Boolean(name && GND_RE.test(String(name).trim()));
  }

  function isPowerNet(name) {
    const u = String(name || "").trim().toUpperCase();
    if (!u || isGndNet(u) || NON_PWR_SUFFIX_RE.test(u)) return false;
    return PWR_RE.test(u);
  }

  function isAnonNet(name) {
    const u = String(name || "").trim();
    return !u || ANON_NET_RE.test(u);
  }

  function safeGet(obj, methodName, propName, fallback) {
    if (!obj) return fallback;
    try {
      if (methodName && typeof obj[methodName] === "function") {
        const v = obj[methodName]();
        if (v !== undefined && v !== null) return v;
      }
    } catch (_e) {}
    if (propName && obj[propName] !== undefined && obj[propName] !== null) {
      return obj[propName];
    }
    return fallback;
  }

  function levenshtein(a, b) {
    const s = String(a || "").toUpperCase();
    const t = String(b || "").toUpperCase();
    const m = s.length;
    const n = t.length;
    if (m === 0) return n;
    if (n === 0) return m;
    const prev = new Array(n + 1);
    const curr = new Array(n + 1);
    for (let j = 0; j <= n; j += 1) prev[j] = j;
    for (let i = 1; i <= m; i += 1) {
      curr[0] = i;
      for (let j = 1; j <= n; j += 1) {
        const cost = s[i - 1] === t[j - 1] ? 0 : 1;
        curr[j] = Math.min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost);
      }
      for (let j = 0; j <= n; j += 1) prev[j] = curr[j];
    }
    return prev[n];
  }

  // -------------------------------------------------------------------------
  // 1. Net Classifier for One-Click PCB Rule Injection (Diff Pairs / Classes / Eq-Length)
  // -------------------------------------------------------------------------
  const DIFF_SUFFIX_PAIRS = [
    ["_DP", "_DN"],
    ["_D+", "_D-"],
    ["D+", "D-"],
    ["DP", "DN"],
    ["_P", "_N"],
    ["+", "-"],
    ["TXP", "TXN"],
    ["RXP", "RXN"],
    ["CANH", "CANL"],
    ["CAN_H", "CAN_L"],
    ["485_A", "485_B"],
    ["RS485_A", "RS485_B"],
    ["BUS_A", "BUS_B"],
    ["_H", "_L"],
  ];

  function classifyNetsForRules(rawNetNames) {
    const clean = [];
    const seen = new Set();
    for (const raw of rawNetNames || []) {
      const n = String(raw || "").trim();
      if (!n || isAnonNet(n)) continue;
      const key = n.toUpperCase();
      if (seen.has(key)) continue;
      seen.add(key);
      clean.push(n);
    }

    const byUpper = new Map();
    for (const n of clean) byUpper.set(n.toUpperCase(), n);

    const usedInDiff = new Set();
    const usb90Pairs = [];
    const diff100Pairs = [];

    for (const net of clean) {
      const u = net.toUpperCase();
      if (usedInDiff.has(u) || isGndNet(u) || isPowerNet(u)) continue;
      for (const [posSuf, negSuf] of DIFF_SUFFIX_PAIRS) {
        if (!u.endsWith(posSuf)) continue;
        const base = u.slice(0, u.length - posSuf.length);
        // Avoid false positives on short 1-char suffixes like "+"/"-" or "_H"/"_L"
        if ((posSuf === "+" || posSuf === "_H") && base.length < 3) continue;
        if (posSuf === "DP" && base.length === 0) {
          // Allow bare DP/DN
        } else if (posSuf === "DP" && !/(?:USB|OTG|4G|CH34|HUB|PORT|HOST|DEV|_)$/.test(base)) {
          continue;
        }
        if (posSuf === "_H" && !/CAN/.test(base)) continue;
        const negKey = base + negSuf;
        if (!byUpper.has(negKey) || usedInDiff.has(negKey)) continue;
        const posNet = net;
        const negNet = byUpper.get(negKey);
        usedInDiff.add(u);
        usedInDiff.add(negKey);

        const pairBase = (base.replace(/_+$/, "") || (posSuf === "CANH" ? "CAN" : "DIFF"));
        const isUsb =
          /(?:USB|OTG|CH34|HUB|D\+|DP$)/i.test(u) &&
          !/(?:MIPI|CSI|DSI|ETH|RMII|RGMII|CAN|485|HDMI|LVDS|PCIE)/i.test(u);
        const rec = {
          name: (isUsb ? "USB90_" : "DIFF100_") + pairBase,
          pos: posNet,
          neg: negNet,
          targetOhm: isUsb ? 90 : 100,
        };
        if (isUsb) usb90Pairs.push(rec);
        else diff100Pairs.push(rec);
        break;
      }
    }

    const rf50Nets = [];
    const powerNets = [];
    const gndNets = [];

    for (const net of clean) {
      const u = net.toUpperCase();
      if (isGndNet(u)) {
        gndNets.push(net);
      } else if (isPowerNet(u)) {
        powerNets.push(net);
      } else if (RF_RE.test(u) && !usedInDiff.has(u)) {
        rf50Nets.push(net);
      }
    }

    // Equal-length high-speed bus groups
    const busMatchers = [
      { id: "EQ_MIPI_CSI", re: /^(?:MIPI_)?CSI\d*_(?:D\d|CLK|CK)/i, tolMil: 10 },
      { id: "EQ_MIPI_DSI", re: /^(?:MIPI_)?DSI\d*_(?:D\d|CLK|CK)/i, tolMil: 10 },
      { id: "EQ_QSPI_FLASH", re: /^(?:Q|O)?SPI(?:_?FLASH|\d)?_(?:D\d|IO\d|CLK|SCK|CS)/i, tolMil: 50 },
      { id: "EQ_SDMMC1", re: /^(?:SDMMC1?|SD1|TF)_(?:D\d|DAT\d|CMD|CLK)/i, tolMil: 80 },
      { id: "EQ_SDMMC2", re: /^(?:SDMMC2|SD2|SDIO2?)_(?:D\d|DAT\d|CMD|CLK)/i, tolMil: 80 },
      { id: "EQ_RMII_ETH", re: /^(?:ETH_|RMII_).*(?:TXD\d|RXD\d|TX_?EN|CRS_?DV|REF_?CLK)/i, tolMil: 100 },
      { id: "EQ_DDR_DATA", re: /^(?:DDR|LPDDR|PSRAM)_?(?:D\d|DQ\d|DQS|CLK|CK)/i, tolMil: 15 },
    ];
    const eqGroups = [];
    for (const bm of busMatchers) {
      const members = clean.filter((n) => bm.re.test(n));
      if (members.length >= 3) {
        eqGroups.push({ name: bm.id, nets: members, tolMil: bm.tolMil });
      }
    }

    return {
      totalNets: clean.length,
      usb90Pairs,
      diff100Pairs,
      rf50Nets,
      powerNets,
      gndNets,
      eqGroups,
    };
  }

  // -------------------------------------------------------------------------
  // 1b. 4-Tier Practical Impedance & Reference-Plane Classifier (v3.9.0)
  // -------------------------------------------------------------------------
  const TIER2_HS_RE = /(?:RMII|ETH_.*(?:TXD|RXD|TX_?EN|CRS_?DV|REF_?CLK|50M)|QSPI|OSPI|SDMMC|SDIO|SPI\d*_(?:SCK|CLK|MOSI|MISO)|DDR|LPDDR|PSRAM|MCO|CLK_50M)/i;
  const KELVIN_FB_RE = /(?:_FB$|_SENSE$|_VSENSE$|_ISNS$|_VFB$|BUCK.*FB|LDO.*FB)/i;

  function classifyImpedanceTiers(rawNetNames, stackupObj) {
    const cls = classifyNetsForRules(rawNetNames);
    const indDiff = [];
    const hsDiff100 = [];
    for (const p of cls.diff100Pairs) {
      if (/(?:CAN|485|RS485)/i.test(p.pos + " " + p.neg)) {
        indDiff.push({ ...p, targetOhm: 120, fabCouponNeeded: false });
      } else {
        hsDiff100.push(p);
      }
    }
    const used = new Set();
    for (const p of [...cls.usb90Pairs, ...cls.diff100Pairs]) {
      used.add(p.pos.toUpperCase());
      used.add(p.neg.toUpperCase());
    }
    for (const r of cls.rf50Nets) used.add(r.toUpperCase());

    const tier2RefNets = [];
    const kelvinFbNets = [];
    const seen = new Set();
    for (const raw of rawNetNames || []) {
      const n = String(raw || "").trim();
      if (!n || isAnonNet(n)) continue;
      const u = n.toUpperCase();
      if (seen.has(u) || used.has(u) || isGndNet(u)) continue;
      seen.add(u);
      if (KELVIN_FB_RE.test(u)) kelvinFbNets.push(n);
      else if (!isPowerNet(u) && TIER2_HS_RE.test(u)) tier2RefNets.push(n);
    }

    const st = stackupObj || {};
    return {
      stackup: st.stackup || "JLC04161H-7628",
      tier1Rf50: cls.rf50Nets,
      tier1Usb90: cls.usb90Pairs,
      tier1Diff100: hsDiff100,
      tier2RefNets,
      tier3IndDiff120: indDiff,
      tier4PowerRails: cls.powerNets,
      tier4KelvinFb: kelvinFbNets,
      cpwgGapSweep: Array.isArray(st.rf_50ohm_cpwg_gap_sweep) ? st.rf_50ohm_cpwg_gap_sweep : [],
    };
  }

  // -------------------------------------------------------------------------
  // 2. Board Outline BBox Extractor (Layer 11 polylines -> mm & mil)
  // -------------------------------------------------------------------------
  function extractPointsFromPolygonSource(raw) {
    const pts = [];
    if (!raw) return pts;
    const arr = Array.isArray(raw)
      ? raw
      : (typeof raw.getSource === "function" ? raw.getSource() : raw.polygon || raw.source || null);
    if (!Array.isArray(arr) || !arr.length) return pts;

    // Nested array of polygons?
    if (Array.isArray(arr[0])) {
      for (const sub of arr) {
        for (const p of extractPointsFromPolygonSource(sub)) pts.push(p);
      }
      return pts;
    }

    // Rectangle shorthand: ['R', x, y, w, h, rot?, r?]
    if (arr[0] === "R" && arr.length >= 5) {
      const x = Number(arr[1]);
      const y = Number(arr[2]);
      const w = Number(arr[3]);
      const h = Number(arr[4]);
      if ([x, y, w, h].every(Number.isFinite)) {
        pts.push([x, y], [x + w, y], [x, y - h], [x + w, y - h]);
        return pts;
      }
    }
    if (arr[0] === "CIRCLE" && arr.length >= 4) {
      const cx = Number(arr[1]);
      const cy = Number(arr[2]);
      const r = Math.abs(Number(arr[3]));
      if ([cx, cy, r].every(Number.isFinite)) {
        pts.push([cx - r, cy - r], [cx + r, cy + r]);
        return pts;
      }
    }

    // Tokenized path: [x0, y0, 'L', x1, y1, ..., 'ARC', angle, x2, y2, ...]
    let i = 0;
    while (i < arr.length) {
      const tok = arr[i];
      if (typeof tok === "string") {
        const up = tok.toUpperCase();
        if (up === "ARC" || up === "CARC") {
          // Skip angle token
          i += 2;
        } else {
          i += 1;
        }
        continue;
      }
      if (i + 1 < arr.length && typeof arr[i] === "number" && typeof arr[i + 1] === "number") {
        const x = arr[i];
        const y = arr[i + 1];
        if (Number.isFinite(x) && Number.isFinite(y)) pts.push([x, y]);
        i += 2;
      } else {
        i += 1;
      }
    }
    return pts;
  }

  function extractOutlineBBox(polylines, fallbackBoxes) {
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    let source = "outline";

    function feed(x, y) {
      if (!Number.isFinite(x) || !Number.isFinite(y)) return;
      if (x < minX) minX = x;
      if (y < minY) minY = y;
      if (x > maxX) maxX = x;
      if (y > maxY) maxY = y;
    }

    for (const pl of polylines || []) {
      const polyObj = safeGet(pl, "getState_Polygon", "polygon", pl);
      const pts = extractPointsFromPolygonSource(polyObj);
      for (const [x, y] of pts) feed(x, y);
    }

    if (!Number.isFinite(minX) || maxX - minX < 100 || maxY - minY < 100) {
      source = "components_envelope";
      minX = Infinity;
      minY = Infinity;
      maxX = -Infinity;
      maxY = -Infinity;
      for (const b of fallbackBoxes || []) {
        if (Number.isFinite(b.x) && Number.isFinite(b.y)) {
          const pad = Number(b.r || 60);
          feed(b.x - pad, b.y - pad);
          feed(b.x + pad, b.y + pad);
        }
      }
    }

    if (!Number.isFinite(minX)) return null;
    const widthMil = maxX - minX;
    const heightMil = maxY - minY;
    return {
      minX,
      minY,
      maxX,
      maxY,
      widthMil,
      heightMil,
      widthMm: widthMil * 0.0254,
      heightMm: heightMil * 0.0254,
      source,
    };
  }

  // -------------------------------------------------------------------------
  // 3. Collision-Free Free-Spec GND Stitching Via Planner (Perimeter + Interior Grid)
  // -------------------------------------------------------------------------
  function pointToSegDistSq(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const lenSq = dx * dx + dy * dy;
    if (lenSq <= 1e-6) {
      const ex = px - x1;
      const ey = py - y1;
      return ex * ex + ey * ey;
    }
    let t = ((px - x1) * dx + (py - y1) * dy) / lenSq;
    if (t < 0) t = 0;
    else if (t > 1) t = 1;
    const cx = x1 + t * dx;
    const cy = y1 + t * dy;
    const ex = px - cx;
    const ey = py - cy;
    return ex * ex + ey * ey;
  }

  function planGndStitchVias(bbox, obstacles, opts) {
    if (!bbox) return { vias: [], perimeterCount: 0, interiorCount: 0, skippedInnerPowerNeck: 0 };
    const pitch = Math.max(80, Number((opts && opts.pitchMil) || 160));
    const edgeInset = Math.max(35, Number((opts && opts.edgeInsetMil) || 60));
    const cornerKeepout = Math.max(edgeInset + 40, Number((opts && opts.cornerKeepoutMil) || 150));
    const viaDiam = Math.max(20, Number((opts && opts.viaDiamMil) || 24.2));
    const viaHole = Math.max(11.9, Number((opts && opts.viaHoleMil) || 12.1));
    const clearance = Math.max(8, Number((opts && opts.clearanceMil) || 16));
    const includeInterior = Boolean(opts && opts.includeInterior);
    const interiorPitch = Math.max(120, Number((opts && opts.interiorPitchMil) || 180));
    const gridStyle = String((opts && opts.gridStyle) || "ortho").toLowerCase() === "staggered" ? "staggered" : "ortho";
    const maxVias = Math.min(600, Math.max(10, Number((opts && opts.maxVias) || 360)));

    const vr = viaDiam * 0.5;
    const pads = (obstacles && obstacles.pads) || [];
    const existingVias = (obstacles && obstacles.vias) || [];
    const lines = (obstacles && obstacles.lines) || [];
    const keepouts = (obstacles && obstacles.keepouts) || [];
    const innerPowerZones = (obstacles && obstacles.innerPowerZones) || [];
    const hvPads = (obstacles && obstacles.hvPads) || [];
    const hvClear = Math.max(100, Number((opts && opts.hvClearanceMil) || 140));
    const hvEdgeFlush = Math.max(120, Number((opts && opts.hvEdgeFlushMil) || 260));

    // Cluster HV pads into contiguous islands and flush edge-adjacent faces (<= 260 mil) to the board outline
    // so GND vias never sneak into narrow edge strips behind 220VAC relays without merging distant HV zones.
    const hvKeepouts = [];
    if (hvPads.length) {
      const clusterDist = 2 * hvClear + 360;
      const seen = new Array(hvPads.length).fill(false);
      for (let i = 0; i < hvPads.length; i++) {
        if (seen[i]) continue;
        seen[i] = true;
        const queue = [i];
        let hx1 = Infinity, hy1 = Infinity, hx2 = -Infinity, hy2 = -Infinity;
        while (queue.length) {
          const cur = queue.pop();
          const hp = hvPads[cur];
          const hw = Number.isFinite(hp.hw) ? hp.hw : (hp.r || 45);
          const hh = Number.isFinite(hp.hh) ? hp.hh : (hp.r || 45);
          if (hp.x - hw < hx1) hx1 = hp.x - hw;
          if (hp.x + hw > hx2) hx2 = hp.x + hw;
          if (hp.y - hh < hy1) hy1 = hp.y - hh;
          if (hp.y + hh > hy2) hy2 = hp.y + hh;
          for (let j = 0; j < hvPads.length; j++) {
            if (seen[j]) continue;
            if (Math.hypot(hvPads[j].x - hp.x, hvPads[j].y - hp.y) <= clusterDist) {
              seen[j] = true;
              queue.push(j);
            }
          }
        }
        hx1 -= hvClear; hy1 -= hvClear; hx2 += hvClear; hy2 += hvClear;
        if (hx1 - bbox.minX <= hvEdgeFlush) hx1 = bbox.minX;
        if (bbox.maxX - hx2 <= hvEdgeFlush) hx2 = bbox.maxX;
        if (hy1 - bbox.minY <= hvEdgeFlush) hy1 = bbox.minY;
        if (bbox.maxY - hy2 <= hvEdgeFlush) hy2 = bbox.maxY;
        hvKeepouts.push({ minX: hx1, minY: hy1, maxX: hx2, maxY: hy2 });
      }
    }

    const placed = [];
    let skippedInnerPowerNeck = 0;

    function isClear(x, y) {
      if (x < bbox.minX + 40 || x > bbox.maxX - 40 || y < bbox.minY + 40 || y > bbox.maxY - 40) {
        return false;
      }
      // Corner keepout (for mounting holes & rounded corners)
      if ((x - bbox.minX) + (y - bbox.minY) < cornerKeepout) return false;
      if ((bbox.maxX - x) + (y - bbox.minY) < cornerKeepout) return false;
      if ((x - bbox.minX) + (bbox.maxY - y) < cornerKeepout) return false;
      if ((bbox.maxX - x) + (bbox.maxY - y) < cornerKeepout) return false;

      for (const hk of hvKeepouts) {
        if (x >= hk.minX - vr && x <= hk.maxX + vr && y >= hk.minY - vr && y <= hk.maxY + vr) {
          return false;
        }
      }
      for (const k of keepouts) {
        if (x >= k.minX - vr - clearance && x <= k.maxX + vr + clearance &&
            y >= k.minY - vr - clearance && y <= k.maxY + vr + clearance) {
          return false;
        }
      }
      // Protect narrow non-GND inner power pour corridors from being split into islands by GND anti-pads
      const antipadR = vr + 12;
      for (const pz of innerPowerZones) {
        if (x >= pz.minX - antipadR && x <= pz.maxX + antipadR &&
            y >= pz.minY - antipadR && y <= pz.maxY + antipadR) {
          const pw = pz.maxX - pz.minX;
          const ph = pz.maxY - pz.minY;
          const edgeX = Math.min(Math.abs(x - pz.minX), Math.abs(pz.maxX - x));
          const edgeY = Math.min(Math.abs(y - pz.minY), Math.abs(pz.maxY - y));
          if (Math.min(pw, ph) < 85 || (edgeX < antipadR + 14 && edgeY < antipadR + 14)) {
            skippedInnerPowerNeck += 1;
            return false;
          }
        }
      }
      for (const p of pads) {
        // Use true pad half-width / half-height rectangle when available (avoids punching through 118mil terminal pads!)
        const hw = Number.isFinite(p.hw) ? p.hw : (p.r || 22);
        const hh = Number.isFinite(p.hh) ? p.hh : (p.r || 22);
        const nearX = Math.max(p.x - hw, Math.min(x, p.x + hw));
        const nearY = Math.max(p.y - hh, Math.min(y, p.y + hh));
        const dx = x - nearX;
        const dy = y - nearY;
        const minD = vr + clearance;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const v of existingVias) {
        const minD = vr + (v.r || 13) + Math.max(14, clearance);
        const dx = x - v.x;
        const dy = y - v.y;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const p of placed) {
        const minD = Math.max(viaDiam + 24, Math.min(pitch, interiorPitch) * 0.45);
        const dx = x - p.x;
        const dy = y - p.y;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const ln of lines) {
        const minD = vr + (ln.hw || 5) + Math.max(10, clearance * 0.85);
        if (pointToSegDistSq(x, y, ln.x1, ln.y1, ln.x2, ln.y2) < minD * minD) {
          return false;
        }
      }
      return true;
    }

    function tryPlace(x, y, role) {
      if (placed.length >= maxVias) return false;
      const rx = Math.round(x * 10) / 10;
      const ry = Math.round(y * 10) / 10;
      if (!isClear(rx, ry)) return false;
      placed.push({ x: rx, y: ry, diameter: viaDiam, holeDiameter: viaHole, role });
      return true;
    }

    let perimeterCount = 0;
    const xLo = bbox.minX + edgeInset;
    const xHi = bbox.maxX - edgeInset;
    const yLo = bbox.minY + edgeInset;
    const yHi = bbox.maxY - edgeInset;

    if (xHi > xLo + 40 && yHi > yLo + 40) {
      for (let x = xLo; x <= xHi; x += pitch) {
        if (tryPlace(x, yLo, "perimeter")) perimeterCount += 1;
        if (tryPlace(x, yHi, "perimeter")) perimeterCount += 1;
      }
      for (let y = yLo + pitch; y < yHi; y += pitch) {
        if (tryPlace(xLo, y, "perimeter")) perimeterCount += 1;
        if (tryPlace(xHi, y, "perimeter")) perimeterCount += 1;
      }
    }

    let interiorCount = 0;
    if (includeInterior) {
      const ixLo = bbox.minX + Math.max(edgeInset + 70, 140);
      const ixHi = bbox.maxX - Math.max(edgeInset + 70, 140);
      const iyLo = bbox.minY + Math.max(edgeInset + 70, 140);
      const iyHi = bbox.maxY - Math.max(edgeInset + 70, 140);
      let row = 0;
      for (let y = iyLo; y <= iyHi; y += interiorPitch) {
        const shift = (gridStyle === "staggered" && row % 2 === 1) ? interiorPitch * 0.5 : 0;
        for (let x = ixLo + shift; x <= ixHi; x += interiorPitch) {
          if (tryPlace(x, y, "interior")) interiorCount += 1;
        }
        row += 1;
      }
    }

    return { vias: placed, perimeterCount, interiorCount, gridStyle, skippedInnerPowerNeck };
  }

  // -------------------------------------------------------------------------
  // 3b. Via Drill-Wall & Inner-Plane Anti-Pad 'Swiss-Cheese' Slot Auditor (v3.9.0)
  // -------------------------------------------------------------------------
  const HS_VIA_NET_RE = /(?:CLK|HSE|XTAL|ETH|RMII|MIPI|CSI|DSI|USB|4G_D|SPI|QSPI|SDMMC|SDIO|DDR|RF|ANT)/i;

  function auditViaWallAndAntiPadSlots(vias, opts) {
    const minWall = Number((opts && opts.minDrillWallMil) || 10.0);
    const warnWall = Number((opts && opts.warnDrillWallMil) || 14.0);
    const antipadClear = Number((opts && opts.antipadClearMil) || 9.0);
    const maxSlotMil = Number((opts && opts.maxSlotSpanMil) || 240.0);
    const hsMaxSlotMil = Number((opts && opts.hsMaxSlotSpanMil) || 160.0);

    const list = (vias || []).filter((v) => Number.isFinite(v.x) && Number.isFinite(v.y));
    const n = list.length;
    const drillWallErrors = [];
    const drillWallWarnings = [];

    const nonGndIdx = [];
    const parent = new Map();
    for (let i = 0; i < n; i += 1) {
      if (!isGndNet(list[i].net)) {
        nonGndIdx.push(i);
        parent.set(i, i);
      }
    }
    function find(a) {
      let r = a;
      while (parent.get(r) !== r) r = parent.get(r);
      let cur = a;
      while (cur !== r) {
        const nxt = parent.get(cur);
        parent.set(cur, r);
        cur = nxt;
      }
      return r;
    }
    function unite(a, b) {
      const ra = find(a);
      const rb = find(b);
      if (ra !== rb) parent.set(rb, ra);
    }

    for (let i = 0; i < n; i += 1) {
      const v1 = list[i];
      const n1 = String(v1.net || "").trim().toUpperCase();
      const d1 = Number(v1.diameter || 24);
      const h1 = Number(v1.holeDiameter || 12);
      for (let j = i + 1; j < n; j += 1) {
        const v2 = list[j];
        const dx = v1.x - v2.x;
        const dy = v1.y - v2.y;
        if (Math.abs(dx) > 65 || Math.abs(dy) > 65) continue;
        const dist = Math.hypot(dx, dy);
        const n2 = String(v2.net || "").trim().toUpperCase();
        const d2 = Number(v2.diameter || 24);
        const h2 = Number(v2.holeDiameter || 12);

        if (n1 !== n2) {
          const wall = dist - 0.5 * (h1 + h2);
          if (wall < minWall - 0.05) {
            drillWallErrors.push({
              pid: v1.pid || v2.pid || "",
              nets: [v1.net || "-", v2.net || "-"],
              wallMil: Math.round(wall * 100) / 100,
              wallMm: Math.round(wall * 2.54) / 100,
              centerDistMil: Math.round(dist * 10) / 10,
              x: (v1.x + v2.x) * 0.5,
              y: (v1.y + v2.y) * 0.5,
            });
          } else if (wall < warnWall - 0.05) {
            drillWallWarnings.push({
              pid: v1.pid || v2.pid || "",
              nets: [v1.net || "-", v2.net || "-"],
              wallMil: Math.round(wall * 100) / 100,
              wallMm: Math.round(wall * 2.54) / 100,
              centerDistMil: Math.round(dist * 10) / 10,
              x: (v1.x + v2.x) * 0.5,
              y: (v1.y + v2.y) * 0.5,
            });
          }
        }
        if (parent.has(i) && parent.has(j)) {
          const mergeThresh = 0.5 * (d1 + d2) + 2.0 * antipadClear;
          if (dist < mergeThresh) unite(i, j);
        }
      }
    }

    const clusters = new Map();
    for (const i of nonGndIdx) {
      const r = find(i);
      if (!clusters.has(r)) clusters.set(r, []);
      clusters.get(r).push(i);
    }

    const slotWarnings = [];
    let maxSlotSpanMil = 0;
    for (const members of clusters.values()) {
      if (members.length < 3) continue;
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, maxVd = 24;
      const netSet = new Set();
      for (const idx of members) {
        const v = list[idx];
        if (v.x < minX) minX = v.x;
        if (v.x > maxX) maxX = v.x;
        if (v.y < minY) minY = v.y;
        if (v.y > maxY) maxY = v.y;
        if ((v.diameter || 24) > maxVd) maxVd = v.diameter || 24;
        if (v.net) netSet.add(String(v.net).trim());
      }
      const ext = maxVd + 2.0 * antipadClear;
      const spanMil = Math.max(maxX - minX + ext, maxY - minY + ext);
      if (spanMil > maxSlotSpanMil) maxSlotSpanMil = spanMil;
      const nets = Array.from(netSet);
      const hasHighSpeed = nets.some((nm) => HS_VIA_NET_RE.test(nm));
      const thresh = hasHighSpeed ? hsMaxSlotMil : maxSlotMil;
      if (spanMil >= thresh) {
        slotWarnings.push({
          pid: list[members[0]].pid || "",
          viaCount: members.length,
          spanMil: Math.round(spanMil * 10) / 10,
          spanMm: Math.round(spanMil * 2.54) / 100,
          hasHighSpeed,
          nets: nets.slice(0, 6),
          x: (minX + maxX) * 0.5,
          y: (minY + maxY) * 0.5,
        });
      }
    }
    slotWarnings.sort((a, b) => b.spanMil - a.spanMil);

    return {
      viasChecked: n,
      drillWallErrors,
      drillWallWarnings,
      slotWarnings,
      maxSlotSpanMil: Math.round(maxSlotSpanMil * 10) / 10,
      maxSlotSpanMm: Math.round(maxSlotSpanMil * 2.54) / 100,
    };
  }

  // -------------------------------------------------------------------------
  // 3c. Rotated Small-SMD Pad Via-in-Pad / Annular-Ring Overlap Auditor (v3.9.0)
  // -------------------------------------------------------------------------
  function auditSmallSmdViaInPad(smdPads, vias, opts) {
    const minDamMil = Number((opts && opts.minDamMil) || 0.0);
    const maxSmallMinSide = Number((opts && opts.maxSmallMinSideMil) || 75.0);
    const maxSmallMaxSide = Number((opts && opts.maxSmallMaxSideMil) || 95.0);
    const hits = [];

    for (const p of smdPads || []) {
      if (!Number.isFinite(p.x) || !Number.isFinite(p.y)) continue;
      const w = Number(p.w || p.width || (p.hw ? p.hw * 2 : 0));
      const h = Number(p.h || p.height || (p.hh ? p.hh * 2 : 0));
      if (w <= 0 || h <= 0) continue;
      // Exclude large thermal EPADs (min(w, h) >= 75 mil) where thermal vias are intentional
      if (Math.min(w, h) >= maxSmallMinSide || Math.max(w, h) > maxSmallMaxSide) continue;
      const rot = normAngle360(p.rotation);
      const isSwapped = Math.abs((rot % 180) - 90) < 15 && !p.alreadyRotated;
      const hw = (isSwapped ? h : w) * 0.5;
      const hh = (isSwapped ? w : h) * 0.5;

      for (const v of vias || []) {
        if (!Number.isFinite(v.x) || !Number.isFinite(v.y)) continue;
        if (Math.abs(v.x - p.x) > hw + 35 || Math.abs(v.y - p.y) > hh + 35) continue;
        const nearX = Math.max(p.x - hw, Math.min(v.x, p.x + hw));
        const nearY = Math.max(p.y - hh, Math.min(v.y, p.y + hh));
        const edgeDist = Math.hypot(v.x - nearX, v.y - nearY);
        const vr = Number(v.diameter || 24) * 0.5;
        const hr = Number(v.holeDiameter || 12) * 0.5;
        const ringGap = edgeDist - vr;
        const drillGap = edgeDist - hr;
        if (ringGap < minDamMil - 0.05) {
          hits.push({
            pid: v.pid || "",
            net: v.net || p.net || "-",
            padRef: p.ref || ("(" + Math.round(p.x) + "," + Math.round(p.y) + ")"),
            ringGapMil: Math.round(ringGap * 100) / 100,
            drillGapMil: Math.round(drillGap * 100) / 100,
            drillInsidePad: drillGap < 0,
            x: v.x,
            y: v.y,
          });
          break;
        }
      }
    }
    return hits;
  }

  // -------------------------------------------------------------------------
  // 4. EasyEDA Pro V2/V4 Netlist JSON Parser + Schematic Typo / Hardware Analyzer
  // -------------------------------------------------------------------------
  function parseEasyEdaNetlistJson(rawJson, desToPidMap) {
    if (!rawJson) return [];
    let nl = rawJson;
    if (typeof rawJson === "string") {
      try { nl = JSON.parse(rawJson); } catch (_e) { return []; }
    }
    const compsObj = (nl && nl.components && typeof nl.components === "object") ? nl.components : null;
    if (!compsObj) return [];
    const pidMap = desToPidMap || new Map();
    const out = [];
    for (const key of Object.keys(compsObj)) {
      const rec = compsObj[key] || {};
      const props = rec.props || {};
      const des = String(props.Designator || "").trim();
      if (!des) continue;
      if (String(props["Add into BOM"] || "yes").toLowerCase() === "no" && /^(?:FRAME|TITLE|MARK|TP)/i.test(des)) {
        continue;
      }
      const pinMap = rec.pinInfoMap || {};
      const pins = [];
      for (const pk of Object.keys(pinMap)) {
        const p = pinMap[pk] || {};
        pins.push({
          number: String(p.number || pk || "").trim(),
          name: String(p.name || "").trim(),
          net: String(p.net || "").trim(),
        });
      }
      out.push({
        designator: des,
        pid: pidMap.get(des.toUpperCase()) || "",
        name: String(props.DeviceName || props.Name || props["Manufacturer Part"] || "").trim(),
        value: String(props.Value || props.Name || props["Manufacturer Part"] || "").trim(),
        lcsc: String(props["Supplier Part"] || "").trim().toUpperCase(),
        footprint: String(props.FootprintName || props["Supplier Footprint"] || "").trim(),
        addIntoBom: String(props["Add into BOM"] || "yes").toLowerCase() !== "no",
        pins,
      });
    }
    return out;
  }

  function analyzeSchematicData(components) {
    // Each component: { designator, pid, name, value, lcsc, footprint, pins: [{ number, name, net }] }
    const netMap = new Map(); // netUpper -> { net, endpoints: [{ designator, pid, pinNum, pinName, value, compName }] }
    const missingLcsc = [];
    const missingValue = [];
    const typecParts = [];

    for (const c of components || []) {
      const des = String(c.designator || "").trim();
      if (!des || /^(?:FRAME|GND|PWR|VCC|VDD|NET|FLAG|PORT|TITLE|MARK|TP|H|MH)/i.test(des)) continue;

      const val = String(c.value || c.name || "").trim();
      const lcsc = String(c.lcsc || "").trim().toUpperCase();
      if (!lcsc || !/^C\d{4,}$/.test(lcsc)) {
        missingLcsc.push({ designator: des, pid: c.pid, value: val || "-", footprint: c.footprint || "-" });
      }
      if (/^(?:R|C|L)\d+$/i.test(des) && (!val || val === des)) {
        missingValue.push({ designator: des, pid: c.pid, footprint: c.footprint || "-" });
      }
      if (/TYPE-?C|USB-?C|USB_C/i.test(String(c.name || "") + " " + String(c.footprint || "") + " " + val)) {
        typecParts.push(c);
      }

      for (const p of c.pins || []) {
        const net = String(p.net || "").trim();
        if (!net || isAnonNet(net)) continue;
        const key = net.toUpperCase();
        if (!netMap.has(key)) netMap.set(key, { net, endpoints: [] });
        netMap.get(key).endpoints.push({
          designator: des,
          pid: c.pid,
          pinNum: String(p.number || ""),
          pinName: String(p.name || ""),
          value: val,
          compName: String(c.name || ""),
        });
      }
    }

    const singlePinNets = [];
    const multiPinNets = [];
    for (const [key, entry] of netMap.entries()) {
      if (isGndNet(key) || isPowerNet(key)) continue;
      // Unique (designator, pinNum)
      const uniqPins = new Set(entry.endpoints.map((e) => e.designator + "." + e.pinNum));
      if (uniqPins.size === 1) {
        singlePinNets.push({ key, ...entry });
      } else {
        multiPinNets.push({ key, ...entry });
      }
    }

    // Fuzzy typo matching: pair single-pin nets with other single-pin OR multi-pin nets
    const allSignalEntries = [...singlePinNets, ...multiPinNets];
    const suspectedTypos = [];
    const seenPairs = new Set();

    function looksLikeTypo(a, b) {
      if (a === b) return false;
      if (a.length < 4 || b.length < 4) return false;
      // Ignore intentional differential or numbered bus siblings (e.g., D0 vs D1, DP vs DN, CH1 vs CH2, P vs N)
      if (a.slice(0, -1) === b.slice(0, -1) && /[0-9PNLHR+-]/.test(a.slice(-1)) && /[0-9PNLHR+-]/.test(b.slice(-1))) {
        return false;
      }
      if (a.replace(/_?(?:TX|RX|DP|DN|P|N|IN|OUT|SDA|SCL|CS|CLK|MOSI|MISO)$/, "") ===
          b.replace(/_?(?:TX|RX|DP|DN|P|N|IN|OUT|SDA|SCL|CS|CLK|MOSI|MISO)$/, "") &&
          a.length === b.length) {
        return false;
      }
      const d = levenshtein(a, b);
      if (d <= 1) return true;
      if (d === 2 && Math.min(a.length, b.length) >= 6 && a.slice(0, 2) === b.slice(0, 2)) {
        // Common real-world mistakes: TX vs TXD, RST vs RESET, EN vs ENA, UART1_TX vs UART_TX
        return true;
      }
      return false;
    }

    for (const sp of singlePinNets) {
      for (const other of allSignalEntries) {
        if (sp.key === other.key) continue;
        const pairKey = sp.key < other.key ? sp.key + "|" + other.key : other.key + "|" + sp.key;
        if (seenPairs.has(pairKey)) continue;
        if (looksLikeTypo(sp.key, other.key)) {
          seenPairs.add(pairKey);
          suspectedTypos.push({
            hangingNet: sp.net,
            candidateNet: other.net,
            distance: levenshtein(sp.key, other.key),
            hangingRef: sp.endpoints[0].designator + "." + sp.endpoints[0].pinNum,
            hangingPid: sp.endpoints[0].pid,
            candidateRef: other.endpoints[0].designator + "." + other.endpoints[0].pinNum,
            candidatePid: other.endpoints[0].pid,
          });
        }
      }
    }

    // Type-C CC1/CC2 5.1k independent pull-down check
    const hardwareWarnings = [];
    for (const tc of typecParts) {
      const cc1Pin = (tc.pins || []).find((p) => /^CC1$/i.test(String(p.name || "").trim()));
      const cc2Pin = (tc.pins || []).find((p) => /^CC2$/i.test(String(p.name || "").trim()));
      const cc1Net = cc1Pin ? String(cc1Pin.net || "").trim().toUpperCase() : "";
      const cc2Net = cc2Pin ? String(cc2Pin.net || "").trim().toUpperCase() : "";
      if (cc1Pin && cc2Pin) {
        if (cc1Net && cc2Net && cc1Net === cc2Net) {
          hardwareWarnings.push({
            sev: "ERROR",
            rule: "TYPEC_CC_SHORTED",
            ref: tc.designator,
            pid: tc.pid,
            msg: tc.designator + " 的 CC1 与 CC2 短接在同一个网络 (" + cc1Net + ")，插 C-to-C 线材会无法触发 5V 供电，必须各自独立经 5.1kΩ 下拉到 GND。",
          });
        } else {
          for (const [label, cnet] of [["CC1", cc1Net], ["CC2", cc2Net]]) {
            if (!cnet || isAnonNet(cnet)) {
              hardwareWarnings.push({
                sev: "WARN",
                rule: "TYPEC_CC_FLOATING",
                ref: tc.designator,
                pid: tc.pid,
                msg: tc.designator + " 的 " + label + " 未见下拉网络，请确认已独立接 5.1kΩ 电阻到 GND。",
              });
            } else {
              const entry = netMap.get(cnet);
              const hasR = entry && entry.endpoints.some((e) => /^R\d+$/i.test(e.designator));
              if (!hasR) {
                hardwareWarnings.push({
                  sev: "WARN",
                  rule: "TYPEC_CC_NO_RES",
                  ref: tc.designator,
                  pid: tc.pid,
                  msg: tc.designator + " 的 " + label + " (" + cnet + ") 未检测到串联/下拉电阻，建议确认 5.1kΩ 下拉。",
                });
              }
            }
          }
        }
      }
    }

    // I2C pull-up check
    for (const [key, entry] of netMap.entries()) {
      if (!/(?:^|_)I2C\d*_(?:SDA|SCL)$|^(?:SDA|SCL)\d*$/i.test(key)) continue;
      if (entry.endpoints.length < 2) continue;
      const hasPullupR = entry.endpoints.some((e) => /^R\d+$/i.test(e.designator));
      if (!hasPullupR) {
        hardwareWarnings.push({
          sev: "WARN",
          rule: "I2C_MISSING_PULLUP",
          ref: entry.endpoints[0].designator,
          pid: entry.endpoints[0].pid,
          msg: "I2C 总线网络 " + entry.net + " 未检测到上拉电阻（建议 2.2kΩ~10kΩ 上拉至 IO 电源轨）。",
        });
      }
    }

    return {
      totalComponents: (components || []).length,
      totalNets: netMap.size,
      singlePinNets,
      suspectedTypos,
      hardwareWarnings,
      missingLcsc,
      missingValue,
    };
  }

  // -------------------------------------------------------------------------
  // 5. C11 board_pins.h & Markdown Pin-Table Generator
  // -------------------------------------------------------------------------
  function sanitizeCIdent(str) {
    let out = String(str || "")
      .trim()
      .toUpperCase()
      .replace(/[^A-Z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "");
    if (!out) out = "SIG";
    if (/^[0-9]/.test(out)) out = "N_" + out;
    return out;
  }

  function generateBoardPinsArtifacts(mcuDesignator, mcuName, pinRows) {
    const cleanRows = (pinRows || [])
      .map((p) => ({
        number: String(p.number || "").trim(),
        name: String(p.name || "").trim(),
        net: String(p.net || "").trim(),
      }))
      .sort((a, b) => {
        const na = Number(a.number);
        const nb = Number(b.number);
        if (Number.isFinite(na) && Number.isFinite(nb)) return na - nb;
        return a.number.localeCompare(b.number);
      });

    const guard = "BOARD_PINS_" + sanitizeCIdent(mcuDesignator + "_" + mcuName) + "_H";
    const headerLines = [
      "/**",
      " * @file board_pins.h",
      " * @brief Auto-generated from EasyEDA Pro schematic by AgentEDA-Flow Companion v3.9.0",
      " * @mcu   " + mcuDesignator + " (" + (mcuName || "MCU") + ")",
      " */",
      "#ifndef " + guard,
      "#define " + guard,
      "",
      "/* Signal Pin Assignments (Net -> Pin Number / Symbol Pin Name) */",
    ];

    const usedMacros = new Map();
    const mdLines = [
      "### " + mcuDesignator + " (" + (mcuName || "MCU") + ") 引脚映射总表",
      "",
      "| 引脚号 | 芯片引脚名 | 连接网络 | 类别 |",
      "| :---: | :--- | :--- | :--- |",
    ];

    let signalCount = 0;
    for (const p of cleanRows) {
      const net = p.net;
      const isUnconn = !net || isAnonNet(net);
      const kind = isUnconn
        ? "未连接/匿名"
        : isGndNet(net)
          ? "地网络"
          : isPowerNet(net)
            ? "电源轨"
            : "信号";
      mdLines.push("| `" + p.number + "` | `" + (p.name || "-") + "` | `" + (net || "NC") + "` | " + kind + " |");

      if (!isUnconn && kind === "信号") {
        signalCount += 1;
        let macro = "PIN_" + sanitizeCIdent(net);
        const cnt = usedMacros.get(macro) || 0;
        usedMacros.set(macro, cnt + 1);
        if (cnt > 0) macro = macro + "_" + sanitizeCIdent(p.number);
        const padName = p.name || ("P" + p.number);
        headerLines.push(
          "#define " + macro.padEnd(32, " ") + ' "' + p.number + '"  /* ' + padName + " */"
        );
      }
    }

    headerLines.push("");
    headerLines.push("#define BOARD_MCU_DESIGNATOR            \"" + mcuDesignator + "\"");
    headerLines.push("#define BOARD_MCU_SIGNAL_PIN_COUNT      (" + signalCount + "u)");
    headerLines.push("");
    headerLines.push("#endif /* " + guard + " */");
    headerLines.push("");

    return {
      signalCount,
      totalPins: cleanRows.length,
      headerCode: headerLines.join("\n"),
      markdownTable: mdLines.join("\n"),
    };
  }

  // -------------------------------------------------------------------------
  // 6. Silkscreen Doctor Auditor (Upside-down / Tiny Font / Pad Overlap)
  // -------------------------------------------------------------------------
  function normAngle360(rot) {
    let a = Number(rot || 0) % 360;
    if (a < 0) a += 360;
    return a;
  }

  function isUpsideDownAngle(rot) {
    const a = normAngle360(rot);
    // Upright readable angles in PCB standards are 0° (horizontal L->R) and 90° (vertical B->T)
    return a > 95 && a < 275;
  }

  function suggestUprightAngle(rot) {
    const a = normAngle360(rot);
    if (a >= 135 && a < 225) return 0;
    if (a >= 225 && a < 315) return 90;
    if (a > 95 && a < 135) return 90;
    return a;
  }

  function computeUprightSilkTransform(item) {
    const rot = normAngle360(item && item.rotation);
    const suggestedRot = suggestUprightAngle(rot);
    const fs = Number((item && item.fontSize) || 26);
    const hasXY = Number.isFinite(Number(item && item.x)) && Number.isFinite(Number(item && item.y));
    let nx = hasXY ? Number(item.x) : undefined;
    let ny = hasXY ? Number(item.y) : undefined;

    // EasyEDA Pro V4 anchor semantics (verified on live 445-part board):
    // - `attribute` (component designator): at rot=180 BBox extends -Y ([y-fs, y]); at rot=0 BBox extends +Y ([y, y+fs]).
    //   Flipping 180 -> 0 without shifting y by -fs pushes the label upward straight onto component pads!
    // - `string` (free silk): at rot=180 BBox extends +Y; at rot=0 BBox extends -Y -> shift y by +fs.
    if (hasXY && Math.abs(rot - 180) <= 10 && suggestedRot === 0) {
      if ((item && item.source) === "attr") {
        ny = Math.round((ny - fs) * 10) / 10;
      } else {
        ny = Math.round((ny + fs) * 10) / 10;
      }
    }
    const patch = { rotation: suggestedRot };
    if (nx !== undefined && ny !== undefined) {
      patch.x = nx;
      patch.y = ny;
    }
    if (Number(item && item.layer) === 4 && item && item.mirror === true) {
      patch.mirror = false;
    }
    return patch;
  }

  function auditSilkscreenItems(items, opts) {
    const minFont = Number((opts && opts.minFontMil) || 22);
    const minStroke = Number((opts && opts.minStrokeMil) || 3.8);
    const issues = [];
    for (const it of items || []) {
      const rot = normAngle360(it.rotation);
      const fs = Number(it.fontSize || 0);
      const lw = Number(it.lineWidth || 0);
      const layer = Number(it.layer || 3);
      const mirror = Boolean(it.mirror);
      const transform = computeUprightSilkTransform(it);

      if (layer === 4 && mirror === true && it.source !== "attr") {
        issues.push({
          sev: "WARN",
          kind: "BOT_WRONG_MIRROR",
          pid: it.pid,
          source: it.source || "string",
          layer,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: transform.rotation,
          fixPatch: { mirror: false },
          fontSize: fs,
          lineWidth: lw,
          msg: "底层自由丝印 mirror=true 在嘉立创专业版 V4 中会左右反印，建议统一改为 mirror=false。",
        });
      }
      if (isUpsideDownAngle(rot)) {
        issues.push({
          sev: "WARN",
          kind: "UPSIDE_DOWN",
          pid: it.pid,
          source: it.source || "string",
          layer,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: transform.rotation,
          fixPatch: transform,
          fontSize: fs,
          lineWidth: lw,
          msg: "朝向 " + rot.toFixed(0) + "° 倒置难读，一键扶正至 " + transform.rotation + "°（含锚点防压盘补偿）。",
        });
      }
      if (fs > 0 && fs < minFont) {
        issues.push({
          sev: "WARN",
          kind: "TINY_FONT",
          pid: it.pid,
          source: it.source || "string",
          layer,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: transform.rotation,
          fontSize: fs,
          lineWidth: lw,
          msg: "字高 " + fs.toFixed(1) + " mil 小于门槛 " + minFont + " mil，制板丝印易糊字。",
        });
      } else if (lw > 0 && lw < minStroke) {
        issues.push({
          sev: "WARN",
          kind: "THIN_STROKE",
          pid: it.pid,
          source: it.source || "string",
          layer,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: transform.rotation,
          fontSize: fs,
          lineWidth: lw,
          msg: "丝印线宽 " + lw.toFixed(1) + " mil 低于 " + minStroke + " mil 嘉立创清晰印刷下限。",
        });
      }
    }
    return issues;
  }

  // -------------------------------------------------------------------------
  // 7. Dual-Side Terminal Silkscreen Enlarger & Pin-Center Aligner (v3.9.0)
  // -------------------------------------------------------------------------
  function estimateSilkWidthMil(text, fontSize) {
    const t = String(text || "").trim();
    if (!t) return fontSize;
    // Calibrated against EasyEDA Pro vector stroke font on 125 PLC terminal labels
    let units = 0;
    for (const ch of t) {
      if (ch === "I" || ch === "1" || ch === "." || ch === ":") units += 0.38;
      else if (ch === "+" || ch === "-") units += 0.56;
      else if (ch === "W" || ch === "M") units += 0.78;
      else units += 0.62;
    }
    return Math.max(fontSize * 0.55, units * fontSize);
  }

  function planTerminalSilkAlignment(terminals, freeStrings, opts) {
    const targetFont = Math.max(24, Number((opts && opts.targetFontMil) || 46));
    const targetStroke = Math.max(4.5, Number((opts && opts.targetStrokeMil) || 7.5));
    const maxMatchDist = Math.max(120, Number((opts && opts.maxMatchDistMil) || 260));
    const courtyardMargin = Math.max(8, Number((opts && opts.courtyardMarginMil) || 18));
    const minDriftTrigger = Math.max(1.0, Number((opts && opts.minDriftMil) || 3.0));

    const updates = [];
    const usedStrPids = new Set();

    for (const term of terminals || []) {
      const pins = (term.pins || []).filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
      if (pins.length < 2) continue;
      const xs = pins.map((p) => p.x);
      const ys = pins.map((p) => p.y);
      const spanX = Math.max(...xs) - Math.min(...xs);
      const spanY = Math.max(...ys) - Math.min(...ys);
      const isHorizontal = spanX >= spanY;
      const sortedPins = [...pins].sort((a, b) => (isHorizontal ? a.x - b.x : a.y - b.y));

      let minPitch = Infinity;
      for (let i = 1; i < sortedPins.length; i += 1) {
        const step = isHorizontal
          ? Math.abs(sortedPins[i].x - sortedPins[i - 1].x)
          : Math.abs(sortedPins[i].y - sortedPins[i - 1].y);
        if (step > 20 && step < minPitch) minPitch = step;
      }
      if (!Number.isFinite(minPitch)) minPitch = 150;

      const bb = term.bbox || {
        minX: Math.min(...xs) - 55,
        maxX: Math.max(...xs) + 55,
        minY: Math.min(...ys) - 55,
        maxY: Math.max(...ys) + 55,
      };

      for (const layer of [3, 4]) {
        const candidates = (freeStrings || []).filter((s) => {
          if (usedStrPids.has(s.pid) || Number(s.layer) !== layer) return false;
          const txt = String(s.text || "").trim();
          if (!txt || txt.length > 8) return false;
          // Must sit within match envelope of this connector
          const cx = Number.isFinite(s.cx) ? s.cx : Number(s.x);
          const cy = Number.isFinite(s.cy) ? s.cy : Number(s.y);
          if (!Number.isFinite(cx) || !Number.isFinite(cy)) return false;
          return (
            cx >= bb.minX - maxMatchDist && cx <= bb.maxX + maxMatchDist &&
            cy >= bb.minY - maxMatchDist && cy <= bb.maxY + maxMatchDist
          );
        });

        // Match each pin greedily to its closest unassigned label on the same side of the connector
        const matched = [];
        for (const pin of sortedPins) {
          let best = null;
          let bestD = Infinity;
          for (const s of candidates) {
            if (usedStrPids.has(s.pid)) continue;
            const cx = Number.isFinite(s.cx) ? s.cx : Number(s.x);
            const cy = Number.isFinite(s.cy) ? s.cy : Number(s.y);
            // Primary-axis proximity + secondary-axis must sit outside pin center
            const dPrimary = isHorizontal ? Math.abs(cx - pin.x) : Math.abs(cy - pin.y);
            const dSecondary = isHorizontal ? Math.abs(cy - pin.y) : Math.abs(cx - pin.x);
            if (dPrimary > minPitch * 0.95 || dSecondary > maxMatchDist) continue;
            const score = dPrimary * 1.3 + dSecondary * 0.5;
            if (score < bestD) {
              bestD = score;
              best = s;
            }
          }
          if (best) {
            usedStrPids.add(best.pid);
            matched.push({ pin, str: best });
          }
        }
        if (!matched.length) continue;

        // Compute one clean collinear secondary coordinate outside the connector courtyard
        const avgSec = matched.reduce((acc, m) => {
          const val = isHorizontal
            ? (Number.isFinite(m.str.cy) ? m.str.cy : m.str.y)
            : (Number.isFinite(m.str.cx) ? m.str.cx : m.str.x);
          return acc + val;
        }, 0) / matched.length;
        const pinMidSec = isHorizontal
          ? (bb.minY + bb.maxY) * 0.5
          : (bb.minX + bb.maxX) * 0.5;
        const placePositiveSide = avgSec >= pinMidSec;

        for (const { pin, str } of matched) {
          const txt = String(str.text || "").trim();
          // Cap fontSize so adjacent horizontal pin labels never collide!
          let fs = targetFont;
          if (isHorizontal) {
            const maxW = minPitch * 0.78;
            while (fs > 24 && estimateSilkWidthMil(txt, fs) > maxW) fs -= 2;
          } else {
            fs = Math.min(targetFont, Math.max(24, Math.floor((minPitch * 0.42) / 2) * 2));
          }
          const lw = Math.round(Math.min(targetStroke, Math.max(4.5, fs * 0.165)) * 10) / 10;
          const estW = estimateSilkWidthMil(txt, fs);

          let targetCx;
          let targetCy;
          if (isHorizontal) {
            targetCx = pin.x;
            targetCy = placePositiveSide
              ? Math.max(avgSec, bb.maxY + courtyardMargin + fs * 0.5)
              : Math.min(avgSec, bb.minY - courtyardMargin - fs * 0.5);
          } else {
            targetCy = pin.y;
            targetCx = placePositiveSide
              ? Math.max(avgSec, bb.maxX + courtyardMargin + estW * 0.5)
              : Math.min(avgSec, bb.minX - courtyardMargin - estW * 0.5);
          }

          // EasyEDA Pro V4 free string anchor:
          // L3 (mirror=false): BBox = [X, X+W] x [Y-fs, Y] -> X = cx - W/2, Y = cy + fs/2
          // L4 (mirror=false): BBox = [X-W, X] x [Y-fs, Y] -> X = cx + W/2, Y = cy + fs/2
          const newX = Math.round((layer === 4 ? (targetCx + estW * 0.5) : (targetCx - estW * 0.5)) * 10) / 10;
          const newY = Math.round((targetCy + fs * 0.5) * 10) / 10;

          const curCx = Number.isFinite(str.cx) ? str.cx : Number(str.x);
          const curCy = Number.isFinite(str.cy) ? str.cy : Number(str.y);
          const driftMil = Math.round(Math.hypot(targetCx - curCx, targetCy - curCy) * 10) / 10;
          const needsMirrorFix = layer === 4 && Boolean(str.mirror);
          const needsFontBoost = Number(str.fontSize || 0) < fs - 2;

          if (driftMil >= minDriftTrigger || needsMirrorFix || needsFontBoost) {
            updates.push({
              pid: str.pid,
              terminal: term.designator,
              pinNumber: pin.number || "",
              layer,
              text: txt,
              driftMil,
              oldFont: Number(str.fontSize || 0),
              newFont: fs,
              newStroke: lw,
              patch: {
                x: newX,
                y: newY,
                rotation: 0,
                fontSize: fs,
                lineWidth: lw,
                mirror: false,
              },
            });
          }
        }
      }
    }

    return {
      totalMatched: updates.length,
      updates,
    };
  }

  const ALLOWED_STUDIO_ACTIONS = [
    "highlight_locate",
    "apply_rules",
    "fix_microvias",
    "add_stitch_vias",
    "add_keepout",
    "fix_silkscreen",
    "label_header_pins",
  ];

  // -------------------------------------------------------------------------
  // 8. Semantic Header / Connector Pin Silkscreen Auto-Labeler (v4.0)
  // -------------------------------------------------------------------------
  function formatSemanticPinLabel(netName) {
    const raw = String(netName || "").trim();
    if (!raw || isAnonNet(raw)) return "";
    if (/^(?:NC|N\/C|NO_CONNECT|DNC\d*|\$1N\d+|NET_?\d+)$/i.test(raw)) return "";
    const upper = raw.toUpperCase();
    if (upper === "GND" || upper === "AGND" || upper === "DGND" || upper === "PGND") return upper;
    if (/^GND[_-]/.test(upper)) return "GND";
    // Compact power rails: VCC_3V3 / VDD_3V3 -> 3V3, VDD_5V / VCC5V -> 5V, VBAT -> VBAT
    const pwrMatch = upper.match(/^(?:VCC|VDD|PWR)[_-]?(\d+V\d*|\d+P\d+V?)$/);
    if (pwrMatch) return pwrMatch[1].replace("P", ".");
    // Compact common buses
    const uartMatch = upper.match(/^UART(\d*)[_-](TX|RX)D?$/);
    if (uartMatch) return uartMatch[2] + (uartMatch[1] || "");
    const i2cMatch = upper.match(/^I2C\d*[_-](SDA|SCL)$/);
    if (i2cMatch) return i2cMatch[1];
    const spiMatch = upper.match(/^SPI\d*[_-](MOSI|MISO|SCK|SCLK|CS\d*|SS\d*|NSS)$/);
    if (spiMatch) return spiMatch[1];
    const swdMatch = upper.match(/^(?:SWD[_-]?)(IO|CLK)$/);
    if (swdMatch) return "SW" + swdMatch[1];
    // Generic trim for clean readable pin legend
    let cleaned = upper.replace(/^(?:MCU|ESP|STM|GPIO)[_-]/, "");
    if (cleaned.length > 8) cleaned = cleaned.slice(0, 8);
    return cleaned;
  }

  function planHeaderPinSemanticSilk(headers, existingStrings, opts) {
    const fontSize = Math.max(20, Number((opts && opts.fontSizeMil) || 32));
    const lineWidth = Math.max(4.0, Number((opts && opts.lineWidthMil) || 5.2));
    const offsetMil = Math.max(24, Number((opts && opts.offsetMil) || 52));
    const layer = Number((opts && opts.layer) || 3);
    const dedupRadius = Math.max(20, Number((opts && opts.dedupRadiusMil) || 55));

    const headerRe = /^(?:J|P|CN|H|JP|TB)\d+$/i;
    const labels = [];
    let headersScanned = 0;

    for (const hdr of headers || []) {
      const des = String(hdr.designator || "").trim().toUpperCase();
      if (!headerRe.test(des)) continue;
      const pins = (hdr.pins || []).filter((p) => Number.isFinite(Number(p.x)) && Number.isFinite(Number(p.y)));
      if (pins.length < 2 || pins.length > 40) continue;
      headersScanned += 1;

      const xs = pins.map((p) => Number(p.x));
      const ys = pins.map((p) => Number(p.y));
      const spanX = Math.max(...xs) - Math.min(...xs);
      const spanY = Math.max(...ys) - Math.min(...ys);
      const isHorizontal = spanX >= spanY;
      const midX = (Math.min(...xs) + Math.max(...xs)) * 0.5;
      const midY = (Math.min(...ys) + Math.max(...ys)) * 0.5;
      const bb = hdr.bbox || {
        minX: Math.min(...xs) - 45,
        maxX: Math.max(...xs) + 45,
        minY: Math.min(...ys) - 45,
        maxY: Math.max(...ys) + 45,
      };

      for (const pin of pins) {
        const text = formatSemanticPinLabel(pin.net);
        if (!text) continue;
        const px = Number(pin.x);
        const py = Number(pin.y);
        const estW = estimateSilkWidthMil(text, fontSize);
        let cx;
        let cy;
        let rot = 0;
        if (isHorizontal) {
          cx = px;
          const goUp = py >= midY;
          cy = goUp ? (bb.maxY + offsetMil + fontSize * 0.5) : (bb.minY - offsetMil - fontSize * 0.5);
          rot = 90;
        } else {
          cy = py;
          const goRight = px >= midX;
          cx = goRight ? (bb.maxX + offsetMil + estW * 0.5) : (bb.minX - offsetMil - estW * 0.5);
          rot = 0;
        }

        // Skip if a matching label already exists nearby
        const dup = (existingStrings || []).some((s) => {
          if (Number(s.layer || 3) !== layer) return false;
          const stxt = String(s.text || "").trim().toUpperCase();
          if (stxt !== text.toUpperCase()) return false;
          const sx = Number.isFinite(Number(s.cx)) ? Number(s.cx) : Number(s.x);
          const sy = Number.isFinite(Number(s.cy)) ? Number(s.cy) : Number(s.y);
          return Number.isFinite(sx) && Number.isFinite(sy) && Math.hypot(sx - cx, sy - cy) <= dedupRadius;
        });
        if (dup) continue;

        const x = Math.round((rot === 0 ? (layer === 4 ? cx + estW * 0.5 : cx - estW * 0.5) : cx - fontSize * 0.5) * 10) / 10;
        const y = Math.round((cy + (rot === 0 ? fontSize * 0.5 : estW * 0.5)) * 10) / 10;
        labels.push({
          header: des,
          pinNumber: String(pin.number || ""),
          net: String(pin.net || ""),
          text,
          layer,
          x,
          y,
          rotation: rot,
          fontSize,
          lineWidth,
          mirror: false,
        });
      }
    }

    return { headersScanned, totalLabels: labels.length, labels };
  }

  function validateLoopbackStudioUrl(rawUrl) {
    const trimmed = String(rawUrl || "").trim().replace(/\/+$/, "");
    if (!trimmed) return { ok: false, error: "地址不能为空", url: "" };
    const withScheme = /^https?:\/\//i.test(trimmed) ? trimmed : "http://" + trimmed;
    const m = withScheme.match(/^(http):\/\/(127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?$/i);
    if (!m) {
      return {
        ok: false,
        error: "安全限制：仅允许本机回环地址 http://127.0.0.1:<port> 或 http://localhost:<port>",
        url: "",
      };
    }
    const port = m[3] ? Number(m[3]) : 80;
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      return { ok: false, error: "端口无效（1-65535）", url: "" };
    }
    return { ok: true, url: "http://" + m[2] + (m[3] ? ":" + port : ""), error: null };
  }

  function normalizeStudioBridgeAction(raw) {
    if (!raw || typeof raw !== "object") return { ok: false, error: "无效指令对象" };
    const action = String(raw.action || "").trim();
    if (!ALLOWED_STUDIO_ACTIONS.includes(action)) {
      return { ok: false, error: "不支持的桥接动作：" + action };
    }
    const params = raw.params && typeof raw.params === "object" ? raw.params : {};
    const refs = Array.isArray(params.refs)
      ? params.refs.map((r) => String(r || "").trim()).filter(Boolean)
      : [];
    return {
      ok: true,
      id: String(raw.id || ""),
      action,
      project_id: String(raw.project_id || ""),
      params: Object.assign({}, params, { refs }),
    };
  }

  function buildStudioCanvasSnapshot(info) {
    const src = info && typeof info === "object" ? info : {};
    return {
      source: "easyeda-pro-companion-v4.0.0",
      doc: src.doc || "unknown",
      document_type: src.documentType || null,
      copper_layers: Number(src.copperLayers || 0) || null,
      outline_mm: src.outlineMm || null,
      component_count: Number(src.componentCount || 0),
      selected_refs: Array.isArray(src.selectedRefs) ? src.selectedRefs.slice(0, 60) : [],
      nets_summary: src.netsSummary || null,
      live_drc_count: Number(src.liveDrcCount || 0),
    };
  }

  return {
    isGndNet,
    isPowerNet,
    isAnonNet,
    safeGet,
    levenshtein,
    classifyNetsForRules,
    classifyImpedanceTiers,
    extractPointsFromPolygonSource,
    extractOutlineBBox,
    planGndStitchVias,
    auditViaWallAndAntiPadSlots,
    auditSmallSmdViaInPad,
    parseEasyEdaNetlistJson,
    analyzeSchematicData,
    generateBoardPinsArtifacts,
    normAngle360,
    isUpsideDownAngle,
    suggestUprightAngle,
    computeUprightSilkTransform,
    auditSilkscreenItems,
    estimateSilkWidthMil,
    planTerminalSilkAlignment,
    formatSemanticPinLabel,
    planHeaderPinSemanticSilk,
    ALLOWED_STUDIO_ACTIONS,
    validateLoopbackStudioUrl,
    normalizeStudioBridgeAction,
    buildStudioCanvasSnapshot,
  };
});
