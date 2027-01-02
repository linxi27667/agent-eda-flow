/* AgentEDA-Flow Companion Core Logic & Pure Hardware Algorithms (v4.0.1)
 * Author: Jeason Liu · GitHub: @linxi27667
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
      " * @brief Auto-generated from EasyEDA Pro schematic by AgentEDA-Flow Companion v4.0.1",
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
      source: "easyeda-pro-companion-v4.0.1",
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

  // -------------------------------------------------------------------------
  // 9. Exact SI/PI Transmission-Line & IPC-2152 Solvers (1:1 with si_pi_engine.py)
  // -------------------------------------------------------------------------
  function escXml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function ellipkRatio(k) {
    const kc = Math.max(1e-9, Math.min(1.0 - 1e-9, Number(k) || 0.5));
    const kp = Math.sqrt(Math.max(1e-18, 1.0 - kc * kc));
    function agm(a, b) {
      let x = a;
      let y = b;
      for (let i = 0; i < 25; i += 1) {
        const xn = 0.5 * (x + y);
        y = Math.sqrt(x * y);
        if (Math.abs(xn - x) < 1e-14) return xn;
        x = xn;
      }
      return x;
    }
    return agm(1.0, kc) / agm(1.0, kp);
  }

  function calcMicrostripZ0(wMil, hMil, er, cuOz) {
    const cu = Number.isFinite(Number(cuOz)) ? Number(cuOz) : 1.0;
    const tMil = Math.max(0.3, cu * 1.378);
    const w = Math.max(1.0, Number(wMil) || 10.0);
    const h = Math.max(1.0, Number(hMil) || 8.28);
    const dk = Math.max(1.05, Number(er) || 4.4);
    const th = Math.tanh(Math.sqrt((6.517 * w) / h));
    const invTh = 1.0 / Math.max(1e-9, th);
    const dw = (tMil / Math.PI) * Math.log(1.0 + (4.0 * Math.E) / ((tMil / h) * invTh * invTh));
    const we = w + dw * 0.5 * (1.0 + 1.0 / dk);
    const u = we / h;
    const a =
      1.0 +
      (1.0 / 49.0) * Math.log((Math.pow(u, 4) + Math.pow(u / 52.0, 2)) / (Math.pow(u, 4) + 0.432)) +
      (1.0 / 18.7) * Math.log(1.0 + Math.pow(u / 18.1, 3));
    const b = 0.564 * Math.pow((dk - 0.9) / (dk + 3.0), 0.053);
    const erEff = (dk + 1.0) / 2.0 + ((dk - 1.0) / 2.0) * Math.pow(1.0 + 10.0 / u, -a * b);
    const fU = 6.0 + (2.0 * Math.PI - 6.0) * Math.exp(-Math.pow(30.666 / u, 0.7528));
    const z0 = (60.0 / Math.sqrt(erEff)) * Math.log(fU / u + Math.sqrt(1.0 + Math.pow(2.0 / u, 2)));
    return {
      z0: Math.round(z0 * 100) / 100,
      erEff: Math.round(erEff * 1000) / 1000,
    };
  }

  function calcCpwgZ0(wMil, gapMil, hMil, er, cuOz) {
    const cu = Number.isFinite(Number(cuOz)) ? Number(cuOz) : 1.0;
    const h = Math.max(1.0, Number(hMil) || 8.28);
    const dk = Math.max(1.05, Number(er) || 4.4);
    const ms = calcMicrostripZ0(wMil, h, dk, cu);
    const tMil = Math.max(0.3, cu * 1.378);
    const g = Math.max(2.5, Number(gapMil) || 10.0);
    const a = Math.max(0.5, (Number(wMil) || 10.0) / 2.0);

    function confCapNorm(gapVal) {
      const bVal = a + gapVal;
      const k = a / bVal;
      const ta = Math.tanh(Math.min(16.0, (Math.PI * a) / (2.0 * h)));
      const tb = Math.tanh(Math.min(16.0, (Math.PI * bVal) / (2.0 * h)));
      const k1 = Math.min(1.0 - 1e-9, ta / Math.max(ta + 1e-12, tb));
      const rk = ellipkRatio(k);
      const rk1 = ellipkRatio(k1);
      const qFill = rk1 / (rk + rk1);
      const erE = 1.0 + qFill * (dk - 1.0);
      return { cNorm: 2.0 * erE * (rk + rk1), erE };
    }

    const cpw = confCapNorm(g);
    const inf = confCapNorm(Math.max(200.0 * h, 1000.0));
    const cWallNorm = 2.0 * 2.2 * (tMil / g);
    const cRatio = Math.max(1.0, (cpw.cNorm + cWallNorm) / Math.max(1e-6, inf.cNorm));
    const erEff = ms.erEff * (cpw.erE / Math.max(1.0, inf.erE));
    const z0 = ms.z0 / Math.sqrt(cRatio);
    return {
      z0: Math.round(z0 * 100) / 100,
      erEff: Math.round(erEff * 1000) / 1000,
    };
  }

  function calcDiffMicrostripZdiff(wMil, spaceMil, hMil, er, cuOz) {
    const cu = Number.isFinite(Number(cuOz)) ? Number(cuOz) : 1.0;
    const h = Math.max(1.0, Number(hMil) || 8.28);
    const dk = Math.max(1.05, Number(er) || 4.4);
    const w = Math.max(1.0, Number(wMil) || 10.0);
    const ms = calcMicrostripZ0(w, h, dk, cu);
    const u = w / h;
    const g = Math.max(2.0, Number(spaceMil) || 7.0) / h;
    let coupling =
      0.48 * Math.exp(-1.90 * g) * Math.pow(u, -0.12) +
      0.14 * Math.exp(-0.58 * g - 0.35 * u);
    coupling = Math.min(0.45, Math.max(0.0, coupling));
    const zDiff = 2.0 * ms.z0 * (1.0 - coupling);
    return {
      zDiff: Math.round(zDiff * 100) / 100,
      zSingle: ms.z0,
    };
  }

  function calcIpc2152Metrics(params) {
    const p = params && typeof params === "object" ? params : {};
    const w = Math.max(2, Number(p.widthMil) || 20);
    const len = Math.max(10, Number(p.lengthMil) || 1000);
    const cu = Math.max(0.5, Number(p.cuOz) || 1.0);
    const isInner = Boolean(p.isInner);
    const dt = Math.max(1, Number(p.deltaTC) || 20);
    const loadA = Math.max(0.01, Number(p.loadA) || 1.0);

    const thickMil = cu * 1.378;
    const areaSqMil = Math.max(1.0, w * thickMil);
    const k = isInner ? 0.024 : 0.048;
    const iMaxA = k * Math.pow(dt, 0.44) * Math.pow(areaSqMil, 0.725);
    // Invert IPC-2152 formula to estimate actual ΔT at loadA
    const estRaw = Math.pow(loadA / (k * Math.pow(areaSqMil, 0.725)), 1.0 / 0.44);
    const estDeltaTC = Math.min(180, Math.max(0.1, estRaw));
    const opT = 25.0 + estDeltaTC;
    const rho = 0.6787 * (1.0 + 0.00393 * (opT - 20.0));
    const rDcOhm = ((rho * 1e-6) * (len / 1000.0)) / (areaSqMil * 1e-6);
    const vDropMv = loadA * rDcOhm * 1000.0;
    const pLossMw = loadA * loadA * rDcOhm * 1000.0;

    return {
      iMaxA: Math.round(iMaxA * 100) / 100,
      rDcOhm: Math.round(rDcOhm * 100000) / 100000,
      vDropMv: Math.round(vDropMv * 10) / 10,
      pLossMw: Math.round(pLossMw * 10) / 10,
      estDeltaTC: Math.round(estDeltaTC * 10) / 10,
      marginOk: iMaxA >= loadA,
    };
  }

  // -------------------------------------------------------------------------
  // 10. Interactive Stackup Cross-Section SVG Renderer (2/4/6/8/10/12L)
  // -------------------------------------------------------------------------
  function renderStackupCrossSectionSvg(stackupObj, simParams) {
    const st = stackupObj && typeof stackupObj === "object" ? stackupObj : {};
    const sp = simParams && typeof simParams === "object" ? simParams : {};
    const layers = Math.max(2, Number(st.layers) || 4);
    const refCpwg = st.rf_50ohm_cpwg_12mil_gap || {};
    const hMil = Number(refCpwg.prepreg_h_mil) || (layers === 2 ? 59.0 : 8.28);
    const er = Number(refCpwg.er) || 4.4;
    const mode = String(sp.mode || "cpwg");
    const wMil = Math.max(3.0, Number(sp.widthMil) || Number(refCpwg.solved_width_mil) || 13.0);
    const gapMil = Math.max(3.0, Number(sp.gapMil) || 12.0);
    const cuOz = Number(sp.cuOz) || (String(st.stackup || "").includes("2OZ") ? 2.0 : 1.0);
    const targetZ = Number(sp.targetZ) || (mode === "diff90" ? 90 : (mode === "diff100" ? 100 : 50));

    let computedZ = Number(sp.computedZ);
    if (!Number.isFinite(computedZ)) {
      if (mode === "microstrip") computedZ = calcMicrostripZ0(wMil, hMil, er, cuOz).z0;
      else if (mode === "diff90" || mode === "diff100") computedZ = calcDiffMicrostripZdiff(wMil, gapMil, hMil, er, cuOz).zDiff;
      else computedZ = calcCpwgZ0(wMil, gapMil, hMil, er, cuOz).z0;
    }

    const deltaPct = ((computedZ - targetZ) / targetZ) * 100;
    const absPct = Math.abs(deltaPct);
    const statusColor = absPct <= 5 ? "#15803D" : (absPct <= 10 ? "#B45309" : "#DC2626");
    const statusLabel = absPct <= 5 ? "阻抗匹配" : (absPct <= 10 ? "边缘偏移" : "超差告警");

    // Horizontal cross-section geometry spanning full widescreen card (viewBox 0 0 920 226)
    const xLeft = 104;
    const boardW = 548;
    const cx = xLeft + boardW * 0.5;
    const pxPerMil = 5.4;
    const wPx = Math.max(30, Math.min(148, wMil * pxPerMil));
    const gPx = Math.max(18, Math.min(92, gapMil * pxPerMil));

    const parts = [
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 920 226" width="100%" height="226" role="img" aria-label="PCB 叠层横截面与阻抗偏差标尺">',
      '<rect x="0" y="0" width="920" height="226" fill="#FFFFFF"/>',
      '<text x="20" y="22" font-family="ui-monospace, Consolas, monospace" font-size="11.5" font-weight="700" fill="#18181B">' +
        escXml((st.stackup || "JLC04161H-7628") + " · " + layers + "L") +
        "</text>",
      '<text x="652" y="22" text-anchor="end" font-family="ui-monospace, Consolas, monospace" font-size="11" fill="#71717A">' +
        escXml("H=" + hMil.toFixed(2) + "mil (" + (hMil * 0.0254).toFixed(3) + "mm) · Er=" + er) +
        "</text>",
    ];

    // Subtle soldermask background band above Top copper
    const topCuY = 66;
    const topCuH = cuOz >= 1.8 ? 14 : 11;
    parts.push('<rect x="' + xLeft + '" y="' + (topCuY - 4) + '" width="' + boardW + '" height="' + (topCuH + 4) + '" fill="#F4F4F5"/>');

    // Top Copper pattern by mode
    if (mode === "cpwg") {
      const sigX = cx - wPx * 0.5;
      const leftGndW = Math.max(24, sigX - gPx - xLeft);
      const rightGndX = sigX + wPx + gPx;
      const rightGndW = Math.max(24, xLeft + boardW - rightGndX);
      // Coplanar GND pours
      parts.push('<rect x="' + xLeft + '" y="' + topCuY + '" width="' + leftGndW.toFixed(1) + '" height="' + topCuH + '" fill="#D4A03E" rx="1"/>');
      parts.push('<rect x="' + rightGndX.toFixed(1) + '" y="' + topCuY + '" width="' + rightGndW.toFixed(1) + '" height="' + topCuH + '" fill="#D4A03E" rx="1"/>');
      // Center RF signal trace
      parts.push('<rect x="' + sigX.toFixed(1) + '" y="' + topCuY + '" width="' + wPx.toFixed(1) + '" height="' + topCuH + '" fill="#18181B" rx="1"/>');
      // Clean non-overlapping dimension callouts
      parts.push('<line x1="' + sigX.toFixed(1) + '" y1="53" x2="' + (sigX + wPx).toFixed(1) + '" y2="53" stroke="#18181B" stroke-width="1"/>');
      parts.push('<text x="' + cx.toFixed(1) + '" y="47" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10.5" font-weight="700" fill="#18181B">W=' + wMil.toFixed(1) + " mil</text>");
      parts.push('<line x1="' + (sigX + wPx).toFixed(1) + '" y1="56" x2="' + rightGndX.toFixed(1) + '" y2="56" stroke="#B45309" stroke-width="1.2"/>');
      parts.push('<text x="' + (rightGndX + 4).toFixed(1) + '" y="47" text-anchor="start" font-family="ui-monospace, Consolas, monospace" font-size="10" font-weight="700" fill="#B45309">G=' + gapMil.toFixed(1) + " mil</text>");
      parts.push('<text x="' + (xLeft + 12) + '" y="' + (topCuY - 8) + '" text-anchor="start" font-size="10" fill="#71717A">L1 GND</text>');
      parts.push('<text x="' + (xLeft + boardW - 12) + '" y="' + (topCuY - 8) + '" text-anchor="end" font-size="10" fill="#71717A">L1 GND</text>');
    } else if (mode === "diff90" || mode === "diff100") {
      const pairSpan = wPx * 2 + gPx;
      const pX = cx - pairSpan * 0.5;
      const nX = pX + wPx + gPx;
      parts.push('<rect x="' + pX.toFixed(1) + '" y="' + topCuY + '" width="' + wPx.toFixed(1) + '" height="' + topCuH + '" fill="#18181B" rx="1"/>');
      parts.push('<rect x="' + nX.toFixed(1) + '" y="' + topCuY + '" width="' + wPx.toFixed(1) + '" height="' + topCuH + '" fill="#18181B" rx="1"/>');
      parts.push('<text x="' + (pX + wPx * 0.5).toFixed(1) + '" y="' + (topCuY - 12) + '" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10.5" font-weight="700" fill="#18181B">D+ W=' + wMil.toFixed(1) + "</text>");
      parts.push('<text x="' + (nX + wPx * 0.5).toFixed(1) + '" y="' + (topCuY - 12) + '" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10.5" font-weight="700" fill="#18181B">D- W=' + wMil.toFixed(1) + "</text>");
      parts.push('<line x1="' + (pX + wPx).toFixed(1) + '" y1="56" x2="' + nX.toFixed(1) + '" y2="56" stroke="#B45309" stroke-width="1.2"/>');
      parts.push('<text x="' + cx.toFixed(1) + '" y="47" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10" font-weight="700" fill="#B45309">S=' + gapMil.toFixed(1) + "</text>");
    } else {
      const sigX = cx - wPx * 0.5;
      parts.push('<rect x="' + sigX.toFixed(1) + '" y="' + topCuY + '" width="' + wPx.toFixed(1) + '" height="' + topCuH + '" fill="#18181B" rx="1"/>');
      parts.push('<line x1="' + sigX.toFixed(1) + '" y1="53" x2="' + (sigX + wPx).toFixed(1) + '" y2="53" stroke="#18181B" stroke-width="1"/>');
      parts.push('<text x="' + cx.toFixed(1) + '" y="47" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10.5" font-weight="700" fill="#18181B">微带 W=' + wMil.toFixed(1) + " mil</text>");
    }
    parts.push('<text x="94" y="' + (topCuY + topCuH - 1.5) + '" text-anchor="end" font-family="ui-monospace, Consolas, monospace" font-size="10" fill="#52525B">L1 ' + cuOz.toFixed(1) + "oz</text>");

    // Prepreg dielectric between L1 and L2 reference plane
    const ppY = topCuY + topCuH;
    const ppH = layers === 2 ? 96 : Math.max(20, Math.min(34, 14 + hMil * 2.0));
    parts.push('<rect x="' + xLeft + '" y="' + ppY + '" width="' + boardW + '" height="' + ppH.toFixed(1) + '" fill="#F4F4F5" stroke="#D4D4D8" stroke-width="0.8"/>');
    parts.push('<text x="' + cx.toFixed(1) + '" y="' + (ppY + ppH * 0.5 + 3.5).toFixed(1) + '" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10" fill="#71717A">' +
      escXml((layers === 2 ? "FR-4 Core " : "Prepreg ") + hMil.toFixed(2) + " mil · Dk=" + er) +
      "</text>");

    // Remaining copper planes (L2 .. Bottom)
    const botY = 196;
    const innerTopY = ppY + ppH;
    if (layers === 2) {
      parts.push('<rect x="' + xLeft + '" y="' + innerTopY.toFixed(1) + '" width="' + boardW + '" height="10" fill="#C68A2E"/>');
      parts.push('<text x="94" y="' + (innerTopY + 8.5).toFixed(1) + '" text-anchor="end" font-family="ui-monospace, Consolas, monospace" font-size="10" fill="#52525B">L2 GND ' + cuOz.toFixed(1) + "oz</text>");
    } else {
      const planeH = layers >= 8 ? 5 : (layers === 6 ? 6 : 8);
      const totalAvail = Math.max(44, botY - innerTopY - planeH);
      const step = totalAvail / (layers - 2);
      for (let i = 1; i < layers; i += 1) {
        const ly = innerTopY + (i - 1) * step;
        const isRef = i === 1 || i === layers - 2;
        const isBot = i === layers - 1;
        const fill = isRef ? "#C68A2E" : (isBot ? "#52525B" : "#A1A1AA");
        const label = isBot
          ? ("L" + layers + " BOT")
          : (i === 1 ? "L2 GND" : (i === layers - 2 ? ("L" + (i + 1) + " GND/PWR") : ("L" + (i + 1) + " SIG")));
        if (i > 1) {
          parts.push('<rect x="' + xLeft + '" y="' + (ly - (step - planeH)).toFixed(1) + '" width="' + boardW + '" height="' + Math.max(2, step - planeH).toFixed(1) + '" fill="' + (i % 2 === 0 ? "#ECECEF" : "#F4F4F5") + '"/>');
        }
        parts.push('<rect x="' + xLeft + '" y="' + ly.toFixed(1) + '" width="' + boardW + '" height="' + planeH + '" fill="' + fill + '"/>');
        if (layers <= 8 || i === 1 || i === layers - 2 || i === layers - 1 || i === Math.floor(layers / 2)) {
          parts.push('<text x="94" y="' + (ly + planeH - 0.5).toFixed(1) + '" text-anchor="end" font-family="ui-monospace, Consolas, monospace" font-size="9.5" fill="#52525B">' + escXml(label) + "</text>");
        }
      }
    }

    // Bottom ruler note
    parts.push('<text x="' + cx.toFixed(1) + '" y="216" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="10" fill="#71717A">返回地参考平面连续耦合 · 严禁挖空 L2_GND</text>');

    // Right-side Impedance Deviation Gauge (x=676..900)
    const gx = 676;
    const gw = 224;
    const gcx = gx + gw * 0.5;
    parts.push('<rect x="' + gx + '" y="22" width="' + gw + '" height="184" rx="6" fill="#FAFAFA" stroke="#E4E4E7" stroke-width="1"/>');
    parts.push('<text x="' + gcx + '" y="48" text-anchor="middle" font-size="12" font-weight="700" fill="#52525B">目标阻抗 ' + targetZ + " Ω</text>");
    parts.push('<text x="' + gcx + '" y="90" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="34" font-weight="700" fill="' + statusColor + '">' + computedZ.toFixed(1) + "</text>");
    parts.push('<text x="' + gcx + '" y="112" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="11.5" font-weight="700" fill="' + statusColor + '">Ω (' + (deltaPct >= 0 ? "+" : "") + deltaPct.toFixed(1) + "% · " + statusLabel + ")</text>");

    // Gauge bar: -20% .. +20%
    const barX = gx + 20;
    const barW = gw - 40;
    const barY = 140;
    parts.push('<rect x="' + barX + '" y="' + barY + '" width="' + barW + '" height="11" rx="5" fill="#FECACA"/>');
    parts.push('<rect x="' + (barX + barW * 0.25).toFixed(1) + '" y="' + barY + '" width="' + (barW * 0.5).toFixed(1) + '" height="11" fill="#FDE68A"/>');
    parts.push('<rect x="' + (barX + barW * 0.375).toFixed(1) + '" y="' + barY + '" width="' + (barW * 0.25).toFixed(1) + '" height="11" fill="#86EFAC"/>');
    const clampedPct = Math.max(-20, Math.min(20, deltaPct));
    const markerX = barX + ((clampedPct + 20) / 40) * barW;
    parts.push('<line x1="' + (barX + barW * 0.5).toFixed(1) + '" y1="' + (barY - 3) + '" x2="' + (barX + barW * 0.5).toFixed(1) + '" y2="' + (barY + 14) + '" stroke="#52525B" stroke-width="1"/>');
    parts.push('<polygon points="' + markerX.toFixed(1) + "," + (barY - 2) + " " + (markerX - 5.5).toFixed(1) + "," + (barY - 10) + " " + (markerX + 5.5).toFixed(1) + "," + (barY - 10) + '" fill="#18181B"/>');
    parts.push('<text x="' + barX + '" y="166" font-family="ui-monospace, Consolas, monospace" font-size="9.5" fill="#71717A">-20%</text>');
    parts.push('<text x="' + (barX + barW * 0.5).toFixed(1) + '" y="166" text-anchor="middle" font-family="ui-monospace, Consolas, monospace" font-size="9.5" fill="#15803D">±5%</text>');
    parts.push('<text x="' + (barX + barW) + '" y="166" text-anchor="end" font-family="ui-monospace, Consolas, monospace" font-size="9.5" fill="#71717A">+20%</text>');
    parts.push('<text x="' + gcx + '" y="190" text-anchor="middle" font-size="10.5" fill="#71717A">拖动下方滑块实时重绘</text>');
    parts.push("</svg>");
    return parts.join("");
  }

  // -------------------------------------------------------------------------
  // 10b. EasyEDA Pro V4 DRC Normalization & Honest 3-State BOM Library Classifier
  // -------------------------------------------------------------------------
  function _isDrcGroupNode(node) {
    if (!node || typeof node !== "object" || Array.isArray(node)) return false;
    const hasChildArr = Array.isArray(node.list) || Array.isArray(node.children) || Array.isArray(node.errors) || Array.isArray(node.items) || Array.isArray(node.violations);
    if (hasChildArr) return true;
    const hasViolationLeaf = Boolean(
      node.errorType || node.ruleName || node.obj1 || node.obj2 || node.obj1Type || node.obj2Type ||
      node.explanation || node.position || node.errorString || node.message || node.detail ||
      Number.isFinite(Number(node.minDistance)) || Number.isFinite(Number(node.clearance))
    );
    return Boolean(!hasViolationLeaf && (node.name || node.category) && (node.count != null));
  }

  function _extractDrcLeaves(node, inheritedGroup, outLeaves, groupSummaries) {
    if (node == null) return;
    if (Array.isArray(node)) {
      for (const item of node) _extractDrcLeaves(item, inheritedGroup, outLeaves, groupSummaries);
      return;
    }
    if (typeof node !== "object") return;
    const grpName = String(node.name || node.category || inheritedGroup || "").trim();
    const childArrays = [node.list, node.children, node.errors, node.items, node.violations].filter(Array.isArray);
    if (childArrays.length) {
      let leafBefore = outLeaves.length;
      for (const arr of childArrays) {
        _extractDrcLeaves(arr, grpName || inheritedGroup, outLeaves, groupSummaries);
      }
      const added = outLeaves.length - leafBefore;
      const declaredCount = Number(node.count);
      if (added === 0 && Number.isFinite(declaredCount) && declaredCount > 0) {
        groupSummaries.push({ name: grpName || "DRC", count: declaredCount });
      }
      return;
    }
    if (_isDrcGroupNode(node)) {
      const declaredCount = Math.max(0, Number(node.count) || 0);
      if (declaredCount > 0 || grpName) {
        groupSummaries.push({ name: grpName || "DRC", count: declaredCount });
      }
      return;
    }
    outLeaves.push({ raw: node, groupName: inheritedGroup || "" });
  }

  function _classifyDrcLeaf(item) {
    const v = (item && item.raw) || {};
    const grp = String((item && item.groupName) || "").trim();
    const ruleName = String(v.ruleName || v.rule || "").trim();
    const errorType = String(v.errorType || v.type || "").trim();
    const obj1Type = String(v.obj1Type || "").trim();
    const obj2Type = String(v.obj2Type || "").trim();
    const obj1 = String(v.obj1 || "").trim();
    const obj2 = String(v.obj2 || "").trim();

    const posObj = (v.position && typeof v.position === "object")
      ? v.position
      : ((v.pos && typeof v.pos === "object") ? v.pos : null);
    const xRaw = posObj ? posObj.x : v.x;
    const yRaw = posObj ? posObj.y : v.y;
    const x = (xRaw !== undefined && xRaw !== null && xRaw !== "" && Number.isFinite(Number(xRaw))) ? Number(xRaw) : undefined;
    const y = (yRaw !== undefined && yRaw !== null && yRaw !== "" && Number.isFinite(Number(yRaw))) ? Number(yRaw) : undefined;

    const expStr = (v.explanation && typeof v.explanation === "object")
      ? String(v.explanation.str || v.explanation.message || "").trim()
      : (typeof v.explanation === "string" ? v.explanation.trim() : "");
    const directMsg = String(v.errorString || v.message || v.detail || expStr || "").trim();

    const minD = Number(v.minDistance);
    const clr = Number(v.clearance);
    const distNote = (Number.isFinite(minD) && Number.isFinite(clr))
      ? ("实测 " + minD.toFixed(3) + "mm < 规则 " + clr.toFixed(3) + "mm")
      : (Number.isFinite(minD) ? ("实测间距 " + minD.toFixed(3) + "mm") : "");
    const objPair = (obj1Type || obj2Type)
      ? ((obj1Type || "?") + "↔" + (obj2Type || "?"))
      : ((obj1 || obj2) ? [obj1, obj2].filter(Boolean).join(" ↔ ") : "");

    const isDeviceDevice = obj1Type.toLowerCase() === "device" && obj2Type.toLowerCase() === "device";
    const metaText = [errorType, ruleName, grp, directMsg].join(" ");
    const isCourtyardHint = Boolean(
      (isDeviceDevice && /(?:other\s*spacing|courtyard|assembly|component|body|3d|silkscreen|封装|外框|丝印)/i.test(metaText)) ||
      /(?:courtyard|assembly\s*clearance|component\s*outline|3d\s*body)/i.test(ruleName + " " + errorType)
    );
    const isSilkHint = Boolean(
      !isCourtyardHint &&
      /(?:silkscreen|silk\s*to\s*pad|silk\s*to\s*silk|丝印)/i.test(ruleName + " " + errorType) &&
      !/(?:short|unrouted|connection|netlist|copper|track|pad\s*to\s*pad|via)/i.test(errorType)
    );

    const rule = ruleName || errorType || grp || "DRC";
    if (isCourtyardHint) {
      const target = [errorType || "Other Spacing", objPair || "Device↔Device"].filter(Boolean).join(" · ");
      const parts = ["封装外框/Courtyard 间距提示（非铜间距）"];
      if (distNote) parts.push(distNote);
      else if (directMsg) parts.push(directMsg);
      return {
        category: "courtyard_advisory",
        sev: "WARN",
        dim: "装配",
        rule,
        target,
        msg: parts.join(" · ").slice(0, 140),
        x, y,
        errorType, obj1Type, obj2Type,
      };
    }
    if (isSilkHint) {
      const target = [errorType || ruleName || "Silkscreen", objPair].filter(Boolean).join(" · ");
      const parts = [directMsg || "丝印间距/压盘提示"];
      if (distNote && !parts[0].includes("mm")) parts.push(distNote);
      return {
        category: "silk_advisory",
        sev: "WARN",
        dim: "丝印",
        rule,
        target,
        msg: parts.join(" · ").slice(0, 140),
        x, y,
        errorType, obj1Type, obj2Type,
      };
    }

    const target = [errorType || ruleName || grp || "DRC", objPair].filter(Boolean).join(" · ");
    const msgParts = [];
    if (directMsg) msgParts.push(directMsg);
    else if (grp && grp !== target) msgParts.push(grp);
    if (distNote && (!directMsg || !directMsg.includes("mm"))) msgParts.push(distNote);
    if (!msgParts.length) msgParts.push(rule + " 规则违规");
    return {
      category: "copper_error",
      sev: "ERROR",
      dim: "DRC",
      rule,
      target,
      msg: msgParts.join(" · ").slice(0, 140),
      x, y,
      errorType, obj1Type, obj2Type,
    };
  }

  function normalizePcbDrcResult(rawResult, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const gatePassed = o.gatePassed === true ? true : (o.gatePassed === false ? false : null);
    if (gatePassed === true && (!Array.isArray(rawResult) || rawResult.length === 0)) {
      return {
        gatePassed: true,
        totalViolations: 0,
        copperErrorCount: 0,
        advisoryWarningCount: 0,
        courtyardWarningCount: 0,
        silkWarningCount: 0,
        groupCount: 0,
        summaryOnly: false,
        copperErrors: [],
        advisoryWarnings: [],
        findings: [],
      };
    }

    const topGroups = Array.isArray(rawResult) ? rawResult.filter(_isDrcGroupNode).length : 0;
    const leaves = [];
    const groupSummaries = [];
    _extractDrcLeaves(rawResult, "", leaves, groupSummaries);

    const copperErrors = [];
    const advisoryWarnings = [];
    let courtyardWarningCount = 0;
    let silkWarningCount = 0;
    for (const lf of leaves) {
      const cls = _classifyDrcLeaf(lf);
      if (cls.category === "copper_error") {
        copperErrors.push(cls);
      } else {
        advisoryWarnings.push(cls);
        if (cls.category === "courtyard_advisory") courtyardWarningCount += 1;
        else if (cls.category === "silk_advisory") silkWarningCount += 1;
      }
    }

    let summaryOnly = false;
    let extraSummaryCount = 0;
    const summaryFindings = [];
    if (leaves.length === 0 && groupSummaries.length > 0) {
      summaryOnly = true;
      for (const gs of groupSummaries) {
        const cnt = Math.max(1, Number(gs.count) || 0);
        extraSummaryCount += cnt;
        summaryFindings.push({
          sev: "ERROR",
          dim: "DRC",
          rule: gs.name || "DRC",
          target: (gs.name || "DRC") + "（" + (gs.count > 0 ? gs.count + " 条" : "分组摘要") + "）",
          msg: "客户端仅返回 DRC 分组摘要，请在嘉立创 DRC 面板展开核查具体违例明细",
        });
      }
    } else if (leaves.length === 0 && gatePassed === false) {
      summaryOnly = true;
      extraSummaryCount = 1;
      summaryFindings.push({
        sev: "ERROR",
        dim: "DRC",
        rule: "DRC",
        target: "原生 DRC 门禁未通过",
        msg: "pcb_Drc.check 布尔门禁返回 false，请在嘉立创 DRC 面板查看具体违例",
      });
    }

    const findings = [];
    for (const ce of copperErrors.slice(0, 20)) findings.push(ce);
    if (copperErrors.length > 20) {
      findings.push({
        sev: "ERROR",
        dim: "DRC",
        rule: "DRC",
        target: "其余 " + (copperErrors.length - 20) + " 条铜/电气 DRC 报错",
        msg: "共检出 " + copperErrors.length + " 条铜/电气违规，列表仅展示前 20 条",
      });
    }
    for (const sf of summaryFindings) findings.push(sf);

    if (courtyardWarningCount > 0) {
      const firstCy = advisoryWarnings.find((w) => w.category === "courtyard_advisory");
      findings.push({
        sev: "WARN",
        dim: "装配",
        rule: (firstCy && firstCy.rule) || "Other Spacing",
        target: courtyardWarningCount + " 条封装外框/Courtyard 间距提示",
        msg: "Device↔Device 封装外框相交（非铜间距错误，不计为铜短路/间距 ERROR）；" + (firstCy ? firstCy.msg : "请核实装配间隙"),
        x: firstCy && firstCy.x,
        y: firstCy && firstCy.y,
      });
      for (const cy of advisoryWarnings.filter((w) => w.category === "courtyard_advisory").slice(0, 6)) {
        findings.push(cy);
      }
    }
    for (const sw of advisoryWarnings.filter((w) => w.category === "silk_advisory").slice(0, 6)) {
      findings.push(sw);
    }

    const copperErrorCount = copperErrors.length + extraSummaryCount;
    const advisoryWarningCount = advisoryWarnings.length;
    return {
      gatePassed: gatePassed !== null ? gatePassed : (copperErrorCount === 0 && advisoryWarningCount === 0),
      totalViolations: copperErrorCount + advisoryWarningCount,
      copperErrorCount,
      advisoryWarningCount,
      courtyardWarningCount,
      silkWarningCount,
      groupCount: topGroups,
      summaryOnly,
      copperErrors,
      advisoryWarnings,
      findings,
    };
  }

  function classifyBomBasicLibrary(comps, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const basicSet = new Set(
      (Array.isArray(o.basicParts) ? o.basicParts : [])
        .map((bp) => String((bp && bp.lcsc) || bp || "").trim().toUpperCase())
        .filter(Boolean)
    );
    (Array.isArray(o.extraBasicLcscs) ? o.extraBasicLcscs : []).forEach((c) => {
      const s = String(c || "").trim().toUpperCase();
      if (s) basicSet.add(s);
    });
    const confirmedExtSet = new Set(
      (Array.isArray(o.confirmedExtendedParts) ? o.confirmedExtendedParts : [])
        .map((ep) => String((ep && ep.lcsc) || ep || "").trim().toUpperCase())
        .filter(Boolean)
    );

    const basicKinds = new Set();
    const confirmedExtendedKinds = new Set();
    const unverifiedPassiveKinds = new Set();
    const unverifiedRefsByLcsc = new Map();

    for (const c of (Array.isArray(comps) ? comps : [])) {
      if (!c || typeof c !== "object") continue;
      const lcsc = String(c.lcsc || c.supplierId || "").trim().toUpperCase();
      const des = String(c.designator || "").trim().toUpperCase();
      const libType = String(c.libraryType || c.jlcpcbLibraryType || "").trim().toLowerCase();
      if (!lcsc || !/^C\d{3,12}$/.test(lcsc)) continue;

      const isExplicitBasic = libType === "basic" || libType === "基础库" || c.isBasic === true;
      const isExplicitExt = libType === "extended" || libType === "扩展库" || c.isExtended === true || confirmedExtSet.has(lcsc);

      if (basicSet.has(lcsc) || isExplicitBasic) {
        basicKinds.add(lcsc);
        continue;
      }
      if (isExplicitExt) {
        if (/^(R|C|L|D|LED)\d+/.test(des) || !des) confirmedExtendedKinds.add(lcsc);
        continue;
      }
      if (/^(R|C|D)\d+/.test(des)) {
        unverifiedPassiveKinds.add(lcsc);
        if (!unverifiedRefsByLcsc.has(lcsc)) unverifiedRefsByLcsc.set(lcsc, []);
        if (des) unverifiedRefsByLcsc.get(lcsc).push(des);
      }
    }

    const unverifiedSample = Array.from(unverifiedPassiveKinds).slice(0, 6).map((lcsc) => {
      const refs = (unverifiedRefsByLcsc.get(lcsc) || []).slice(0, 2);
      return refs.length ? (lcsc + "(" + refs.join("/") + ")") : lcsc;
    });

    return {
      snapshotSize: basicSet.size,
      basicKinds: Array.from(basicKinds),
      confirmedExtendedKinds: Array.from(confirmedExtendedKinds),
      unverifiedPassiveKinds: Array.from(unverifiedPassiveKinds),
      unverifiedSample,
    };
  }

  // -------------------------------------------------------------------------
  // 11. 6-Axis Board Health Cockpit Scorer, Radar SVG & Offline HTML Report
  // -------------------------------------------------------------------------
  function clampScore(v) {
    return Math.max(0, Math.min(100, Math.round(Number(v) || 0)));
  }

  function computeBoardHealthScore(metrics) {
    const m = metrics && typeof metrics === "object" ? metrics : {};
    const dfmErrors = Math.max(0, Number(m.dfmErrors) || 0);
    const dfmWarnings = Math.max(0, Number(m.dfmWarnings) || 0);
    const paidViaCount = Math.max(0, Number(m.paidViaCount) || 0);
    const bomSavableKinds = Math.max(0, Number(m.bomSavableKinds) || 0);
    const over100mm = Boolean(m.over100mm);
    const skewWarnings = Math.max(0, Number(m.skewWarnings) || 0);
    const viaSlotWarnings = Math.max(0, Number(m.viaSlotWarnings) || 0);
    const keepoutMissing = Math.max(0, Number(m.keepoutMissing) || 0);
    const silkUpsideDown = Math.max(0, Number(m.silkUpsideDown) || 0);
    const silkBadMirror = Math.max(0, Number(m.silkBadMirror) || 0);
    const silkTinyCount = Math.max(0, Number(m.silkTinyCount) || 0);
    const headerPinsMissing = Math.max(0, Number(m.headerPinsMissing) || 0);
    const schTypoCount = Math.max(0, Number(m.schTypoCount) || 0);
    const schSinglePinCount = Math.max(0, Number(m.schSinglePinCount) || 0);
    const schHwWarnings = Math.max(0, Number(m.schHwWarnings) || 0);
    const missingLcscCount = Math.max(0, Number(m.missingLcscCount) || 0);

    const dfm = clampScore(100 - dfmErrors * 22 - Math.min(20, dfmWarnings * 2));
    const bomRmb = bomSavableKinds * 20;
    const microviaRmb = paidViaCount > 0 ? 50 : 0;
    const cost = clampScore(100 - Math.min(45, bomSavableKinds * 8) - (paidViaCount > 0 ? 18 : 0) - (over100mm ? 12 : 0));
    const si = clampScore(100 - skewWarnings * 12 - viaSlotWarnings * 10 - keepoutMissing * 7);
    const silk = clampScore(
      100 -
        Math.min(40, silkUpsideDown * 5) -
        silkBadMirror * 8 -
        Math.min(25, silkTinyCount * 2) -
        Math.min(18, headerPinsMissing * 2)
    );
    const net = clampScore(100 - schTypoCount * 20 - schHwWarnings * 10 - Math.min(30, schSinglePinCount * 4));
    const readiness = clampScore(
      100 - dfmErrors * 25 - schTypoCount * 15 - (over100mm ? 10 : 0) - Math.min(25, missingLcscCount * 3) - (paidViaCount > 0 ? 8 : 0)
    );

    const score = clampScore(
      dfm * 0.24 + cost * 0.14 + si * 0.18 + silk * 0.12 + net * 0.18 + readiness * 0.14
    );
    const grade = score >= 95 ? "A+" : (score >= 88 ? "A" : (score >= 76 ? "B" : (score >= 62 ? "C" : "D")));

    const dimensions = [
      { key: "dfm", label: "工艺红线", short: "DFM", score: dfm },
      { key: "cost", label: "成本省费", short: "成本", score: cost },
      { key: "si", label: "高速参考", short: "SI", score: si },
      { key: "silk", label: "丝印装配", short: "丝印", score: silk },
      { key: "net", label: "网表防呆", short: "网表", score: net },
      { key: "readiness", label: "投板就绪", short: "就绪", score: readiness },
    ];

    return {
      score,
      grade,
      dimensions,
      savings: {
        bomRmb,
        microviaRmb,
        totalRmb: bomRmb + microviaRmb,
      },
    };
  }

  function renderHealthRadarSvg(health) {
    const cx = 160;
    const cy = 132;
    const maxR = 84;
    const labels = [
      { label: "工艺红线", short: "DFM", score: null },
      { label: "成本省费", short: "成本", score: null },
      { label: "高速参考", short: "SI", score: null },
      { label: "丝印装配", short: "丝印", score: null },
      { label: "网表防呆", short: "网表", score: null },
      { label: "投板就绪", short: "就绪", score: null },
    ];
    const dims = health && Array.isArray(health.dimensions) && health.dimensions.length === 6 ? health.dimensions : labels;
    const hasData = health && Array.isArray(health.dimensions) && health.dimensions.length === 6;

    function vertex(i, ratio) {
      const ang = -Math.PI / 2 + (i * 2 * Math.PI) / 6;
      return [cx + Math.cos(ang) * maxR * ratio, cy + Math.sin(ang) * maxR * ratio];
    }

    const parts = [
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 264" width="100%" height="264" role="img" aria-label="六维硬件健康雷达图">',
    ];

    // 4 concentric hexagonal rings (25%, 50%, 75%, 100%)
    for (const r of [0.25, 0.5, 0.75, 1.0]) {
      const pts = [];
      for (let i = 0; i < 6; i += 1) {
        const [vx, vy] = vertex(i, r);
        pts.push(vx.toFixed(1) + "," + vy.toFixed(1));
      }
      parts.push('<polygon points="' + pts.join(" ") + '" fill="' + (r === 1 ? "#FAFAFA" : "none") + '" stroke="#E4E4E7" stroke-width="1"/>');
    }

    // 6 spokes
    for (let i = 0; i < 6; i += 1) {
      const [vx, vy] = vertex(i, 1.0);
      parts.push('<line x1="' + cx + '" y1="' + cy + '" x2="' + vx.toFixed(1) + '" y2="' + vy.toFixed(1) + '" stroke="#E4E4E7" stroke-width="1"/>');
    }

    // Data polygon & semantic nodes
    if (hasData) {
      const dataPts = dims.map((d, i) => {
        const [vx, vy] = vertex(i, Math.max(0.08, Math.min(1, Number(d.score || 0) / 100)));
        return vx.toFixed(1) + "," + vy.toFixed(1);
      });
      parts.push('<polygon points="' + dataPts.join(" ") + '" fill="rgba(24,24,27,0.12)" stroke="#18181B" stroke-width="2" stroke-linejoin="round"/>');
      dims.forEach((d, i) => {
        const sc = Number(d.score || 0);
        const col = sc >= 85 ? "#15803D" : (sc >= 65 ? "#B45309" : "#DC2626");
        const [vx, vy] = vertex(i, Math.max(0.08, Math.min(1, sc / 100)));
        parts.push('<circle cx="' + vx.toFixed(1) + '" cy="' + vy.toFixed(1) + '" r="4" fill="' + col + '" stroke="#FFFFFF" stroke-width="1.5"/>');
      });
    } else {
      parts.push('<text x="' + cx + '" y="' + (cy + 4) + '" text-anchor="middle" font-size="11.5" fill="#8C8C96">等待执行体检</text>');
    }

    // Axis labels around hexagon
    dims.forEach((d, i) => {
      const [lx, ly] = vertex(i, 1.24);
      const anchor = i === 0 || i === 3 ? "middle" : (i === 1 || i === 2 ? "start" : "end");
      const scoreText = hasData ? String(d.score) : "-";
      const scCol = hasData ? (d.score >= 85 ? "#15803D" : (d.score >= 65 ? "#B45309" : "#DC2626")) : "#A1A1AA";
      parts.push('<text x="' + lx.toFixed(1) + '" y="' + (ly - 2).toFixed(1) + '" text-anchor="' + anchor + '" font-size="11" font-weight="600" fill="#52525B">' + escXml(d.label) + "</text>");
      parts.push('<text x="' + lx.toFixed(1) + '" y="' + (ly + 12).toFixed(1) + '" text-anchor="' + anchor + '" font-family="ui-monospace, Consolas, monospace" font-size="11" font-weight="700" fill="' + scCol + '">' + escXml(scoreText) + "</text>");
    });
    parts.push("</svg>");
    return parts.join("");
  }

  function generateHealthReportHtml(reportData) {
    const rd = reportData && typeof reportData === "object" ? reportData : {};
    const docName = String(rd.docName || "EasyEDA_Project");
    const generatedAt = String(rd.generatedAt || new Date().toISOString().slice(0, 19).replace("T", " "));
    const summary = rd.boardSummary && typeof rd.boardSummary === "object" ? rd.boardSummary : {};
    const health = rd.health || computeBoardHealthScore({});
    const findings = Array.isArray(rd.findings) ? rd.findings : [];
    const savings = health.savings || { bomRmb: 0, microviaRmb: 0, totalRmb: 0 };
    const radarSvg = renderHealthRadarSvg(health);

    const rowsHtml = findings.length
      ? findings.map((f) => {
        const sev = String(f.sev || "WARN").toUpperCase();
        const sevCls = sev === "ERROR" ? "err" : (sev === "PASS" ? "ok" : (sev === "INFO" ? "info" : "warn"));
        return (
          "<tr>" +
          '<td><span class="tag ' + sevCls + '">' + escXml(sev) + "</span></td>" +
          '<td class="mono">' + escXml(f.dim || "-") + "</td>" +
          '<td class="mono">' + escXml(f.rule || "-") + "</td>" +
          '<td class="mono">' + escXml(f.target || "-") + "</td>" +
          "<td>" + escXml(f.msg || "-") + "</td>" +
          "</tr>"
        );
      }).join("")
      : '<tr><td colspan="5" style="color:#15803D;font-weight:600;">未检出阻断错误或警告项。</td></tr>';

    const basicSnapCount = Number(summary.basicPartCount || rd.basicPartCount || 0);
    const bomNote = basicSnapCount > 0
      ? ("仅统计已确认扩展库；内置离线快照覆盖 " + basicSnapCount + " 条常用基础库，未收录料号标为待核验且不计入误估，请以嘉立创下单页为准")
      : "仅统计已确认扩展库，未收录料号标为待核验，以嘉立创下单页实时判定为准";

    const dimCells = (health.dimensions || []).map((d) =>
      "<tr><td>" + escXml(d.label) + '</td><td class="mono" style="text-align:right;font-weight:700;">' + escXml(d.score) + " / 100</td></tr>"
    ).join("");

    return (
      '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"/>' +
      "<title>硬件体检报告 - " + escXml(docName) + "</title>" +
      "<style>" +
      "*{box-sizing:border-box}body{margin:0;background:#FAFAFA;color:#18181B;font-family:'Microsoft YaHei UI','PingFang SC',sans-serif;font-size:13px;line-height:1.55}" +
      ".page{max-width:960px;margin:24px auto;background:#FFFFFF;border:1px solid #E4E4E7;border-radius:8px;padding:28px 32px}" +
      ".head{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:1px solid #E4E4E7;padding-bottom:14px;margin-bottom:20px}" +
      ".head h1{margin:0;font-size:20px;font-weight:700;letter-spacing:-0.01em}" +
      ".meta{font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#71717A;text-align:right}" +
      ".grid{display:grid;grid-template-columns:300px 1fr;gap:20px;align-items:center;margin-bottom:20px}" +
      ".score-box{display:flex;align-items:baseline;gap:10px;margin-bottom:10px}" +
      ".score-num{font-family:ui-monospace,Consolas,monospace;font-size:42px;font-weight:700;line-height:1}" +
      ".grade{font-family:ui-monospace,Consolas,monospace;font-size:15px;font-weight:700;padding:3px 10px;border-radius:4px;border:1px solid #D4D4D8;background:#F4F4F5}" +
      ".kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:14px}" +
      ".kpi{border:1px solid #E4E4E7;border-radius:6px;padding:10px 12px;background:#FAFAFA}" +
      ".kpi .lbl{font-size:11.5px;color:#71717A}.kpi .val{font-family:ui-monospace,Consolas,monospace;font-size:16px;font-weight:700;margin-top:2px}" +
      "table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}" +
      "th,td{border-bottom:1px solid #E4E4E7;padding:7px 9px;text-align:left;vertical-align:top}" +
      "th{background:#F4F4F5;color:#52525B;font-weight:700}" +
      ".mono{font-family:ui-monospace,Consolas,monospace}" +
      ".tag{display:inline-block;font-family:ui-monospace,Consolas,monospace;font-size:11px;font-weight:700;padding:1px 6px;border-radius:4px;border:1px solid #E4E4E7}" +
      ".tag.err{color:#DC2626;background:#FEF2F2;border-color:#FECACA}" +
      ".tag.warn{color:#B45309;background:#FFFBEB;border-color:#FDE68A}" +
      ".tag.info{color:#1D4ED8;background:#EFF6FF;border-color:#BFDBFE}" +
      ".tag.ok{color:#15803D;background:#F0FDF4;border-color:#BBF7D0}" +
      ".foot{margin-top:24px;padding-top:12px;border-top:1px solid #E4E4E7;display:flex;justify-content:space-between;font-size:11.5px;color:#71717A}" +
      "@media print{body{background:#FFFFFF}.page{margin:0;border:none;border-radius:0;max-width:none;padding:16px}}" +
      "</style></head><body><div class='page'>" +
      "<div class='head'><div><h1>AgentEDA-Flow 整板硬件健康体检报告</h1>" +
      "<div style='color:#71717A;font-size:12px;margin-top:4px;'>工程文档：" + escXml(docName) + "</div></div>" +
      "<div class='meta'>生成时间：" + escXml(generatedAt) + "<br/>离线单文件报告 · 可直接打印或另存 PDF</div></div>" +
      "<div class='grid'><div>" + radarSvg + "</div><div>" +
      "<div class='score-box'><span class='score-num'>" + escXml(health.score) + "</span><span style='color:#71717A'>/ 100</span><span class='grade'>" + escXml(health.grade) + "</span></div>" +
      "<div class='kpis'>" +
      "<div class='kpi'><div class='lbl'>板框尺寸</div><div class='val'>" + escXml(summary.outline || "-") + "</div></div>" +
      "<div class='kpi'><div class='lbl'>层数 / 器件</div><div class='val'>" + escXml((summary.layers ? summary.layers + "L" : "-") + " / " + (summary.components != null ? summary.components : "-")) + "</div></div>" +
      "<div class='kpi'><div class='lbl'>预计可省费用</div><div class='val'>¥" + escXml(savings.totalRmb) + "</div></div>" +
      "</div>" +
      "<table><thead><tr><th>评估维度</th><th style='text-align:right'>得分</th></tr></thead><tbody>" + dimCells + "</tbody></table>" +
      "</div></div>" +
      "<h2 style='font-size:14px;margin:18px 0 6px;'>成本节省估算明细</h2>" +
      "<table><thead><tr><th>省费项</th><th>估算金额</th><th>依据</th></tr></thead><tbody>" +
      "<tr><td>SMT 基础库替代</td><td class='mono'>¥" + escXml(savings.bomRmb) + "</td><td>" + escXml(bomNote) + "</td></tr>" +
      "<tr><td>收费微孔改免费孔</td><td class='mono'>¥" + escXml(savings.microviaRmb) + "</td><td>小于 12/20 mil 微孔升级为 24.2/12.1 mil</td></tr>" +
      "<tr><td><strong>合计预计节省</strong></td><td class='mono'><strong>¥" + escXml(savings.totalRmb) + "</strong></td><td>仅供参考，以嘉立创实时计价为准</td></tr>" +
      "</tbody></table>" +
      "<h2 style='font-size:14px;margin:18px 0 6px;'>体检问题明细（共 " + findings.length + " 项）</h2>" +
      "<table><thead><tr><th>级别</th><th>维度</th><th>规则</th><th>目标</th><th>说明与建议</th></tr></thead><tbody>" + rowsHtml + "</tbody></table>" +
      "<div class='foot'><span>AgentEDA-Flow Companion v4.0.1 · Jeason Liu (@linxi27667) · MIT</span>" +
      "<span class='mono'>github.com/linxi27667/agent-eda-flow</span></div>" +
      "</div></body></html>"
    );
  }

  // -------------------------------------------------------------------------
  // 12. Chat Cabin Safe Markdown Renderer & Clickable Ref Chips
  // -------------------------------------------------------------------------
  const CHAT_REF_RE = /\b((?:U|R|C|L|D|Q|J|CN|JP|TB|SW|LED|X|Y|F|FB|RLY|TVS|TP)\d+)\b/g;

  function extractRefsFromText(text) {
    const out = [];
    const seen = new Set();
    const raw = String(text || "");
    let m;
    CHAT_REF_RE.lastIndex = 0;
    while ((m = CHAT_REF_RE.exec(raw)) !== null) {
      const ref = m[1];
      if (!seen.has(ref)) {
        seen.add(ref);
        out.push(ref);
        if (out.length >= 24) break;
      }
    }
    return out;
  }

  function decorateInlineRefs(escapedLine) {
    return escapedLine.replace(
      /\b((?:U|R|C|L|D|Q|J|CN|JP|TB|SW|LED|X|Y|F|FB|RLY|TVS|TP)\d+)\b/g,
      '<button type="button" class="ref-chip" data-ref="$1">$1</button>'
    );
  }

  function renderSafeMarkdownLite(text) {
    const raw = String(text || "");
    if (!raw) return "";
    // 1. Pull fenced code blocks out before any inline formatting
    const codeBlocks = [];
    const withPlaceholders = raw.replace(/```[^\n]*\n?([\s\S]*?)```/g, function (_all, code) {
      const idx = codeBlocks.length;
      codeBlocks.push('<pre class="chat-code"><code>' + escXml(code.replace(/\n$/, "")) + "</code></pre>");
      return "\u0000CODEBLOCK_" + idx + "\u0000";
    });

    const lines = withPlaceholders.split(/\r?\n/);
    const out = [];
    let inList = false;
    let bqLines = [];
    function flushBq() {
      if (bqLines.length) {
        out.push('<div class="chat-callout">' + bqLines.join("<br/>") + "</div>");
        bqLines = [];
      }
    }

    function formatInline(segment) {
      // Split inline code spans so designators inside `code` remain clean monospace chips
      const parts = String(segment).split(/(`[^`]+`)/g);
      return parts.map((part) => {
        if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
          return '<code class="chat-inline">' + escXml(part.slice(1, -1)) + "</code>";
        }
        let escaped = escXml(part);
        escaped = escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
        return decorateInlineRefs(escaped);
      }).join("");
    }

    for (const line of lines) {
      const cbMatch = line.match(/^\u0000CODEBLOCK_(\d+)\u0000$/);
      if (cbMatch) {
        flushBq();
        if (inList) { out.push("</ul>"); inList = false; }
        out.push(codeBlocks[Number(cbMatch[1])] || "");
        continue;
      }
      const trimmed = line.trim();
      if (!trimmed) {
        flushBq();
        if (inList) { out.push("</ul>"); inList = false; }
        continue;
      }
      const bqMatch = trimmed.match(/^>\s*(.+)$/);
      if (bqMatch) {
        if (inList) { out.push("</ul>"); inList = false; }
        bqLines.push(formatInline(bqMatch[1]));
        continue;
      }
      flushBq();
      const hMatch = trimmed.match(/^#{1,3}\s+(.+)$/);
      if (hMatch) {
        if (inList) { out.push("</ul>"); inList = false; }
        out.push('<div class="chat-h">' + formatInline(hMatch[1]) + "</div>");
        continue;
      }
      const liMatch = trimmed.match(/^[-*]\s+(.+)$/);
      if (liMatch) {
        if (!inList) { out.push('<ul class="chat-ul">'); inList = true; }
        out.push("<li>" + formatInline(liMatch[1]) + "</li>");
        continue;
      }
      if (inList) { out.push("</ul>"); inList = false; }
      out.push('<p class="chat-p">' + formatInline(trimmed) + "</p>");
    }
    flushBq();
    if (inList) out.push("</ul>");
    return out.join("");
  }

  // -------------------------------------------------------------------------
  // 13. Floating Cursor-Style AI Copilot Engine (Presets, Tools, Parser,
  //     Deterministic Placement & 45-degree Trace Planners)
  // -------------------------------------------------------------------------
  const LLM_PRESETS = [
    {
      id: "hualong",
      label: "华龙算力 (DeepSeek 百亿补贴)",
      baseUrl: "https://api.hualong-ai.com/v1",
      model: "cn:deepseek-v4.1-flash",
      note: "无 CORS 头，推荐使用「本机代理」模式",
    },
    {
      id: "deepseek",
      label: "DeepSeek 官方",
      baseUrl: "https://api.deepseek.com/v1",
      model: "deepseek-chat",
      note: "推荐直连，支持 Function Calling",
    },
    {
      id: "qwen",
      label: "阿里云通义千问 (Qwen)",
      baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      model: "qwen-plus",
      note: "OpenAI 兼容接口",
    },
    {
      id: "glm",
      label: "智谱 GLM",
      baseUrl: "https://open.bigmodel.cn/api/paas/v4",
      model: "glm-4-plus",
      note: "OpenAI 兼容接口",
    },
    {
      id: "kimi",
      label: "Moonshot Kimi",
      baseUrl: "https://api.moonshot.cn/v1",
      model: "moonshot-v1-auto",
      note: "OpenAI 兼容接口",
    },
    {
      id: "openrouter",
      label: "OpenRouter",
      baseUrl: "https://openrouter.ai/api/v1",
      model: "deepseek/deepseek-chat-v3-0324",
      note: "支持浏览器 CORS 直连",
    },
    {
      id: "custom",
      label: "自定义 OpenAI 兼容 / 华龙 / 中转站",
      baseUrl: "",
      model: "",
      note: "无 CORS 时请切至「本机代理」模式",
    },
  ];

  function buildLlmEndpointUrl(baseUrl) {
    const raw = String(baseUrl || "").trim();
    if (!raw) {
      return { ok: false, url: "", reason: "API 地址不能为空" };
    }
    if (!/^https?:\/\//i.test(raw)) {
      return { ok: false, url: "", reason: "API 地址必须以 http:// 或 https:// 开头" };
    }
    const clean = raw.replace(/\/+$/, "");
    if (!/^https?:\/\/[^/\s]+/i.test(clean)) {
      return { ok: false, url: "", reason: "API 地址域名无效" };
    }
    const url = /\/chat\/completions$/i.test(clean)
      ? clean
      : clean + "/chat/completions";
    return { ok: true, url };
  }

  const LOCAL_SURGICAL_TOOLS = [
    {
      type: "function",
      function: {
        name: "run_drc_and_dfm_audit",
        description: "离线执行当前 PCB 实时 DRC 与 DFM/省费体检（收费微孔<0.30mm、倒置丝印、板框尺寸）。",
        parameters: {
          type: "object",
          properties: {
            include_bom: { type: "boolean", description: "是否同时检查基础库可替省费项，默认 true" },
          },
        },
      },
    },
    {
      type: "function",
      function: {
        name: "apply_safe_fixes",
        description: "执行安全可撤回的局域工艺修复：fix_microvias、fix_silkscreen、add_stitch_vias、add_keepout、inject_impedance_rules、label_header_pins。",
        parameters: {
          type: "object",
          properties: {
            actions: {
              type: "array",
              items: {
                type: "string",
                enum: [
                  "fix_microvias",
                  "fix_silkscreen",
                  "add_stitch_vias",
                  "add_keepout",
                  "inject_impedance_rules",
                  "label_header_pins",
                ],
              },
            },
            stackup: { type: "string" },
          },
          required: ["actions"],
        },
      },
    },
    {
      type: "function",
      function: {
        name: "highlight_and_locate",
        description: "在嘉立创 EDA 画布上高亮选中并平移缩放定位到指定位号、网络或坐标(mil)。",
        parameters: {
          type: "object",
          properties: {
            designators: { type: "array", items: { type: "string" } },
            net: { type: "string" },
            x_mil: { type: "number" },
            y_mil: { type: "number" },
          },
        },
      },
    },
    {
      type: "function",
      function: {
        name: "inspect_schematic_and_export_pins",
        description: "扫描当前原理图网表检查单端悬空网、拼写相似错误，并生成 C11 board_pins.h 引脚头文件。",
        parameters: {
          type: "object",
          properties: {
            export_header: { type: "boolean" },
          },
        },
      },
    },
    {
      type: "function",
      function: {
        name: "sync_epro2_to_engine",
        description: "将当前打开的嘉立创工程导出为 .epro2 副本上传至本机 AgentEDA-Flow 引擎，用于深度审计或配合 signal / draw-sch / draw-pcb 自主绘改。",
        parameters: { type: "object", properties: {} },
      },
    },
    {
      type: "function",
      function: {
        name: "import_epro2_from_engine",
        description: "从本机 AgentEDA-Flow 引擎导回新生成的 .epro2 工程副本并在嘉立创 EDA 中打开复核（不覆盖源工程）。",
        parameters: {
          type: "object",
          properties: {
            open_doc: { type: "string", enum: ["pcb", "sch"] },
          },
        },
      },
    },
  ];

  const ENGINE_TOOL_LABELS = {
    studio_ask_user: "发起结构化追问",
    studio_emit_plan_gate: "提交方案计划门",
    studio_ledger_update: "更新需求账本",
    studio_selection_update: "更新选型记录",
    studio_part_fact_query: "检索器件实证库",
    studio_part_fact_save: "沉淀器件实证",
    studio_datasheet_slice: "切片查询数据手册",
    eda_get_roadmap: "检查工程进度与路线图",
    eda_detect_env: "检测本机 EDA 工具链",
    eda_init_workspace: "初始化隔离工程目录",
    eda_blocks_list: "浏览已验证 EMC 电路块",
    eda_block_show: "查看电路块拓扑",
    eda_parts_search: "检索立创基础库器件",
    eda_lcsc_pins: "核验真实物理脚序",
    eda_calc_impedance: "计算嘉立创叠层阻抗",
    eda_pinmux_check: "校验 MCU PinMux 合法性",
    eda_audit_netlist: "审计原理图网表电气规则",
    eda_solve_physics: "校核功率/热/浪涌降额",
    eda_signal_trace: "信号跨网与支路追查 (signal)",
    eda_draw_sch: "显式几何原理图绘改 (draw-sch)",
    eda_draw_pcb: "显式几何 PCB 补丁落笔 (draw-pcb)",
    eda_plan_init: "PCB 架构与分区规划（历史参考）",
    eda_sch_build: "Carbon-A4 原理图编译（历史模板·推荐 draw-sch）",
    eda_sch_patch: "原理图增量 ECO 补丁",
    eda_sch_panel: "生成右侧红字布局建议面板",
    eda_sch_audit: "原理图 9 门禁视觉审计",
    eda_pcb_place: "规则驱动模块化布局（历史冻结·改用 draw-pcb）",
    eda_pcb_route: "纯自研多层 45° 规则布线（历史冻结·改用 draw-pcb）",
    eda_pcb_pour_and_fanout: "执行扇出与规范铺铜",
    eda_ground_stitch: "无冲突缝合地孔",
    eda_keepout_gen: "生成晶振/电感禁铺与铣槽",
    eda_pcb_silk_align: "零压盘丝印对齐",
    eda_audit_power_integrity: "IPC-2152 电源完整性审计",
    eda_pcb_audit: "PCB 15+ 门禁工业审计",
    eda_render_lens: "渲染 PCB 局部透视 SVG",
    eda_client_verify: "嘉立创原生 DRC 闭环验证",
    eda_client_project: "同步工程到工作区",
    eda_client_open: "在嘉立创中打开工程",
    eda_tapeout_signoff: "4 源投板签核核验",
    eda_export_handoff: "导出固件交接包",
  };

  function formatEngineToolLabel(toolName) {
    const k = String(toolName || "").trim();
    return ENGINE_TOOL_LABELS[k] || k || "引擎工具";
  }

  function _safeJsonParse(str) {
    if (str && typeof str === "object") return str;
    try {
      return JSON.parse(String(str || "{}"));
    } catch (_e) {
      return {};
    }
  }

  function parseLlmResponse(rawResponse) {
    const raw = rawResponse && typeof rawResponse === "object" ? rawResponse : {};
    const choice = Array.isArray(raw.choices) && raw.choices[0] ? raw.choices[0] : {};
    const msg = choice.message && typeof choice.message === "object" ? choice.message : {};
    let content = typeof msg.content === "string"
      ? msg.content
      : (Array.isArray(msg.content) ? msg.content.map((p) => (p && p.text) || "").join("") : "");
    const toolCalls = [];

    if (Array.isArray(msg.tool_calls)) {
      msg.tool_calls.forEach((tc, idx) => {
        if (!tc || typeof tc !== "object") return;
        const fn = tc.function && typeof tc.function === "object" ? tc.function : {};
        const name = String(fn.name || tc.name || "").trim();
        if (!name) return;
        toolCalls.push({
          id: String(tc.id || ("call_" + idx)),
          name,
          args: _safeJsonParse(fn.arguments != null ? fn.arguments : tc.arguments),
        });
      });
    }

    // Fallback for OpenAI-compatible models emitting fenced ```tool_call JSON blocks
    if (!toolCalls.length && content) {
      const re = /```tool_call\s*([\s\S]*?)```/gi;
      let m;
      let idx = 0;
      let stripped = content;
      while ((m = re.exec(content)) !== null) {
        const parsed = _safeJsonParse(m[1].trim());
        const name = String(parsed.name || "").trim();
        if (name) {
          toolCalls.push({
            id: "fence_" + idx,
            name,
            args: parsed.arguments && typeof parsed.arguments === "object" ? parsed.arguments : (parsed.args || {}),
          });
          stripped = stripped.replace(m[0], "");
          idx += 1;
        }
      }
      content = stripped.trim();
    }

    return {
      content: String(content || "").trim(),
      toolCalls,
      usage: raw.usage || null,
      finishReason: choice.finish_reason || null,
    };
  }

  // -------------------------------------------------------------------------
  // 13. Charter-Compliant Single-Fact-Contract Validation & Realtime RPC Core
  // -------------------------------------------------------------------------
  const ALLOWED_PLUGIN_RPC_METHODS = Object.freeze([
    "jlc_search",
    "jlc_batch_resolve",
    "canvas_inspect_board",
    "canvas_query_signal",
    "canvas_highlight_nets",
    "canvas_capture_viewport",
    "canvas_apply_explicit_patch",
  ]);

  const HEX_COLOR_RE = /^#[0-9a-fA-F]{6}$/;
  const PIN_REF_RE = /^([A-Za-z][A-Za-z0-9_-]*)\.([A-Za-z0-9_+-]+)$/;

  function roundMil(val) {
    return Math.round(Number(val) * 1000) / 1000;
  }

  function roundDeg(val) {
    let a = Math.round(Number(val) * 100) / 100;
    a = ((a % 360) + 360) % 360;
    return Math.round(a * 100) / 100;
  }

  function _isPlainObj(v) {
    return Boolean(v) && typeof v === "object" && !Array.isArray(v);
  }

  function _isFiniteNumber(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function getViaRuleLimits(layerCount) {
    const lc = Number.isInteger(layerCount) && layerCount > 0 ? layerCount : 4;
    if (lc >= 6) {
      return {
        layerCount: lc,
        minOdMil: 14,
        minDrillMil: 8,
        policy: "6L+ BGA VIPPO (>=14/8 mil)",
      };
    }
    return {
      layerCount: lc,
      minOdMil: 24,
      minDrillMil: 12,
      policy: "<=4L standard through-via (>=24/12 mil)",
    };
  }

  function normalizeCopperLayers(rawLayers, layerCount) {
    const out = [];
    const seen = new Set();
    if (Array.isArray(rawLayers)) {
      for (const item of rawLayers) {
        let lid = NaN;
        let name = "";
        let role = "";
        if (typeof item === "number") {
          lid = item;
        } else if (item && typeof item === "object") {
          lid = Number(
            item.layer_id != null
              ? item.layer_id
              : (item.id != null ? item.id : item.layerId)
          );
          name = String(item.name || item.layerName || "").trim();
          role = String(item.role || item.type || "").trim().toLowerCase();
        }
        if (!Number.isInteger(lid)) continue;
        if (!(lid === 1 || lid === 2 || (lid >= 15 && lid <= 46))) continue;
        if (seen.has(lid)) continue;
        seen.add(lid);
        if (!name) {
          name = lid === 1 ? "TopLayer" : (lid === 2 ? "BottomLayer" : ("Inner" + (lid - 14)));
        }
        if (!role) {
          role = lid === 1 ? "top" : (lid === 2 ? "bottom" : "inner");
        }
        out.push({ layer_id: lid, name, role });
      }
    }
    if (!out.length) {
      const lc = Math.max(2, Number.isInteger(layerCount) ? layerCount : 2);
      out.push({ layer_id: 1, name: "TopLayer", role: "top" });
      for (let i = 0; i < Math.max(0, lc - 2); i += 1) {
        out.push({ layer_id: 15 + i, name: "Inner" + (i + 1), role: "inner" });
      }
      out.push({ layer_id: 2, name: "BottomLayer", role: "bottom" });
    }
    const orderKey = (lid) => (lid === 1 ? 0 : (lid === 2 ? 999 : lid));
    out.sort((a, b) => orderKey(a.layer_id) - orderKey(b.layer_id));
    return out;
  }

  function hexToRgba(hex) {
    const s = String(hex || "").trim();
    if (!HEX_COLOR_RE.test(s)) return null;
    return {
      r: parseInt(s.slice(1, 3), 16),
      g: parseInt(s.slice(3, 5), 16),
      b: parseInt(s.slice(5, 7), 16),
      alpha: 1,
    };
  }

  function _normalizeBoardLookupMap(entries, idFieldCandidates) {
    const map = new Map();
    if (!entries) return map;
    if (Array.isArray(entries)) {
      for (const item of entries) {
        if (!item || typeof item !== "object") continue;
        let key = "";
        for (const f of idFieldCandidates) {
          if (item[f] != null && String(item[f]).trim()) {
            key = String(item[f]).trim();
            break;
          }
        }
        if (key) map.set(key, item);
      }
      return map;
    }
    if (_isPlainObj(entries)) {
      for (const [k, v] of Object.entries(entries)) {
        if (String(k).trim()) map.set(String(k).trim(), _isPlainObj(v) ? v : {});
      }
    }
    return map;
  }

  function _findCloseNetHint(targetNet, allNets) {
    const low = String(targetNet || "").toLowerCase();
    const hits = [];
    for (const n of allNets) {
      if (n.toLowerCase() === low || levenshtein(n.toLowerCase(), low) <= 2) {
        hits.push(n);
        if (hits.length >= 4) break;
      }
    }
    return hits.length ? ("; did you mean [" + hits.join(", ") + "]") : "";
  }

  function preflightValidateCanvasEdit(boardMeta, editSpec) {
    const errors = [];
    const pushErr = (code, path, message, target) => {
      const e = { code, path, message };
      if (target !== undefined) e.target = target;
      errors.push(e);
    };

    const meta = _isPlainObj(boardMeta) ? boardMeta : {};
    if (meta.docType && String(meta.docType).toLowerCase() !== "pcb") {
      pushErr("ERR_INVALID_GEOMETRY", "$", "Active document must be PCB (got " + String(meta.docType) + ")");
    }

    const copperLayers = normalizeCopperLayers(meta.activeCopperLayers, meta.layerCount);
    const activeLayerIds = new Set(copperLayers.map((l) => l.layer_id));
    const effectiveLayerCount = Number.isInteger(meta.layerCount) && meta.layerCount > 0
      ? meta.layerCount
      : activeLayerIds.size;
    const viaLimits = getViaRuleLimits(effectiveLayerCount);

    const netSet = new Set();
    if (meta.nets instanceof Set) {
      meta.nets.forEach((n) => { if (String(n || "").trim()) netSet.add(String(n)); });
    } else if (Array.isArray(meta.nets)) {
      for (const n of meta.nets) {
        if (String(n || "").trim()) netSet.add(String(n));
      }
    }
    const sortedNets = Array.from(netSet).sort();

    const compMap = _normalizeBoardLookupMap(meta.components, ["designator", "ref", "id"]);
    const trackMap = _normalizeBoardLookupMap(meta.tracks, ["id", "primitiveId", "track_id"]);
    const viaMap = _normalizeBoardLookupMap(meta.vias, ["id", "primitiveId", "via_id"]);

    if (!_isPlainObj(editSpec)) {
      pushErr("ERR_INVALID_GEOMETRY", "$", "editSpec must be a plain JSON object");
      return { ok: false, errors, limits: viaLimits };
    }

    const ALLOWED_TOP_KEYS = new Set([
      "placements",
      "tracks",
      "vias",
      "colors",
      "remove_track_ids",
      "remove_via_ids",
      "dry_run",
    ]);
    for (const k of Object.keys(editSpec)) {
      if (!ALLOWED_TOP_KEYS.has(k)) {
        pushErr("ERR_UNKNOWN_FIELD", k, "Unknown top-level field: " + k, k);
      }
    }

    if (editSpec.dry_run !== undefined && typeof editSpec.dry_run !== "boolean") {
      pushErr("ERR_INVALID_GEOMETRY", "dry_run", "dry_run must be a boolean");
    }

    let actionCount = 0;

    // 1. placements
    if (editSpec.placements !== undefined) {
      if (!_isPlainObj(editSpec.placements)) {
        pushErr("ERR_INVALID_GEOMETRY", "placements", "placements must be a map of designator -> update object");
      } else {
        const ALLOWED_PLACE_KEYS = new Set(["pos_mil", "angle", "layer_id"]);
        for (const [ref, spec] of Object.entries(editSpec.placements)) {
          actionCount += 1;
          const basePath = "placements." + ref;
          if (!_isPlainObj(spec) || Object.keys(spec).length === 0) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Placement spec for " + ref + " must be a non-empty object", ref);
            continue;
          }
          for (const pk of Object.keys(spec)) {
            if (!ALLOWED_PLACE_KEYS.has(pk)) {
              pushErr("ERR_UNKNOWN_FIELD", basePath + "." + pk, "Unknown placement field: " + pk, ref);
            }
          }
          const existingComp = compMap.get(ref);
          if (!existingComp) {
            pushErr("ERR_UNKNOWN_OBJECT", basePath, "Unknown component designator: " + ref, ref);
          } else if (existingComp.locked === true) {
            pushErr("ERR_LOCKED_OBJECT", basePath, "Component is locked and cannot be moved: " + ref, ref);
          }
          if (spec.pos_mil !== undefined) {
            if (
              !Array.isArray(spec.pos_mil)
              || spec.pos_mil.length !== 2
              || !_isFiniteNumber(spec.pos_mil[0])
              || !_isFiniteNumber(spec.pos_mil[1])
            ) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + ".pos_mil", "pos_mil must be [x, y] finite numbers in mil", ref);
            }
          }
          if (spec.angle !== undefined && !_isFiniteNumber(spec.angle)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath + ".angle", "angle must be a finite number in degrees", ref);
          }
          if (spec.layer_id !== undefined) {
            if (!Number.isInteger(spec.layer_id) || (spec.layer_id !== 1 && spec.layer_id !== 2)) {
              pushErr("ERR_INVALID_LAYER", basePath + ".layer_id", "Placement layer_id must be 1 (Top) or 2 (Bottom), got " + String(spec.layer_id), ref);
            }
          }
        }
      }
    }

    // 2. tracks
    if (editSpec.tracks !== undefined) {
      if (!Array.isArray(editSpec.tracks)) {
        pushErr("ERR_INVALID_GEOMETRY", "tracks", "tracks must be an array");
      } else {
        const ALLOWED_TRACK_KEYS = new Set(["net", "layer_id", "width_mil", "points_mil"]);
        for (let i = 0; i < editSpec.tracks.length; i += 1) {
          actionCount += 1;
          const t = editSpec.tracks[i];
          const basePath = "tracks[" + i + "]";
          if (!_isPlainObj(t)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Track entry must be an object");
            continue;
          }
          for (const tk of Object.keys(t)) {
            if (!ALLOWED_TRACK_KEYS.has(tk)) {
              pushErr("ERR_UNKNOWN_FIELD", basePath + "." + tk, "Unknown track field: " + tk, tk);
            }
          }
          for (const reqK of ["net", "layer_id", "width_mil", "points_mil"]) {
            if (t[reqK] === undefined) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + "." + reqK, "Missing required track field: " + reqK);
            }
          }
          if (t.net !== undefined) {
            if (typeof t.net !== "string" || !t.net.trim()) {
              pushErr("ERR_UNKNOWN_NET", basePath + ".net", "Track net must be a non-empty exact net string");
            } else if (!netSet.has(t.net)) {
              pushErr("ERR_UNKNOWN_NET", basePath + ".net", "Unknown net '" + t.net + "'" + _findCloseNetHint(t.net, sortedNets), t.net);
            }
          }
          if (t.layer_id !== undefined) {
            if (!Number.isInteger(t.layer_id) || !activeLayerIds.has(t.layer_id)) {
              pushErr(
                "ERR_INVALID_LAYER",
                basePath + ".layer_id",
                "Invalid track layer_id " + String(t.layer_id) + "; active copper layers: [" + Array.from(activeLayerIds).join(", ") + "]",
                String(t.layer_id)
              );
            }
          }
          if (t.width_mil !== undefined) {
            if (!_isFiniteNumber(t.width_mil) || t.width_mil <= 0) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + ".width_mil", "width_mil must be a positive finite number");
            }
          }
          if (t.points_mil !== undefined) {
            if (!Array.isArray(t.points_mil) || t.points_mil.length < 2) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + ".points_mil", "points_mil must contain at least 2 [x, y] points");
            } else {
              let prevPt = null;
              for (let pi = 0; pi < t.points_mil.length; pi += 1) {
                const pt = t.points_mil[pi];
                if (!Array.isArray(pt) || pt.length !== 2 || !_isFiniteNumber(pt[0]) || !_isFiniteNumber(pt[1])) {
                  pushErr("ERR_INVALID_GEOMETRY", basePath + ".points_mil[" + pi + "]", "Point must be [x, y] finite numbers in mil");
                  prevPt = null;
                  continue;
                }
                const cur = [roundMil(pt[0]), roundMil(pt[1])];
                if (prevPt && cur[0] === prevPt[0] && cur[1] === prevPt[1]) {
                  pushErr("ERR_INVALID_GEOMETRY", basePath + ".points_mil[" + pi + "]", "Zero-length track segment at [" + cur[0] + ", " + cur[1] + "]");
                }
                prevPt = cur;
              }
            }
          }
        }
      }
    }

    // 3. vias
    if (editSpec.vias !== undefined) {
      if (!Array.isArray(editSpec.vias)) {
        pushErr("ERR_INVALID_GEOMETRY", "vias", "vias must be an array");
      } else {
        const ALLOWED_VIA_KEYS = new Set(["net", "pos_mil", "od_mil", "drill_mil"]);
        for (let i = 0; i < editSpec.vias.length; i += 1) {
          actionCount += 1;
          const v = editSpec.vias[i];
          const basePath = "vias[" + i + "]";
          if (!_isPlainObj(v)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Via entry must be an object");
            continue;
          }
          for (const vk of Object.keys(v)) {
            if (!ALLOWED_VIA_KEYS.has(vk)) {
              pushErr("ERR_UNKNOWN_FIELD", basePath + "." + vk, "Unknown via field: " + vk, vk);
            }
          }
          for (const reqK of ["net", "pos_mil", "od_mil", "drill_mil"]) {
            if (v[reqK] === undefined) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + "." + reqK, "Missing required via field: " + reqK);
            }
          }
          if (v.net !== undefined) {
            if (typeof v.net !== "string" || !v.net.trim()) {
              pushErr("ERR_UNKNOWN_NET", basePath + ".net", "Via net must be a non-empty exact net string");
            } else if (!netSet.has(v.net)) {
              pushErr("ERR_UNKNOWN_NET", basePath + ".net", "Unknown net '" + v.net + "'" + _findCloseNetHint(v.net, sortedNets), v.net);
            }
          }
          if (v.pos_mil !== undefined) {
            if (!Array.isArray(v.pos_mil) || v.pos_mil.length !== 2 || !_isFiniteNumber(v.pos_mil[0]) || !_isFiniteNumber(v.pos_mil[1])) {
              pushErr("ERR_INVALID_GEOMETRY", basePath + ".pos_mil", "Via pos_mil must be [x, y] finite numbers in mil");
            }
          }
          const odOk = v.od_mil !== undefined && _isFiniteNumber(v.od_mil) && v.od_mil > 0;
          const drillOk = v.drill_mil !== undefined && _isFiniteNumber(v.drill_mil) && v.drill_mil > 0;
          if (v.od_mil !== undefined && !odOk) {
            pushErr("ERR_INVALID_GEOMETRY", basePath + ".od_mil", "od_mil must be a positive finite number");
          }
          if (v.drill_mil !== undefined && !drillOk) {
            pushErr("ERR_INVALID_GEOMETRY", basePath + ".drill_mil", "drill_mil must be a positive finite number");
          }
          if (odOk && drillOk) {
            const od = roundMil(v.od_mil);
            const drill = roundMil(v.drill_mil);
            if (!(od > drill) || od < viaLimits.minOdMil || drill < viaLimits.minDrillMil) {
              pushErr(
                "ERR_VIA_UNDERSIZED",
                basePath,
                effectiveLayerCount + "L board requires via od_mil >= " + viaLimits.minOdMil + ", drill_mil >= " + viaLimits.minDrillMil + ", and od_mil > drill_mil (got " + od + "/" + drill + " mil)",
                v.net
              );
            }
          }
        }
      }
    }

    // 4. colors
    if (editSpec.colors !== undefined) {
      if (!_isPlainObj(editSpec.colors)) {
        pushErr("ERR_INVALID_GEOMETRY", "colors", "colors must be a map of netName -> '#RRGGBB'");
      } else {
        for (const [netName, hex] of Object.entries(editSpec.colors)) {
          actionCount += 1;
          const basePath = "colors." + netName;
          if (!netSet.has(netName)) {
            pushErr("ERR_UNKNOWN_NET", basePath, "Unknown net '" + netName + "'" + _findCloseNetHint(netName, sortedNets), netName);
          }
          if (typeof hex !== "string" || !HEX_COLOR_RE.test(hex)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Color must match #RRGGBB, got " + String(hex), netName);
          }
        }
      }
    }

    // 5. remove_track_ids
    if (editSpec.remove_track_ids !== undefined) {
      if (!Array.isArray(editSpec.remove_track_ids)) {
        pushErr("ERR_INVALID_GEOMETRY", "remove_track_ids", "remove_track_ids must be an array of track primitive IDs");
      } else {
        const seen = new Set();
        for (let i = 0; i < editSpec.remove_track_ids.length; i += 1) {
          actionCount += 1;
          const rid = editSpec.remove_track_ids[i];
          const basePath = "remove_track_ids[" + i + "]";
          if (typeof rid !== "string" || !rid.trim()) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Track ID must be a non-empty string");
            continue;
          }
          if (seen.has(rid)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Duplicate remove_track_ids entry: " + rid, rid);
            continue;
          }
          seen.add(rid);
          const tr = trackMap.get(rid);
          if (!tr) {
            pushErr("ERR_UNKNOWN_OBJECT", basePath, "Unknown track ID: " + rid, rid);
          } else {
            const trLayer = tr.layer_id != null ? tr.layer_id : tr.layer;
            if (trLayer != null && Number.isInteger(trLayer) && !activeLayerIds.has(trLayer)) {
              pushErr("ERR_INVALID_LAYER", basePath, "Track " + rid + " is on inactive layer " + trLayer, rid);
            }
            if (tr.locked === true) {
              pushErr("ERR_LOCKED_OBJECT", basePath, "Track is locked and cannot be deleted: " + rid, rid);
            }
          }
        }
      }
    }

    // 6. remove_via_ids
    if (editSpec.remove_via_ids !== undefined) {
      if (!Array.isArray(editSpec.remove_via_ids)) {
        pushErr("ERR_INVALID_GEOMETRY", "remove_via_ids", "remove_via_ids must be an array of via primitive IDs");
      } else {
        const seen = new Set();
        for (let i = 0; i < editSpec.remove_via_ids.length; i += 1) {
          actionCount += 1;
          const rid = editSpec.remove_via_ids[i];
          const basePath = "remove_via_ids[" + i + "]";
          if (typeof rid !== "string" || !rid.trim()) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Via ID must be a non-empty string");
            continue;
          }
          if (seen.has(rid)) {
            pushErr("ERR_INVALID_GEOMETRY", basePath, "Duplicate remove_via_ids entry: " + rid, rid);
            continue;
          }
          seen.add(rid);
          const via = viaMap.get(rid);
          if (!via) {
            pushErr("ERR_UNKNOWN_OBJECT", basePath, "Unknown via ID: " + rid, rid);
          } else if (via.locked === true) {
            pushErr("ERR_LOCKED_OBJECT", basePath, "Via is locked and cannot be deleted: " + rid, rid);
          }
        }
      }
    }

    if (actionCount === 0 && errors.length === 0) {
      pushErr("ERR_INVALID_GEOMETRY", "$", "No edit actions specified in editSpec");
    }

    return {
      ok: errors.length === 0,
      errors,
      limits: viaLimits,
    };
  }

  function validateSignalQueryParams(params) {
    const p = _isPlainObj(params) ? params : {};
    const errors = [];
    const ALLOWED = new Set(["nets", "pins"]);
    for (const k of Object.keys(p)) {
      if (!ALLOWED.has(k)) {
        errors.push({ code: "ERR_UNKNOWN_FIELD", path: k, message: "Unknown query field: " + k, target: k });
      }
    }
    const nets = [];
    const pins = [];
    if (p.nets !== undefined) {
      if (!Array.isArray(p.nets)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "nets", message: "nets must be an array of net names" });
      } else {
        for (let i = 0; i < p.nets.length; i += 1) {
          const s = typeof p.nets[i] === "string" ? p.nets[i].trim() : "";
          if (!s) errors.push({ code: "ERR_INVALID_GEOMETRY", path: "nets[" + i + "]", message: "Net name must be a non-empty string" });
          else if (!nets.includes(s)) nets.push(s);
        }
      }
    }
    if (p.pins !== undefined) {
      if (!Array.isArray(p.pins)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "pins", message: "pins must be an array of REF.PIN strings" });
      } else {
        for (let i = 0; i < p.pins.length; i += 1) {
          const s = typeof p.pins[i] === "string" ? p.pins[i].trim() : "";
          if (!PIN_REF_RE.test(s)) {
            errors.push({ code: "ERR_INVALID_GEOMETRY", path: "pins[" + i + "]", message: "Pin must match REF.PIN (e.g. U1.5), got " + String(p.pins[i]) });
          } else if (!pins.includes(s)) {
            pins.push(s);
          }
        }
      }
    }
    if (!nets.length && !pins.length && !errors.length) {
      errors.push({ code: "ERR_INVALID_GEOMETRY", path: "$", message: "Provide at least one net in nets[] or REF.PIN in pins[]" });
    }
    return { ok: errors.length === 0, errors, nets, pins };
  }

  function buildSignalQueryResult(boardData, params) {
    const val = validateSignalQueryParams(params);
    if (!val.ok) {
      return { ok: false, error: "INVALID_SIGNAL_QUERY", errors: val.errors };
    }
    const data = _isPlainObj(boardData) ? boardData : {};
    const allComps = Array.isArray(data.components) ? data.components : [];
    const allPads = Array.isArray(data.pads) ? data.pads : [];
    const allTracks = Array.isArray(data.tracks) ? data.tracks : [];
    const allVias = Array.isArray(data.vias) ? data.vias : [];
    const allRatlines = Array.isArray(data.ratlines) ? data.ratlines : [];

    const boardNetSet = new Set();
    if (Array.isArray(data.nets)) data.nets.forEach((n) => { if (n) boardNetSet.add(String(n)); });
    allPads.forEach((p) => { if (p && p.net) boardNetSet.add(String(p.net)); });
    allTracks.forEach((t) => { if (t && t.net) boardNetSet.add(String(t.net)); });
    allVias.forEach((v) => { if (v && v.net) boardNetSet.add(String(v.net)); });

    const targetNets = new Set();
    const unknownNets = [];
    const unknownPins = [];
    const matchedPinKeys = new Set();

    for (const net of val.nets) {
      if (boardNetSet.has(net)) targetNets.add(net);
      else unknownNets.push(net);
    }

    for (const pinSpec of val.pins) {
      const m = pinSpec.match(PIN_REF_RE);
      if (!m) {
        unknownPins.push(pinSpec);
        continue;
      }
      const refU = m[1].toUpperCase();
      const numStr = m[2];
      const hits = allPads.filter((pd) => {
        const pdRef = String(pd.designator || "").trim().toUpperCase();
        const pdNum = String(pd.pad_num != null ? pd.pad_num : (pd.padNumber != null ? pd.padNumber : pd.number || "")).trim();
        return pdRef === refU && pdNum === numStr;
      });
      if (!hits.length) {
        unknownPins.push(pinSpec);
      } else {
        for (const h of hits) {
          matchedPinKeys.add(refU + "." + numStr);
          if (h.net) targetNets.add(String(h.net));
        }
      }
    }

    const compRefsNeeded = new Set();
    const pads = [];
    for (const pd of allPads) {
      const ref = String(pd.designator || "").trim();
      const num = String(pd.pad_num != null ? pd.pad_num : (pd.padNumber != null ? pd.padNumber : pd.number || "")).trim();
      const net = String(pd.net || "");
      if (targetNets.has(net) || matchedPinKeys.has(ref.toUpperCase() + "." + num)) {
        if (ref) compRefsNeeded.add(ref.toUpperCase());
        pads.push({
          pin: ref ? (ref + "." + num) : num,
          designator: ref,
          pad_num: num,
          primitive_id: String(pd.primitive_id || pd.primitiveId || pd.id || ""),
          net,
          layer_id: Number(pd.layer_id != null ? pd.layer_id : (pd.layer != null ? pd.layer : 1)),
          x_mil: roundMil(pd.x_mil != null ? pd.x_mil : pd.x),
          y_mil: roundMil(pd.y_mil != null ? pd.y_mil : pd.y),
        });
      }
    }

    const components = [];
    for (const c of allComps) {
      const ref = String(c.designator || "").trim();
      if (!ref || !compRefsNeeded.has(ref.toUpperCase())) continue;
      components.push({
        designator: ref,
        primitive_id: String(c.primitive_id || c.primitiveId || c.id || ""),
        pos_mil: [roundMil(c.x_mil != null ? c.x_mil : c.x), roundMil(c.y_mil != null ? c.y_mil : c.y)],
        angle: roundDeg(c.angle != null ? c.angle : (c.rotation != null ? c.rotation : 0)),
        layer_id: Number(c.layer_id != null ? c.layer_id : (c.layer != null ? c.layer : 1)),
        locked: Boolean(c.locked),
        footprint: String(c.footprint || ""),
        value: String(c.value || c.name || ""),
      });
    }

    const tracks = [];
    for (const tr of allTracks) {
      const net = String(tr.net || "");
      if (!targetNets.has(net)) continue;
      tracks.push({
        primitive_id: String(tr.primitive_id || tr.primitiveId || tr.id || ""),
        net,
        layer_id: Number(tr.layer_id != null ? tr.layer_id : (tr.layer != null ? tr.layer : 1)),
        width_mil: roundMil(tr.width_mil != null ? tr.width_mil : (tr.lineWidth != null ? tr.lineWidth : tr.width)),
        points_mil: Array.isArray(tr.points_mil)
          ? tr.points_mil.map((pt) => [roundMil(pt[0]), roundMil(pt[1])])
          : [
              [roundMil(tr.x1 != null ? tr.x1 : tr.startX), roundMil(tr.y1 != null ? tr.y1 : tr.startY)],
              [roundMil(tr.x2 != null ? tr.x2 : tr.endX), roundMil(tr.y2 != null ? tr.y2 : tr.endY)],
            ],
        locked: Boolean(tr.locked),
      });
    }

    const vias = [];
    for (const v of allVias) {
      const net = String(v.net || "");
      if (!targetNets.has(net)) continue;
      vias.push({
        primitive_id: String(v.primitive_id || v.primitiveId || v.id || ""),
        net,
        pos_mil: [roundMil(v.x_mil != null ? v.x_mil : v.x), roundMil(v.y_mil != null ? v.y_mil : v.y)],
        od_mil: roundMil(v.od_mil != null ? v.od_mil : (v.diameter != null ? v.diameter : v.via_d)),
        drill_mil: roundMil(v.drill_mil != null ? v.drill_mil : (v.holeDiameter != null ? v.holeDiameter : v.hole_d)),
        locked: Boolean(v.locked),
      });
    }

    const ratlines = [];
    for (const rl of allRatlines) {
      const net = String(rl.net || "");
      if (!targetNets.has(net)) continue;
      ratlines.push({
        net,
        from_mil: [roundMil(rl.x1 != null ? rl.x1 : (rl.from_mil && rl.from_mil[0])), roundMil(rl.y1 != null ? rl.y1 : (rl.from_mil && rl.from_mil[1]))],
        to_mil: [roundMil(rl.x2 != null ? rl.x2 : (rl.to_mil && rl.to_mil[0])), roundMil(rl.y2 != null ? rl.y2 : (rl.to_mil && rl.to_mil[1]))],
        from_pin: String(rl.from_pin || ""),
        to_pin: String(rl.to_pin || ""),
      });
    }

    return {
      ok: true,
      doc_name: String(data.doc_name || data.docName || ""),
      requested: { nets: val.nets, pins: val.pins },
      resolved_nets: Array.from(targetNets).sort(),
      unknown_nets: unknownNets,
      unknown_pins: unknownPins,
      pads,
      components,
      tracks,
      vias,
      ratlines,
      units: { coords: "mil", angle: "ccw_deg" },
    };
  }

  function normalizeHighlightNetsSpec(spec, boardNets) {
    const s = _isPlainObj(spec) ? spec : {};
    const errors = [];
    const ALLOWED = new Set(["colors", "focus_refs", "bbox_mil", "clear"]);
    for (const k of Object.keys(s)) {
      if (!ALLOWED.has(k)) {
        errors.push({ code: "ERR_UNKNOWN_FIELD", path: k, message: "Unknown highlight field: " + k, target: k });
      }
    }
    const clear = s.clear === true;
    if (s.clear !== undefined && typeof s.clear !== "boolean") {
      errors.push({ code: "ERR_INVALID_GEOMETRY", path: "clear", message: "clear must be a boolean" });
    }

    const netSet = boardNets instanceof Set
      ? boardNets
      : (Array.isArray(boardNets) ? new Set(boardNets.map(String)) : null);
    const sortedNets = netSet ? Array.from(netSet).sort() : [];

    const colorGroups = [];
    if (s.colors !== undefined) {
      if (!_isPlainObj(s.colors)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "colors", message: "colors must be Record<'#RRGGBB', string[]>" });
      } else {
        for (const [hex, nets] of Object.entries(s.colors)) {
          if (!HEX_COLOR_RE.test(hex)) {
            errors.push({ code: "ERR_INVALID_GEOMETRY", path: "colors." + hex, message: "Color key must match #RRGGBB, got " + hex, target: hex });
            continue;
          }
          if (!Array.isArray(nets) || !nets.length) {
            errors.push({ code: "ERR_INVALID_GEOMETRY", path: "colors." + hex, message: "Color group must map to a non-empty array of net names", target: hex });
            continue;
          }
          const cleanNets = [];
          for (let i = 0; i < nets.length; i += 1) {
            const nm = typeof nets[i] === "string" ? nets[i].trim() : "";
            if (!nm) {
              errors.push({ code: "ERR_INVALID_GEOMETRY", path: "colors." + hex + "[" + i + "]", message: "Net name must be a non-empty string" });
              continue;
            }
            if (netSet && !netSet.has(nm)) {
              errors.push({ code: "ERR_UNKNOWN_NET", path: "colors." + hex + "[" + i + "]", message: "Unknown net '" + nm + "'" + _findCloseNetHint(nm, sortedNets), target: nm });
              continue;
            }
            if (!cleanNets.includes(nm)) cleanNets.push(nm);
          }
          if (cleanNets.length) {
            colorGroups.push({ hex: hex.toLowerCase(), rgba: hexToRgba(hex), nets: cleanNets });
          }
        }
      }
    }

    const focusRefs = [];
    if (s.focus_refs !== undefined) {
      if (!Array.isArray(s.focus_refs)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "focus_refs", message: "focus_refs must be an array of designators" });
      } else {
        for (const r of s.focus_refs) {
          const clean = String(r || "").trim();
          if (clean && !focusRefs.includes(clean)) focusRefs.push(clean);
        }
      }
    }

    let bboxMil = null;
    if (s.bbox_mil !== undefined) {
      if (!Array.isArray(s.bbox_mil) || s.bbox_mil.length !== 4 || !s.bbox_mil.every(_isFiniteNumber)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "bbox_mil", message: "bbox_mil must be [x1, y1, x2, y2] finite numbers in mil" });
      } else {
        const [x1, y1, x2, y2] = s.bbox_mil.map(roundMil);
        if (!(x2 > x1 && y2 > y1)) {
          errors.push({ code: "ERR_INVALID_GEOMETRY", path: "bbox_mil", message: "bbox_mil requires x2 > x1 and y2 > y1" });
        } else {
          bboxMil = [x1, y1, x2, y2];
        }
      }
    }

    if (!clear && !colorGroups.length && !focusRefs.length && !bboxMil && !errors.length) {
      errors.push({ code: "ERR_INVALID_GEOMETRY", path: "$", message: "Specify clear=true, colors, focus_refs, or bbox_mil" });
    }

    return {
      ok: errors.length === 0,
      errors,
      clear,
      colorGroups,
      focusRefs,
      bboxMil,
    };
  }

  function validateCaptureViewportParams(params) {
    const p = _isPlainObj(params) ? params : {};
    const errors = [];
    const ALLOWED = new Set(["bbox_mil", "focus_refs", "visible_layers", "restore_view"]);
    for (const k of Object.keys(p)) {
      if (!ALLOWED.has(k)) {
        errors.push({ code: "ERR_UNKNOWN_FIELD", path: k, message: "Unknown capture field: " + k, target: k });
      }
    }
    let bboxMil = null;
    if (p.bbox_mil !== undefined) {
      if (!Array.isArray(p.bbox_mil) || p.bbox_mil.length !== 4 || !p.bbox_mil.every(_isFiniteNumber)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "bbox_mil", message: "bbox_mil must be [x1, y1, x2, y2] finite numbers" });
      } else {
        const [x1, y1, x2, y2] = p.bbox_mil.map(roundMil);
        if (!(x2 > x1 && y2 > y1)) {
          errors.push({ code: "ERR_INVALID_GEOMETRY", path: "bbox_mil", message: "bbox_mil requires x2 > x1 and y2 > y1" });
        } else {
          bboxMil = [x1, y1, x2, y2];
        }
      }
    }
    const focusRefs = [];
    if (p.focus_refs !== undefined) {
      if (!Array.isArray(p.focus_refs)) {
        errors.push({ code: "ERR_INVALID_GEOMETRY", path: "focus_refs", message: "focus_refs must be an array of designators" });
      } else {
        for (const r of p.focus_refs) {
          const clean = String(r || "").trim();
          if (clean && !focusRefs.includes(clean)) focusRefs.push(clean);
        }
      }
    }
    let visibleLayers = null;
    if (p.visible_layers !== undefined) {
      if (!Array.isArray(p.visible_layers) || !p.visible_layers.every((x) => Number.isInteger(x) && x > 0)) {
        errors.push({ code: "ERR_INVALID_LAYER", path: "visible_layers", message: "visible_layers must be an array of positive integer layer IDs" });
      } else {
        visibleLayers = Array.from(new Set(p.visible_layers));
      }
    }
    if (p.restore_view !== undefined && typeof p.restore_view !== "boolean") {
      errors.push({ code: "ERR_INVALID_GEOMETRY", path: "restore_view", message: "restore_view must be a boolean" });
    }
    return {
      ok: errors.length === 0,
      errors,
      bboxMil,
      focusRefs,
      visibleLayers,
      restoreView: p.restore_view !== false,
    };
  }

  function computePatchReadbackDiff(beforeSnap, afterSnap, appliedPlan) {
    const before = _isPlainObj(beforeSnap) ? beforeSnap : {};
    const after = _isPlainObj(afterSnap) ? afterSnap : {};
    const plan = _isPlainObj(appliedPlan) ? appliedPlan : {};
    const mismatches = [];

    const afterComps = _normalizeBoardLookupMap(after.components, ["designator", "ref", "id"]);
    const afterTracks = _normalizeBoardLookupMap(after.tracks, ["id", "primitiveId", "primitive_id"]);
    const afterVias = _normalizeBoardLookupMap(after.vias, ["id", "primitiveId", "primitive_id"]);
    const beforeComps = _normalizeBoardLookupMap(before.components, ["designator", "ref", "id"]);

    const placements = {};
    for (const [ref, exp] of Object.entries(plan.placements || {})) {
      const actual = afterComps.get(ref);
      const prev = beforeComps.get(ref);
      if (!actual) {
        mismatches.push({ kind: "placement_missing", target: ref, message: "Component missing after write: " + ref });
        continue;
      }
      const ax = roundMil(actual.x_mil != null ? actual.x_mil : actual.x);
      const ay = roundMil(actual.y_mil != null ? actual.y_mil : actual.y);
      const aang = roundDeg(actual.angle != null ? actual.angle : actual.rotation);
      const alayer = Number(actual.layer_id != null ? actual.layer_id : actual.layer);
      const okX = Math.abs(ax - roundMil(exp.x_mil)) <= 0.05;
      const okY = Math.abs(ay - roundMil(exp.y_mil)) <= 0.05;
      const angDiff = Math.abs(((aang - roundDeg(exp.angle) + 540) % 360) - 180);
      const okAng = angDiff <= 0.1;
      const okLayer = alayer === Number(exp.layer_id);
      if (!okX || !okY || !okAng || !okLayer) {
        mismatches.push({
          kind: "placement_mismatch",
          target: ref,
          expected: exp,
          actual: { x_mil: ax, y_mil: ay, angle: aang, layer_id: alayer },
        });
      }
      placements[ref] = {
        before: prev ? {
          x_mil: roundMil(prev.x_mil != null ? prev.x_mil : prev.x),
          y_mil: roundMil(prev.y_mil != null ? prev.y_mil : prev.y),
          angle: roundDeg(prev.angle != null ? prev.angle : prev.rotation),
          layer_id: Number(prev.layer_id != null ? prev.layer_id : prev.layer),
        } : null,
        after: { x_mil: ax, y_mil: ay, angle: aang, layer_id: alayer },
        verified: okX && okY && okAng && okLayer,
      };
    }

    const addedTrackIds = Array.isArray(plan.added_track_ids) ? plan.added_track_ids : [];
    for (const tid of addedTrackIds) {
      if (!afterTracks.has(tid)) {
        mismatches.push({ kind: "track_missing", target: tid, message: "Created track missing on readback: " + tid });
      }
    }
    const addedViaIds = Array.isArray(plan.added_via_ids) ? plan.added_via_ids : [];
    for (const vid of addedViaIds) {
      if (!afterVias.has(vid)) {
        mismatches.push({ kind: "via_missing", target: vid, message: "Created via missing on readback: " + vid });
      }
    }
    const removedTrackIds = Array.isArray(plan.removed_track_ids) ? plan.removed_track_ids : [];
    for (const tid of removedTrackIds) {
      if (afterTracks.has(tid)) {
        mismatches.push({ kind: "track_still_present", target: tid, message: "Deleted track still present on readback: " + tid });
      }
    }
    const removedViaIds = Array.isArray(plan.removed_via_ids) ? plan.removed_via_ids : [];
    for (const vid of removedViaIds) {
      if (afterVias.has(vid)) {
        mismatches.push({ kind: "via_still_present", target: vid, message: "Deleted via still present on readback: " + vid });
      }
    }

    return {
      matched: mismatches.length === 0,
      mismatches,
      placements,
      added_track_ids: addedTrackIds,
      added_via_ids: addedViaIds,
      removed_track_ids: removedTrackIds,
      removed_via_ids: removedViaIds,
      colors: plan.colors || {},
    };
  }

  function mapStudioActionToRpc(action, params) {
    const act = String(action || "").trim();
    const p = _isPlainObj(params) ? params : {};
    if (act === "highlight_locate") {
      const refs = Array.isArray(p.refs) ? p.refs.map((r) => String(r || "").trim()).filter(Boolean) : [];
      const rpcParams = {};
      if (refs.length) rpcParams.focus_refs = refs;
      if (_isPlainObj(p.colors)) rpcParams.colors = p.colors;
      if (Array.isArray(p.bbox_mil)) rpcParams.bbox_mil = p.bbox_mil;
      if (p.clear === true) rpcParams.clear = true;
      return { ok: true, method: "canvas_highlight_nets", params: rpcParams };
    }
    return { ok: false, error: "Action '" + act + "' is an offline toolbox action without direct canvas RPC mapping" };
  }

  function isFromScratchDesignPrompt(text) {
    const t = String(text || "").trim();
    if (!t) return false;
    if (/(当前板|当前工程|改一下|优化当前|重排|重布|体检|审计|检查一下|导出)/i.test(t) && !/(从零|新建|重新画|画一个|画一块|设计一款)/.test(t)) {
      return false;
    }
    return /(从零|新建.*板|画一个|画一块|设计一款|核心板|开发板|最小系统)/i.test(t);
  }

  function shouldStartNewEngineProject(text, intentId, currentProjectId) {
    if (intentId === "engine_build_demo") return true;
    if (intentId) return false;
    const t = String(text || "").trim();
    if (!t) return false;
    const negatedNew = /(?:勿|不要|别|不|禁止|无需|不用)\s*(?:从零|新建|重新开始|重新画|另起)/i.test(t);
    if (!negatedNew && /(从零|新建.*工程|新建.*板|重新开始|重新画|另起)/i.test(t)) return true;
    return !currentProjectId && isFromScratchDesignPrompt(t);
  }

  function formatUsageBadge(data) {
    const d = data && typeof data === "object" ? data : {};
    const tot = Number(d.total_tokens) || (
      (Number(d.prompt_tokens) || 0)
      + (Number(d.input_tokens) || 0)
      + (Number(d.cache_read_tokens) || 0)
      + (Number(d.completion_tokens) || 0)
      + (Number(d.output_tokens) || 0)
    );
    const cost = Number(d.cost_cny);
    const parts = [];
    if (tot > 0) parts.push(tot.toLocaleString() + " tok");
    if (Number.isFinite(cost) && cost > 0) parts.push("¥" + cost.toFixed(cost < 0.01 ? 4 : 3));
    return parts.join(" · ");
  }

  function formatProfileOptionLabel(prof) {
    const p = prof && typeof prof === "object" ? prof : {};
    const name = String(p.name || p.id || "默认档位").trim();
    const model = String(p.model || "").trim();
    if (!model) return name;
    return name + " (" + model + ")";
  }

  // -------------------------------------------------------------------------
  // Sticky-Bottom Scroll State Machine (prevents jumping when user scrolls up)
  // -------------------------------------------------------------------------
  function createStickyScrollState(thresholdPx) {
    const thresh = Number.isFinite(Number(thresholdPx)) ? Math.max(8, Number(thresholdPx)) : 40;
    let pinned = true;
    return {
      isPinned() { return pinned; },
      shouldAutoScroll() { return pinned; },
      pin() { pinned = true; },
      unpin() { pinned = false; },
      onUserWheelUp() { pinned = false; },
      onScroll(scrollTop, scrollHeight, clientHeight) {
        const st = Number(scrollTop) || 0;
        const sh = Number(scrollHeight) || 0;
        const ch = Number(clientHeight) || 0;
        const gap = Math.max(0, sh - st - ch);
        pinned = gap <= thresh;
        return pinned;
      },
    };
  }

  // -------------------------------------------------------------------------
  // Progressive `.esch2` Schematic Frame Builder (100% Verbatim Final Restore)
  // -------------------------------------------------------------------------
  function _parseEsch2Record(line) {
    if (!line || line.indexOf("||") < 0) return null;
    const sep = line.indexOf("||");
    const hs = line.slice(0, sep);
    let bs = line.slice(sep + 2);
    if (bs.endsWith("|")) bs = bs.slice(0, -1);
    try {
      const h = JSON.parse(hs);
      const b = bs.trim() ? JSON.parse(bs) : {};
      return { h, b, type: String(h.type || ""), id: h.id != null ? String(h.id) : "" };
    } catch (_e) {
      return null;
    }
  }

  function _eschRecordPoint(rec) {
    if (!rec || !rec.b) return null;
    const b = rec.b;
    if (Number.isFinite(Number(b.x)) && Number.isFinite(Number(b.y))) {
      return { x: Number(b.x), y: Number(b.y) };
    }
    const pts = b.points || b.line;
    if (Array.isArray(pts) && pts.length >= 2) {
      if (Number.isFinite(Number(pts[0])) && Number.isFinite(Number(pts[1]))) {
        return { x: Number(pts[0]), y: Number(pts[1]) };
      }
      if (Array.isArray(pts[0]) && pts[0].length >= 2) {
        return { x: Number(pts[0][0]) || 0, y: Number(pts[0][1]) || 0 };
      }
    }
    if (Number.isFinite(Number(b.startX)) && Number.isFinite(Number(b.startY))) {
      return { x: Number(b.startX), y: Number(b.startY) };
    }
    return null;
  }

  function buildProgressiveSchFrames(esch2Source, maxFrames) {
    const raw = String(esch2Source || "");
    const limit = Math.max(2, Math.min(12, Number(maxFrames) || 8));
    if (!raw.trim()) {
      return { frames: [{ label: "完成", compCount: 0, wireCount: 0, source: raw }], originalSource: raw };
    }
    const eol = raw.includes("\r\n") ? "\r\n" : "\n";
    const lines = raw.split(/\r?\n/);

    // First pass: find the SCH_PAGE section range & collect structural preamble vs drawable records
    const parsed = lines.map((ln) => _parseEsch2Record(ln));
    let inSchPage = false;
    let sawSchPage = false;
    const preambleIdx = [];
    const suffixIdx = [];
    const pageRecords = []; // { lineIdx, rec }
    const compIds = new Set();
    const attrsByParent = new Map();
    const bentoRects = []; // { x1, y1, x2, y2, cx }

    for (let i = 0; i < lines.length; i += 1) {
      const p = parsed[i];
      if (!p) {
        if (!sawSchPage) preambleIdx.push(i);
        else suffixIdx.push(i);
        continue;
      }
      if (p.type === "DOCHEAD") {
        const dt = String((p.b && p.b.docType) || "").toUpperCase();
        if (dt === "SCH_PAGE" || dt === "SCHEMATIC_PAGE" || dt === "SCH") {
          inSchPage = true;
          sawSchPage = true;
        } else {
          inSchPage = false;
        }
        if (inSchPage) preambleIdx.push(i);
        else if (!sawSchPage) preambleIdx.push(i);
        else suffixIdx.push(i);
        continue;
      }
      if (!inSchPage) {
        if (!sawSchPage) preambleIdx.push(i);
        else suffixIdx.push(i);
        continue;
      }
      if (p.type === "CANVAS" || p.type === "OBJ" || p.type === "TABLE" || p.type === "PREFERENCE" || p.type === "META" || p.type === "LAYER" || p.type === "ACTIVE_LAYER" || p.type === "LAYER_PHYS" || p.type === "PART" || p.type === "PIN" || p.type === "PAD" || p.type === "FILL" || p.type === "ELLIPSE" || p.type === "CIRCLE" || p.type === "ELE_PLACEHOLDER") {
        preambleIdx.push(i);
        continue;
      }
      if (p.type === "COMPONENT" && p.id) {
        compIds.add(p.id);
        pageRecords.push({ lineIdx: i, rec: p });
        continue;
      }
      if (p.type === "ATTR") {
        const pid = p.b && p.b.parentId != null ? String(p.b.parentId) : "";
        if (pid) {
          if (!attrsByParent.has(pid)) attrsByParent.set(pid, []);
          attrsByParent.get(pid).push(i);
        } else {
          preambleIdx.push(i);
        }
        continue;
      }
      if (p.type === "RECT") {
        const rw = Math.abs(Number(p.b.width) || 0);
        const rh = Math.abs(Number(p.b.height) || 0);
        if (rw >= 120 && rh >= 80 && rw <= 1050 && rh <= 760) {
          const rx1 = Number(p.b.x) || 0;
          const ry1 = Number(p.b.y) || 0;
          const x1 = Math.min(rx1, rx1 + (Number(p.b.width) || 0));
          const x2 = Math.max(rx1, rx1 + (Number(p.b.width) || 0));
          const y1 = Math.min(ry1, ry1 + (Number(p.b.height) || 0));
          const y2 = Math.max(ry1, ry1 + (Number(p.b.height) || 0));
          bentoRects.push({ x1, y1, x2, y2, cx: (x1 + x2) / 2, cy: (y1 + y2) / 2, lineIdx: i });
        }
        pageRecords.push({ lineIdx: i, rec: p });
        continue;
      }
      if (p.type === "WIRE" || p.type === "TEXT" || p.type === "LINE" || p.type === "POLY") {
        pageRecords.push({ lineIdx: i, rec: p });
        continue;
      }
      preambleIdx.push(i);
    }

    // Any ATTR belonging to a non-COMPONENT parent stays in preamble
    for (const [pid, idxs] of attrsByParent.entries()) {
      if (!compIds.has(pid)) {
        for (const ix of idxs) preambleIdx.push(ix);
      }
    }

    if (!sawSchPage || pageRecords.length < 4) {
      return { frames: [{ label: "已渲染原理图", compCount: compIds.size, wireCount: 0, source: raw }], originalSource: raw };
    }

    // Group drawable records into spatial Bento blocks (or left-to-right columns)
    let groups = [];
    if (bentoRects.length >= 2) {
      bentoRects.sort((a, b) => (Math.round(a.cy / 200) - Math.round(b.cy / 200)) || (a.cx - b.cx));
      groups = bentoRects.map((br, bi) => ({ label: "模块 " + (bi + 1), indices: [], comps: 0, wires: 0, rect: br }));
      const unassigned = [];
      for (const item of pageRecords) {
        const pt = _eschRecordPoint(item.rec);
        let hit = -1;
        if (pt) {
          let bestArea = Infinity;
          for (let gi = 0; gi < groups.length; gi += 1) {
            const r = groups[gi].rect;
            if (pt.x >= r.x1 - 30 && pt.x <= r.x2 + 30 && pt.y >= r.y1 - 30 && pt.y <= r.y2 + 30) {
              const area = (r.x2 - r.x1) * (r.y2 - r.y1);
              if (area < bestArea) {
                bestArea = area;
                hit = gi;
              }
            }
          }
        }
        if (hit >= 0) {
          groups[hit].indices.push(item.lineIdx);
          if (item.rec.type === "COMPONENT") {
            groups[hit].comps += 1;
            const ch = attrsByParent.get(item.rec.id) || [];
            for (const cix of ch) groups[hit].indices.push(cix);
          } else if (item.rec.type === "WIRE") {
            groups[hit].wires += 1;
          }
        } else {
          unassigned.push(item);
        }
      }
      groups = groups.filter((g) => g.indices.length > 0);
      if (unassigned.length) {
        const extra = { label: "互联与标注", indices: [], comps: 0, wires: 0 };
        for (const item of unassigned) {
          extra.indices.push(item.lineIdx);
          if (item.rec.type === "COMPONENT") {
            extra.comps += 1;
            const ch = attrsByParent.get(item.rec.id) || [];
            for (const cix of ch) extra.indices.push(cix);
          } else if (item.rec.type === "WIRE") {
            extra.wires += 1;
          }
        }
        groups.push(extra);
      }
    } else {
      // Fallback: spatial left-to-right column bucketing
      const pts = pageRecords.map((it) => _eschRecordPoint(it.rec)).filter(Boolean);
      const minX = pts.length ? Math.min(...pts.map((p) => p.x)) : 0;
      const maxX = pts.length ? Math.max(...pts.map((p) => p.x)) : 1000;
      const span = Math.max(1, maxX - minX);
      const nBuckets = Math.max(2, Math.min(limit - 1, 5));
      groups = Array.from({ length: nBuckets }, (_, bi) => ({ label: "区域 " + (bi + 1), indices: [], comps: 0, wires: 0 }));
      for (const item of pageRecords) {
        const pt = _eschRecordPoint(item.rec);
        const bi = pt ? Math.max(0, Math.min(nBuckets - 1, Math.floor(((pt.x - minX) / span) * nBuckets))) : nBuckets - 1;
        groups[bi].indices.push(item.lineIdx);
        if (item.rec.type === "COMPONENT") {
          groups[bi].comps += 1;
          const ch = attrsByParent.get(item.rec.id) || [];
          for (const cix of ch) groups[bi].indices.push(cix);
        } else if (item.rec.type === "WIRE") {
          groups[bi].wires += 1;
        }
      }
      groups = groups.filter((g) => g.indices.length > 0);
    }

    // Merge if too many groups
    while (groups.length > limit - 1) {
      const b = groups.pop();
      const a = groups[groups.length - 1];
      a.indices.push(...b.indices);
      a.comps += b.comps;
      a.wires += b.wires;
    }

    function assembleSource(includedSet) {
      const kept = [];
      for (let i = 0; i < lines.length; i += 1) {
        if (includedSet.has(i)) kept.push(lines[i]);
      }
      return kept.join(eol);
    }

    const included = new Set([...preambleIdx, ...suffixIdx]);
    const frames = [];
    let accComps = 0;
    let accWires = 0;
    frames.push({ label: "初始化图框", compCount: 0, wireCount: 0, source: assembleSource(included) });
    for (let gi = 0; gi < groups.length; gi += 1) {
      const g = groups[gi];
      for (const ix of g.indices) included.add(ix);
      accComps += g.comps;
      accWires += g.wires;
      const isLast = gi === groups.length - 1;
      frames.push({
        label: isLast ? "完成全部连线与标注" : ("绘制 " + g.label),
        compCount: accComps,
        wireCount: accWires,
        // CRITICAL INVARIANT: final frame MUST be byte-identical to originalSource!
        source: isLast ? raw : assembleSource(included),
      });
    }
    return { frames, originalSource: raw };
  }

  // -------------------------------------------------------------------------
  // Offline Cobalt Precision Vector Schematic Blueprint SVG
  // -------------------------------------------------------------------------
  function _normPreviewBlock(item) {
    if (Array.isArray(item) && item.length === 4) {
      return { title: "", x1: Number(item[0]) || 0, y1: Number(item[1]) || 0, x2: Number(item[2]) || 0, y2: Number(item[3]) || 0 };
    }
    if (item && typeof item === "object" && item.x1 != null && item.x2 != null && item.y1 != null && item.y2 != null) {
      return {
        title: String(item.title || ""),
        x1: Number(item.x1) || 0,
        y1: Number(item.y1) || 0,
        x2: Number(item.x2) || 0,
        y2: Number(item.y2) || 0,
      };
    }
    return null;
  }

  function renderLiveSchematicPreviewSvg(previewData, sheetIdx, revealStep, totalSteps) {
    const sheets = (previewData && Array.isArray(previewData.sheets)) ? previewData.sheets : [];
    const idx = Math.max(0, Math.min(sheets.length - 1, Number(sheetIdx) || 0));
    const sh = sheets[idx];
    if (!sh) {
      return '<svg viewBox="0 0 360 150" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="等待原理图蓝图"><rect x="1" y="1" width="358" height="148" rx="8" fill="#F8FAFC" stroke="#CBD5E1" stroke-dasharray="4 3"/><text x="180" y="79" text-anchor="middle" fill="#64748B" font-size="11" font-family="sans-serif">等待原理图编译结果...</text></svg>';
    }
    const bb = Array.isArray(sh.bbox) && sh.bbox.length === 4 ? sh.bbox : [0, 0, 1170, 825];
    const minX = Number(bb[0]) || 0;
    const minY = Number(bb[1]) || 0;
    const w = Math.max(100, (Number(bb[2]) || 1170) - minX);
    const h = Math.max(80, (Number(bb[3]) || 825) - minY);
    const vw = 360;
    const vh = 196;
    const pad = 10;
    const scale = Math.min((vw - pad * 2) / w, (vh - pad * 2) / h);
    const offX = (vw - w * scale) / 2;
    const offY = (vh - h * scale) / 2;
    const tx = (x) => (offX + (x - minX) * scale).toFixed(1);
    const ty = (y) => (vh - offY - (y - minY) * scale).toFixed(1);

    const hasReveal = Number.isFinite(Number(revealStep)) && Number.isFinite(Number(totalSteps)) && Number(totalSteps) > 0;
    const frac = hasReveal ? Math.max(0, Math.min(1, Number(revealStep) / Number(totalSteps))) : 1;

    const normBlocks = (sh.blocks || []).map(_normPreviewBlock).filter(Boolean);
    const showBlockCount = hasReveal && normBlocks.length > 0
      ? Math.max(1, Math.min(normBlocks.length, Math.ceil(normBlocks.length * frac)))
      : normBlocks.length;
    const activeBlocks = normBlocks.slice(0, showBlockCount);

    const allWires = Array.isArray(sh.wires) ? sh.wires.slice(0, 500) : [];
    const allParts = Array.isArray(sh.parts) ? sh.parts.slice(0, 180) : [];
    const isProgressiveBlocks = hasReveal && normBlocks.length >= 2 && frac < 0.999;

    function _insideActiveBlock(x, y) {
      for (const bk of activeBlocks) {
        if (x >= bk.x1 - 24 && x <= bk.x2 + 24 && y >= bk.y1 - 24 && y <= bk.y2 + 24) return true;
      }
      return false;
    }

    const visWires = isProgressiveBlocks
      ? allWires.filter((sg) => Array.isArray(sg) && sg.length === 4 && (_insideActiveBlock(sg[0], sg[1]) || _insideActiveBlock(sg[2], sg[3])))
      : allWires.slice(0, Math.ceil(allWires.length * frac));
    const visParts = isProgressiveBlocks
      ? allParts.filter((pt) => _insideActiveBlock(Number(pt.x) || 0, Number(pt.y) || 0))
      : allParts.slice(0, Math.ceil(allParts.length * frac));

    const clipDefs = [];
    const blocksSvg = activeBlocks.map((bk, bi) => {
      const x1 = Number(tx(bk.x1));
      const x2 = Number(tx(bk.x2));
      const y1 = Number(ty(bk.y2));
      const y2 = Number(ty(bk.y1));
      const bw = Math.max(4, x2 - x1);
      const bh = Math.max(4, y2 - y1);
      const isFocused = hasReveal && frac < 0.999 && bi === activeBlocks.length - 1;
      const stroke = isFocused ? "#2563EB" : "#64748B";
      const fillOp = isFocused ? "0.62" : "0.28";
      const sw = isFocused ? "1.4" : "0.9";
      const title = bk.title.replace(/[<>&"']/g, "").slice(0, 22);
      const clipId = "aef-blk-" + idx + "-" + bi;
      if (title && bw >= 34 && bh >= 18) {
        clipDefs.push('<clipPath id="' + clipId + '"><rect x="' + (x1 + 1).toFixed(1) + '" y="' + (y1 + 1).toFixed(1) + '" width="' + Math.max(2, bw - 2).toFixed(1) + '" height="' + Math.max(2, bh - 2).toFixed(1) + '"/></clipPath>');
      }
      const rectEl = '<rect x="' + x1.toFixed(1) + '" y="' + y1.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + bh.toFixed(1) + '" rx="3" fill="#EFF6FF" fill-opacity="' + fillOp + '" stroke="' + stroke + '" stroke-width="' + sw + '" stroke-dasharray="3 2"/>';
      const txtEl = title && bw >= 34 && bh >= 18
        ? '<text x="' + (x1 + 3).toFixed(1) + '" y="' + (y1 + 8.5).toFixed(1) + '" font-size="6.4" font-weight="600" fill="' + (isFocused ? "#1D4ED8" : "#475569") + '" font-family="sans-serif" clip-path="url(#' + clipId + ')">' + title + "</text>"
        : "";
      return rectEl + txtEl;
    }).join("");

    const defsSvg = clipDefs.length ? ("<defs>" + clipDefs.join("") + "</defs>") : "";

    const wiresSvg = visWires.map((sg) => {
      if (!Array.isArray(sg) || sg.length !== 4) return "";
      return '<line x1="' + tx(sg[0]) + '" y1="' + ty(sg[1]) + '" x2="' + tx(sg[2]) + '" y2="' + ty(sg[3]) + '" stroke="#059669" stroke-width="0.95" stroke-opacity="0.88"/>';
    }).join("");

    const partsSvg = visParts.map((pt) => {
      const px = Number(tx(pt.x));
      const py = Number(ty(pt.y));
      const label = String(pt.id || "").replace(/[<>&"']/g, "");
      const showLbl = /^(U|CN|J|SW|D|Y|X)\d+/.test(label);
      return '<circle cx="' + px.toFixed(1) + '" cy="' + py.toFixed(1) + '" r="' + (showLbl ? "2.6" : "1.8") + '" fill="' + (showLbl ? "#2563EB" : "#334155") + '"/>' +
        (showLbl ? '<text x="' + (px + 3.5).toFixed(1) + '" y="' + (py + 2.5).toFixed(1) + '" font-size="6.5" fill="#0F172A" font-family="monospace">' + label + "</text>" : "");
    }).join("");

    return (
      '<svg viewBox="0 0 ' + vw + " " + vh + '" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="原理图实时蓝图">' +
      defsSvg +
      '<rect x="0.5" y="0.5" width="' + (vw - 1) + '" height="' + (vh - 1) + '" rx="6" fill="#FFFFFF" stroke="#E2E8F0"/>' +
      blocksSvg + wiresSvg + partsSvg +
      "</svg>"
    );
  }

  // -------------------------------------------------------------------------
  // Offline Companion v4.1 Upgrades (100% standalone — zero Studio/Python needed)
  // -------------------------------------------------------------------------
  function analyzeSchematicPowerTree(components) {
    const list = Array.isArray(components) ? components : [];
    const sources = [];
    const regulators = [];
    const railMap = new Map();
    const warnings = [];
    const netToRefs = new Map();

    function ensureRail(netName) {
      const key = String(netName || "").trim().toUpperCase();
      if (!key) return null;
      if (!railMap.has(key)) {
        railMap.set(key, { net: key, decaps: 0, loads: 0, sources: [] });
      }
      return railMap.get(key);
    }

    for (const comp of list) {
      const des = String(comp.designator || "").trim().toUpperCase();
      const nameU = (String(comp.name || "") + " " + String(comp.value || "") + " " + String(comp.footprint || "")).toUpperCase();
      const pins = Array.isArray(comp.pins) ? comp.pins : [];
      const pNets = [];
      for (const p of pins) {
        const net = String(p.net || "").trim().toUpperCase();
        if (!net || isAnonNet(net)) continue;
        pNets.push(net);
        if (!netToRefs.has(net)) netToRefs.set(net, new Set());
        netToRefs.get(net).add(des);
      }
      const uniqueNets = Array.from(new Set(pNets));
      const pwrNets = uniqueNets.filter((n) => isPowerNet(n));
      const hasGnd = uniqueNets.some((n) => isGndNet(n));
      const isCap = /^C\d+$/.test(des) && pins.length === 2;

      if (isCap && hasGnd) {
        for (const rn of pwrNets) {
          ensureRail(rn).decaps += 1;
        }
        continue;
      }

      if (/TYPE[-_ ]?C|USB[-_ ]?C|KH-TYPE|TYPEC/.test(nameU) && pins.length >= 6) {
        sources.push({ ref: des, label: String(comp.name || comp.value || "USB-C"), nets: pwrNets });
        let cc1 = "";
        let cc2 = "";
        for (const p of pins) {
          const pn = String(p.name || "").toUpperCase();
          const pno = String(p.number || p.pin || "").toUpperCase();
          const net = String(p.net || "").trim().toUpperCase();
          if (pn.includes("CC1") || pno === "A5") cc1 = net;
          if (pn.includes("CC2") || pno === "B5") cc2 = net;
        }
        if (cc1 && cc2 && cc1 === cc2 && !isAnonNet(cc1)) {
          warnings.push({ sev: "ERROR", code: "USBC_CC_SHORTED", ref: des, msg: des + " 的 CC1/CC2 短接在同一网络 " + cc1 + "，应各接独立 5.1kΩ 下拉。" });
        } else if ((!cc1 || isAnonNet(cc1)) || (!cc2 || isAnonNet(cc2))) {
          warnings.push({ sev: "WARN", code: "USBC_CC_NC", ref: des, msg: des + " 存在悬空 CC 引脚，部分充电器/E-Mark 线可能拒绝 5V 供电。" });
        }
      } else if (/^(?:CN|J|P)\d+$/.test(des) && pwrNets.length) {
        sources.push({ ref: des, label: String(comp.value || comp.name || des), nets: pwrNets });
      }

      if (/AMS1117|ME6211|ME6217|RT9080|AP2112|TLV743|XC6206|SY8089|SY8088|TPS54\d+|MP2315|MP1605|LM2596|XL1509|TLV62569/.test(nameU)) {
        const regKind = /SY808|TPS54|MP2315|MP1605|LM2596|XL1509|TLV6256/.test(nameU) ? "Buck" : "LDO";
        regulators.push({ ref: des, kind: regKind, mpn: String(comp.name || comp.value || regKind), nets: pwrNets });
      }

      if ((/^LED\d+$/.test(des) || (/^D\d+$/.test(des) && /LED/.test(nameU) && !/WS2812/.test(nameU))) && pins.length === 2) {
        if (hasGnd && pwrNets.length) {
          warnings.push({ sev: "ERROR", code: "LED_NO_RESISTOR", ref: des, msg: des + " 直接跨接在 " + pwrNets[0] + " 与 GND 间，缺限流电阻易烧灯。" });
        }
      }

      if (!isCap) {
        for (const rn of pwrNets) {
          const r = ensureRail(rn);
          r.loads += 1;
        }
      }
    }

    const rails = Array.from(railMap.values()).map((r) => {
      const hasErr = warnings.some((w) => w.sev === "ERROR" && w.msg.includes(r.net));
      const needsDecap = r.loads >= 2 && r.decaps === 0;
      if (needsDecap) {
        warnings.push({ sev: "WARN", code: "RAIL_NO_DECAP", ref: r.net, msg: "电源轨 " + r.net + " 挂接 " + r.loads + " 个器件但未检出退耦电容。" });
      }
      return {
        net: r.net,
        decaps: r.decaps,
        loads: r.loads,
        status: hasErr ? "ERROR" : (needsDecap ? "WARN" : "OK"),
      };
    });
    rails.sort((a, b) => b.loads - a.loads || a.net.localeCompare(b.net));

    return { sources, regulators, rails, warnings };
  }

  function renderMiniPowerTreeSvg(tree) {
    const t = tree || { sources: [], regulators: [], rails: [], warnings: [] };
    const srcs = (t.sources || []).slice(0, 4);
    const regs = (t.regulators || []).slice(0, 4);
    const rails = (t.rails || []).slice(0, 6);
    const rows = Math.max(1, srcs.length, regs.length, rails.length);
    const vw = 360;
    const rowH = 34;
    const vh = Math.max(92, 34 + rows * rowH);
    const esc = (s) => escXml(String(s || ""));

    const parts = [
      '<svg viewBox="0 0 ' + vw + " " + vh + '" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="离线电源树速览">',
      '<rect x="0.5" y="0.5" width="' + (vw - 1) + '" height="' + (vh - 1) + '" rx="6" fill="#FFFFFF" stroke="#E2E8F0"/>',
      '<text x="10" y="16" font-size="8.5" font-weight="700" fill="#64748B" font-family="sans-serif">1. 入口</text>',
      '<text x="122" y="16" font-size="8.5" font-weight="700" fill="#64748B" font-family="sans-serif">2. 稳压</text>',
      '<text x="234" y="16" font-size="8.5" font-weight="700" fill="#64748B" font-family="sans-serif">3. 电源轨 / 退耦</text>',
    ];

    srcs.forEach((s, i) => {
      const y = 24 + i * rowH;
      parts.push('<rect x="8" y="' + y + '" width="98" height="26" rx="5" fill="#EFF6FF" stroke="#BFDBFE"/>');
      parts.push('<text x="14" y="' + (y + 11) + '" font-size="8.5" font-weight="700" fill="#1D4ED8" font-family="monospace">' + esc(s.ref) + "</text>");
      parts.push('<text x="14" y="' + (y + 21) + '" font-size="7.5" fill="#475569" font-family="monospace">' + esc((s.nets || []).join(",").slice(0, 14)) + "</text>");
    });
    if (!srcs.length) parts.push('<text x="10" y="42" font-size="8" fill="#94A3B8" font-family="sans-serif">未检出供电口</text>');

    regs.forEach((r, i) => {
      const y = 24 + i * rowH;
      parts.push('<rect x="120" y="' + y + '" width="98" height="26" rx="5" fill="#F5F3FF" stroke="#DDD6FE"/>');
      parts.push('<text x="126" y="' + (y + 11) + '" font-size="8.5" font-weight="700" fill="#6D28D9" font-family="monospace">' + esc(r.ref + " " + r.kind) + "</text>");
      parts.push('<text x="126" y="' + (y + 21) + '" font-size="7.5" fill="#475569" font-family="monospace">' + esc(String(r.mpn || "").slice(0, 15)) + "</text>");
    });
    if (!regs.length) parts.push('<text x="122" y="42" font-size="8" fill="#94A3B8" font-family="sans-serif">未检出稳压IC</text>');

    rails.forEach((rl, i) => {
      const y = 24 + i * rowH;
      const fill = rl.status === "ERROR" ? "#FEF2F2" : (rl.status === "WARN" ? "#FFFBEB" : "#ECFDF5");
      const stroke = rl.status === "ERROR" ? "#FECACA" : (rl.status === "WARN" ? "#FDE68A" : "#A7F3D0");
      const ink = rl.status === "ERROR" ? "#DC2626" : (rl.status === "WARN" ? "#D97706" : "#059669");
      parts.push('<rect x="232" y="' + y + '" width="120" height="26" rx="5" fill="' + fill + '" stroke="' + stroke + '"/>');
      parts.push('<text x="238" y="' + (y + 11) + '" font-size="8.5" font-weight="700" fill="' + ink + '" font-family="monospace">' + esc(rl.net.slice(0, 14)) + "</text>");
      parts.push('<text x="238" y="' + (y + 21) + '" font-size="7.5" fill="#475569" font-family="monospace">' + "退耦:" + rl.decaps + " 负载:" + rl.loads + "</text>");
    });
    if (!rails.length) parts.push('<text x="234" y="42" font-size="8" fill="#94A3B8" font-family="sans-serif">未检出电源轨</text>');

    parts.push("</svg>");
    return parts.join("");
  }

  function auditPcbCongestionOffline(components, opts) {
    const comps = Array.isArray(components) ? components : [];
    const moatMil = ((opts && Number(opts.moatMm)) || 1.6) / 0.0254;
    const fineIcs = [];
    for (const c of comps) {
      const pads = Array.isArray(c.pads) ? c.pads : [];
      if (pads.length < 12) continue;
      let minPitch = Infinity;
      const cap = Math.min(pads.length, 48);
      for (let i = 0; i < cap; i += 1) {
        for (let j = i + 1; j < cap; j += 1) {
          const d = Math.hypot(Number(pads[i].x || 0) - Number(pads[j].x || 0), Number(pads[i].y || 0) - Number(pads[j].y || 0));
          if (d > 1.0 && d < minPitch) minPitch = d;
        }
      }
      const pitchMm = minPitch * 0.0254;
      if (Number.isFinite(pitchMm) && pitchMm <= 0.65) {
        fineIcs.push({ c, pitchMm });
      }
    }

    const intruders = [];
    for (const fi of fineIcs) {
      const ic = fi.c;
      const ix = Number(ic.x || 0);
      const iy = Number(ic.y || 0);
      const ihw = Math.max(40, Number(ic.w || 160) / 2);
      const ihh = Math.max(40, Number(ic.h || 160) / 2);
      for (const nb of comps) {
        if (nb === ic || String(nb.designator || "") === String(ic.designator || "")) continue;
        const nLayer = Number(nb.layer || 1);
        const iLayer = Number(ic.layer || 1);
        if (nLayer !== iLayer) continue;
        const nd = String(nb.designator || "").toUpperCase();
        if (/^C\d+$/.test(nd)) continue; // skip decoupling caps near IC
        const nx = Number(nb.x || 0);
        const ny = Number(nb.y || 0);
        const nhw = Math.max(15, Number(nb.w || 40) / 2);
        const nhh = Math.max(15, Number(nb.h || 40) / 2);
        const gx = Math.max((ix - ihw) - (nx + nhw), (nx - nhw) - (ix + ihw), 0);
        const gy = Math.max((iy - ihh) - (ny + nhh), (ny - nhh) - (iy + nhh), 0);
        const clr = Math.hypot(gx, gy);
        if (clr < moatMil) {
          intruders.push({
            sev: "WARN",
            dim: "拥堵",
            target: nd + " 挡住 " + String(ic.designator || "IC"),
            msg: "细间距器件(" + fi.pitchMm.toFixed(2) + "mm)逃逸区间距仅 " + (clr * 0.0254).toFixed(2) + "mm，建议适当外移以利布通",
            x: nx,
            y: ny,
          });
        }
      }
    }
    return {
      fineIcCount: fineIcs.length,
      intruders: intruders.slice(0, 12),
    };
  }

  function parseExternalReportFindings(rawJsonText) {
    let data = rawJsonText;
    if (typeof rawJsonText === "string") {
      data = JSON.parse(rawJsonText);
    }
    if (!data || typeof data !== "object") {
      return { ok: false, error: "无效的 JSON 报告内容", findings: [] };
    }
    const out = [];
    const pushItem = (dim, sev, target, msg, xMil, yMil) => {
      if (out.length >= 40) return;
      const item = {
        dim: String(dim || "报告"),
        sev: String(sev || "WARN").toUpperCase().includes("ERR") || String(sev || "").toUpperCase() === "HIGH" ? "ERROR" : "WARN",
        target: String(target || "定位项"),
        msg: String(msg || "").slice(0, 120),
      };
      if (Number.isFinite(Number(xMil)) && Number.isFinite(Number(yMil))) {
        item.x = Number(xMil);
        item.y = Number(yMil);
      }
      out.push(item);
    };

    // 1. congestion X-ray report (`moat_intruders`, `hotspots`)
    if (Array.isArray(data.moat_intruders)) {
      for (const it of data.moat_intruders) {
        const xm = it.x_mm !== undefined ? Number(it.x_mm) / 0.0254 : it.x;
        const ym = it.y_mm !== undefined ? Number(it.y_mm) / 0.0254 : it.y;
        pushItem("拥堵", "WARN", it.ref || "侵入器件", "阻挡 " + (it.blocked_ic || "IC") + " 逃逸区 (" + (it.clearance_mm || 0) + "mm)", xm, ym);
      }
    }
    if (Array.isArray(data.hotspots)) {
      for (const hs of data.hotspots.slice(0, 10)) {
        const xm = hs.x_mm !== undefined ? Number(hs.x_mm) / 0.0254 : hs.x;
        const ym = hs.y_mm !== undefined ? Number(hs.y_mm) / 0.0254 : hs.y;
        pushItem("热区", hs.severity === "HIGH" ? "ERROR" : "WARN", "拥堵热点", "需求密度 " + (hs.demand || 0), xm, ym);
      }
    }
    // 2. generic `findings` (pcb-audit / signoff / review)
    const fList = Array.isArray(data.findings) ? data.findings : (data.top_findings && Array.isArray(data.top_findings.pcb) ? data.top_findings.pcb : []);
    for (const f of fList) {
      const xm = f.x !== undefined ? f.x : (f.x_mm !== undefined ? Number(f.x_mm) / 0.0254 : undefined);
      const ym = f.y !== undefined ? f.y : (f.y_mm !== undefined ? Number(f.y_mm) / 0.0254 : undefined);
      pushItem(f.gate || f.code || "审计", f.severity || "WARN", f.target || f.ref || "条目", f.message || f.msg || "", xm, ym);
    }
    // 3. diff `pcb_diff.moved_components`
    if (data.pcb_diff && Array.isArray(data.pcb_diff.moved_components)) {
      for (const mv of data.pcb_diff.moved_components.slice(0, 12)) {
        const xy = Array.isArray(mv.new_xy) ? mv.new_xy : [];
        pushItem("ECO", "WARN", mv.designator || "器件", "位移 " + (mv.shift_mil || 0) + " mil", xy[0], xy[1]);
      }
    }
    // 4. zero_collateral_proof alert
    if (data.zero_collateral_proof && !data.zero_collateral_proof.passed) {
      pushItem("ECO锁", "ERROR", "作用域外改动", "误伤器件: " + (data.zero_collateral_proof.collateral_components || []).join(", "));
    }
    return { ok: true, count: out.length, findings: out };
  }

  // -------------------------------------------------------------------------
  // Companion v4.2 Offline Helpers: Selection Inspector, Micro-Calcs, Setup & Sample Board
  // -------------------------------------------------------------------------
  function inspectSelectedPrimitive(rawItem, opts) {
    if (!rawItem || typeof rawItem !== "object") return null;
    const o = opts && typeof opts === "object" ? opts : {};
    const kind = String(rawItem.kind || "component").toLowerCase();
    const basicSet = new Set(
      (Array.isArray(o.basicParts) ? o.basicParts : []).map((bp) => String(bp.lcsc || bp || "").trim().toUpperCase()).filter(Boolean)
    );
    const layerLabel = (lid) => {
      const n = Number(lid);
      if (n === 1) return "Top (L1)";
      if (n === 2) return "Bottom (L2)";
      if (n === 12) return "Multi (THT)";
      if (n >= 15 && n <= 46) return "Inner" + (n - 14);
      return lid ? "L" + lid : "Top";
    };

    if (kind === "track") {
      const wMil = Math.max(0.5, Number(rawItem.widthMil) || 8);
      const lenMil = Math.max(0, Number(rawItem.lengthMil) || 0);
      const net = String(rawItem.net || "").trim();
      const lid = Number(rawItem.layer || 1);
      const isInner = lid >= 15 && lid <= 46;
      const ipc = calcIpc2152Metrics({
        widthMil: wMil,
        lengthMil: Math.max(10, lenMil || 500),
        cuOz: isInner ? 0.5 : 1.0,
        isInner,
        deltaTC: 20,
        loadA: isPowerNet(net) ? 1.0 : 0.3,
      });
      const notes = [];
      if (isPowerNet(net) && wMil < 12) notes.push("电源线偏细，大电流时建议加宽或铺铜");
      if (RF_RE.test(net)) notes.push("射频信号线，请对照 50Ω CPWG 叠层线宽");
      if (!notes.length) notes.push("按 " + (isInner ? "0.5oz 内层" : "1oz 外层") + " ΔT=20°C 估算载流");
      return {
        kind: "track",
        title: (net || "未命名走线"),
        subtitle: wMil.toFixed(2) + " mil (" + (wMil * 0.0254).toFixed(3) + " mm) · " + layerLabel(lid),
        bomBadge: null,
        bomTone: "neutral",
        metrics: [
          "线长 " + lenMil.toFixed(1) + " mil (" + (lenMil * 0.0254).toFixed(2) + " mm)",
          "载流约 " + ipc.iMaxA.toFixed(2) + " A",
        ],
        pins: net ? [{ num: "NET", net }] : [],
        notes,
        primaryNet: net,
        designator: "",
        x: Number.isFinite(Number(rawItem.x)) ? Number(rawItem.x) : undefined,
        y: Number.isFinite(Number(rawItem.y)) ? Number(rawItem.y) : undefined,
      };
    }

    if (kind === "pad") {
      const des = String(rawItem.designator || "").trim().toUpperCase();
      const pnum = String(rawItem.padNumber || rawItem.number || "1").trim();
      const net = String(rawItem.net || "").trim();
      const lid = Number(rawItem.layer || 1);
      const notes = [];
      if (isGndNet(net)) notes.push("地焊盘：建议伴随铺铜十字连接或打免费 12/20mil 地孔");
      else if (isPowerNet(net)) notes.push("电源焊盘：退耦电容应紧贴此焊盘放置");
      else if (isAnonNet(net)) notes.push("未命名或悬空焊盘，请确认是否为 NC 引脚");
      else notes.push("普通信号焊盘，可点下方按钮高亮同网");
      return {
        kind: "pad",
        title: (des ? des + "." : "PAD ") + pnum,
        subtitle: (net || "NC") + " · " + layerLabel(lid),
        bomBadge: null,
        bomTone: "neutral",
        metrics: rawItem.widthMil ? ["焊盘 " + Number(rawItem.widthMil).toFixed(1) + "×" + Number(rawItem.heightMil || rawItem.widthMil).toFixed(1) + " mil"] : [],
        pins: [{ num: pnum, net: net || "NC" }],
        notes,
        primaryNet: isAnonNet(net) ? "" : net,
        designator: des,
        x: Number.isFinite(Number(rawItem.x)) ? Number(rawItem.x) : undefined,
        y: Number.isFinite(Number(rawItem.y)) ? Number(rawItem.y) : undefined,
      };
    }

    // Default: component
    const des = String(rawItem.designator || "PART").trim().toUpperCase();
    const val = String(rawItem.value || rawItem.name || "").trim();
    const mpn = String(rawItem.mpn || "").trim();
    const lcsc = String(rawItem.lcsc || "").trim().toUpperCase();
    const fp = String(rawItem.footprint || "").trim();
    const lid = Number(rawItem.layer || 1);
    const pins = (Array.isArray(rawItem.pins) ? rawItem.pins : []).map((p) => ({
      num: String(p.number || p.num || p.pin || "?").trim(),
      name: String(p.name || "").trim(),
      net: String(p.net || "").trim(),
    }));
    const uniqueNets = Array.from(new Set(pins.map((p) => p.net).filter((n) => n && !isAnonNet(n))));
    const hasGnd = uniqueNets.some((n) => isGndNet(n));
    const pwrNets = uniqueNets.filter((n) => isPowerNet(n));
    const primaryNet = uniqueNets.find((n) => !isGndNet(n)) || uniqueNets[0] || "";

    let bomBadge = "未标 LCSC 料号";
    let bomTone = "neutral";
    const libType = String(rawItem.libraryType || rawItem.jlcpcbLibraryType || "").trim().toLowerCase();
    if (/^C\d{3,12}$/.test(lcsc)) {
      if (basicSet.has(lcsc) || libType === "basic" || libType === "基础库" || rawItem.isBasic === true) {
        bomBadge = "基础库免换料费";
        bomTone = "pass";
      } else if (libType === "extended" || libType === "扩展库" || rawItem.isExtended === true) {
        bomBadge = /^(R|C|L|D|LED)\d+$/.test(des) ? "扩展库阻容可换基础库" : "扩展库 (" + lcsc + ")";
        bomTone = /^(R|C|L|D|LED)\d+$/.test(des) ? "warn" : "neutral";
      } else {
        bomBadge = "未收录·待下单页核验 (" + lcsc + ")";
        bomTone = "neutral";
      }
    }

    const notes = [];
    if (/^C\d+$/.test(des) && hasGnd && pwrNets.length) {
      notes.push("电源退耦电容（" + pwrNets[0] + "）：建议紧贴主芯片供电脚并短路径打地孔");
    }
    if (pins.length >= 24) {
      notes.push("高脚数器件（" + pins.length + " 脚）：周边建议保留 1.6–2.0mm 扇出逃逸通道");
    }
    if (uniqueNets.some((n) => RF_RE.test(n))) {
      notes.push("涉及射频/天线网络，注意 50Ω 阻抗控制与净空区");
    }
    if (uniqueNets.some((n) => /(?:USB|ETH|RMII|CAN|485|MIPI)/i.test(n))) {
      notes.push("涉及高速/差分接口网络，建议配对等长并保持完整参考地平面");
    }
    if (!notes.length) {
      notes.push(uniqueNets.length ? ("已识别 " + uniqueNets.length + " 个有效网络，支持一键高亮同网或图板跨探针") : "暂无连接网络信息（可切到原理图/PCB 视图再点选）");
    }

    const subParts = [val || mpn, fp, layerLabel(lid)].filter(Boolean);
    return {
      kind: "component",
      title: des,
      subtitle: subParts.join(" · ") || layerLabel(lid),
      lcsc,
      bomBadge,
      bomTone,
      metrics: [
        pins.length + " 引脚",
        uniqueNets.length + " 网络",
      ],
      pins: pins.slice(0, 10),
      extraPinsCount: Math.max(0, pins.length - 10),
      notes,
      primaryNet,
      designator: des,
      x: Number.isFinite(Number(rawItem.x)) ? Number(rawItem.x) : undefined,
      y: Number.isFinite(Number(rawItem.y)) ? Number(rawItem.y) : undefined,
    };
  }

  const E24_MANTISSAS = [1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0, 3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1];

  function nearestE24Ohm(rawOhm) {
    const val = Math.max(1, Number(rawOhm) || 1);
    const exp = Math.floor(Math.log10(val));
    let best = val;
    let bestDiff = Infinity;
    for (let e = exp - 1; e <= exp + 1; e += 1) {
      const base = Math.pow(10, e);
      for (const m of E24_MANTISSAS) {
        const cand = m * base;
        const diff = Math.abs(Math.log(cand / val));
        if (diff < bestDiff) {
          bestDiff = diff;
          best = cand;
        }
      }
    }
    return Math.round(best * 100) / 100;
  }

  function calcDividerAndLed(params) {
    const p = params && typeof params === "object" ? params : {};
    const mode = String(p.mode || "divider").toLowerCase();
    if (mode === "led") {
      const vin = Math.max(0.5, Number(p.vin) || 5.0);
      const vf = Math.max(0.5, Number(p.vf) || 2.0);
      const ifMa = Math.max(0.5, Number(p.ifMa) || 10.0);
      if (vin <= vf) {
        return { mode: "led", ok: false, error: "输入电压需大于 LED 正向压降 Vf" };
      }
      const rExactOhm = (vin - vf) / (ifMa / 1000.0);
      const rE24Ohm = nearestE24Ohm(rExactOhm);
      const actualIfMa = ((vin - vf) / rE24Ohm) * 1000.0;
      const powerMw = (vin - vf) * actualIfMa;
      const minPkg = powerMw <= 50 ? "0402" : (powerMw <= 85 ? "0603" : (powerMw <= 110 ? "0805" : "1206"));
      return {
        mode: "led",
        ok: true,
        rExactOhm: Math.round(rExactOhm * 10) / 10,
        rE24Ohm,
        actualIfMa: Math.round(actualIfMa * 100) / 100,
        powerMw: Math.round(powerMw * 100) / 100,
        minPkg,
      };
    }

    const rTopOhm = Math.max(10, (Number(p.rTopKohm) || 100) * 1000);
    const rBotOhm = Math.max(10, (Number(p.rBotKohm) || 22) * 1000);
    const fbMode = Boolean(p.fbMode);
    if (fbMode) {
      const vref = Math.max(0.1, Number(p.vref) || 0.6);
      const vout = vref * (1.0 + rTopOhm / rBotOhm);
      const currentMa = (vout / (rTopOhm + rBotOhm)) * 1000.0;
      const powerMw = vout * currentMa;
      return {
        mode: "divider",
        ok: true,
        fbMode: true,
        vout: Math.round(vout * 1000) / 1000,
        currentMa: Math.round(currentMa * 1000) / 1000,
        powerMw: Math.round(powerMw * 1000) / 1000,
        adcSafe3v3: vout <= 3.35,
      };
    }

    const vin = Math.max(0.1, Number(p.vin) || 24.0);
    const vout = vin * (rBotOhm / (rTopOhm + rBotOhm));
    const currentMa = (vin / (rTopOhm + rBotOhm)) * 1000.0;
    const powerMw = vin * currentMa;
    return {
      mode: "divider",
      ok: true,
      fbMode: false,
      vout: Math.round(vout * 1000) / 1000,
      currentMa: Math.round(currentMa * 1000) / 1000,
      powerMw: Math.round(powerMw * 1000) / 1000,
      adcSafe3v3: vout <= 3.35,
    };
  }

  function buildMcpClientSnippet(targetId, repoDir) {
    const id = String(targetId || "win_setup").trim().toLowerCase();
    const dir = String(repoDir || "<path-to-agent-eda-flow>").trim().replace(/\/+$/, "");
    if (id === "win_setup") {
      return {
        title: "Windows 一键安装环境 + 体检 + 写入 MCP",
        hint: "在仓库根目录执行（自动保留你原有的其他 MCP 配置）",
        lang: "powershell",
        code: "pwsh -NoProfile -File scripts/setup.ps1 -Client all\n# 可选：加 -StartStudio 自动拉起本机 Studio",
      };
    }
    if (id === "unix_setup") {
      return {
        title: "macOS / Linux 一键安装环境 + 写入 MCP",
        hint: "在仓库根目录执行（自动保留已有 MCP 配置）",
        lang: "bash",
        code: "bash scripts/setup.sh --client all\n# 可选：加 --start-studio 自动拉起本机 Studio",
      };
    }
    if (id === "codex") {
      return {
        title: "Codex CLI (~/.codex/config.toml)",
        hint: "推荐直接运行 uv run agent-eda mcp-install --client codex 自动合并",
        lang: "toml",
        code: '[mcp_servers.agent-eda-flow]\ncommand = "uv"\nargs = ["--directory", "' + dir + '", "run", "agent-eda", "mcp"]',
      };
    }
    const pathMap = {
      cursor: "~/.cursor/mcp.json",
      claude: "~/.claude.json",
      antigravity: "~/.gemini/antigravity/mcp_config.json",
      workbuddy: "~/.workbuddy/mcp.json",
    };
    const labelMap = {
      cursor: "Cursor",
      claude: "Claude Code / Desktop",
      antigravity: "Antigravity",
      workbuddy: "WorkBuddy",
    };
    const cfgObj = {
      mcpServers: {
        "agent-eda-flow": {
          command: "uv",
          args: ["--directory", dir, "run", "agent-eda", "mcp"],
        },
      },
    };
    return {
      title: (labelMap[id] || "MCP 客户端") + " (" + (pathMap[id] || "mcp.json") + ")",
      hint: "推荐直接运行 uv run agent-eda mcp-install --client " + (labelMap[id] ? id : "all"),
      lang: "json",
      code: JSON.stringify(cfgObj, null, 2),
    };
  }

  function getOfflineSampleBoardBundle() {
    const components = [
      {
        designator: "CN1",
        name: "TYPE-C-16P",
        value: "USB-C",
        footprint: "USB-C-SMD_16P",
        lcsc: "C165948",
        layer: 1,
        x: 420,
        y: 800,
        pins: [
          { number: "A4", name: "VBUS", net: "VBUS_5V" },
          { number: "A1", name: "GND", net: "GND" },
          { number: "A5", name: "CC1", net: "USB_CC1" },
          { number: "B5", name: "CC2", net: "USB_CC2" },
          { number: "A6", name: "DP1", net: "USB_DP" },
          { number: "A7", name: "DN1", net: "USB_DN" },
        ],
      },
      {
        designator: "U1",
        name: "SY8089AAAC",
        value: "SY8089",
        footprint: "SOT-23-5",
        lcsc: "C78989",
        layer: 1,
        x: 920,
        y: 820,
        pins: [
          { number: "1", name: "EN", net: "VBUS_5V" },
          { number: "2", name: "GND", net: "GND" },
          { number: "3", name: "LX", net: "SW_3V3" },
          { number: "4", name: "IN", net: "VBUS_5V" },
          { number: "5", name: "FB", net: "FB_3V3" },
        ],
      },
      {
        designator: "U2",
        name: "STM32F407VET6",
        value: "STM32F407",
        footprint: "LQFP-100",
        lcsc: "C28730",
        layer: 1,
        x: 1680,
        y: 920,
        pins: [
          { number: "1", name: "PE2", net: "SPI1_SCK" },
          { number: "11", name: "VDD", net: "VDD_3V3" },
          { number: "12", name: "VSS", net: "GND" },
          { number: "48", name: "VDD", net: "VDD_3V3" },
          { number: "71", name: "PA12", net: "USB_DP" },
          { number: "70", name: "PA11", net: "USB_DN" },
          { number: "68", name: "PA9", net: "UART1_TX" },
          { number: "69", name: "PA10", net: "UART1_RX" },
          { number: "94", name: "BOOT0", net: "MCU_BOOT0" },
        ],
      },
      {
        designator: "C1",
        name: "100nF",
        value: "100nF",
        footprint: "C0402",
        lcsc: "C1525",
        layer: 1,
        x: 1450,
        y: 920,
        pins: [
          { number: "1", net: "VDD_3V3" },
          { number: "2", net: "GND" },
        ],
      },
      {
        designator: "C2",
        name: "10uF",
        value: "10uF",
        footprint: "C0805",
        lcsc: "C15850",
        layer: 1,
        x: 1080,
        y: 820,
        pins: [
          { number: "1", net: "VBUS_5V" },
          { number: "2", net: "GND" },
        ],
      },
      {
        designator: "LED1",
        name: "LED_RED",
        value: "RED",
        footprint: "LED0603",
        lcsc: "C2286",
        layer: 1,
        x: 2150,
        y: 620,
        pins: [
          { number: "1", net: "VDD_3V3" },
          { number: "2", net: "GND" },
        ],
      },
    ];
    const health = computeBoardHealthScore({
      dfmErrors: 1,
      paidViaCount: 2,
      silkUpsideDown: 3,
      bomSavableKinds: 2,
      over100mm: false,
    });
    return {
      docName: "IndCtrl_4L_Sample",
      layers: 4,
      outlineMm: "72.0×54.0mm",
      componentCount: 68,
      totalVias: 124,
      paidVias: [{ x: 1080, y: 820, holeMil: 8, diaMil: 16 }],
      upsideDownSilks: [{ x: 1450, y: 920 }],
      drcCount: 1,
      extBomKinds: 2,
      overFreeSize: false,
      health,
      findings: [
        { sev: "ERROR", dim: "DRC", target: "U2.71", msg: "示例：USB_DP 差分间距不足 5 mil", x: 1680, y: 920 },
        { sev: "WARN", dim: "拥堵", target: "CN1 挡住 U2", msg: "示例：细间距器件(0.50mm)逃逸区间距仅 0.72mm", x: 1480, y: 920 },
        { sev: "WARN", dim: "成本", target: "2 个收费孔", msg: "示例：4L 板孔径 < 12mil / 外径 < 24mil，扩至 24/12mil 可省微孔费 ¥50", x: 1080, y: 820 },
        { sev: "WARN", dim: "丝印", target: "3 处倒置", msg: "示例：丝印旋转角倒置，建议一键扶正（含防压盘锚点补偿）", x: 1450, y: 920 },
        { sev: "WARN", dim: "BOM", target: "2 种扩展库", msg: "示例：阻容可换立创基础库预计省 ¥40" },
      ],
      schematicComponents: components,
      sampleSelection: { kind: "component", ...components[2] },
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
    ellipkRatio,
    calcMicrostripZ0,
    calcCpwgZ0,
    calcDiffMicrostripZdiff,
    calcIpc2152Metrics,
    renderStackupCrossSectionSvg,
    normalizePcbDrcResult,
    classifyBomBasicLibrary,
    computeBoardHealthScore,
    renderHealthRadarSvg,
    generateHealthReportHtml,
    extractRefsFromText,
    renderSafeMarkdownLite,
    LLM_PRESETS,
    buildLlmEndpointUrl,
    LOCAL_SURGICAL_TOOLS,
    ENGINE_TOOL_LABELS,
    formatEngineToolLabel,
    parseLlmResponse,
    isFromScratchDesignPrompt,
    shouldStartNewEngineProject,
    formatUsageBadge,
    formatProfileOptionLabel,
    createStickyScrollState,
    buildProgressiveSchFrames,
    renderLiveSchematicPreviewSvg,
    analyzeSchematicPowerTree,
    renderMiniPowerTreeSvg,
    auditPcbCongestionOffline,
    parseExternalReportFindings,
    inspectSelectedPrimitive,
    calcDividerAndLed,
    buildMcpClientSnippet,
    getOfflineSampleBoardBundle,
    ALLOWED_PLUGIN_RPC_METHODS,
    roundMil,
    roundDeg,
    getViaRuleLimits,
    normalizeCopperLayers,
    hexToRgba,
    preflightValidateCanvasEdit,
    validateSignalQueryParams,
    buildSignalQueryResult,
    normalizeHighlightNetsSpec,
    validateCaptureViewportParams,
    computePatchReadbackDiff,
    mapStudioActionToRpc,
  };
});
