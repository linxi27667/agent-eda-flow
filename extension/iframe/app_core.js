/* AgentEDA-Flow Companion Core Logic & Pure Hardware Algorithms (v3.8.0)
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
    if (!bbox) return { vias: [], perimeterCount: 0, interiorCount: 0 };
    const pitch = Math.max(80, Number((opts && opts.pitchMil) || 250));
    const edgeInset = Math.max(35, Number((opts && opts.edgeInsetMil) || 75));
    const cornerKeepout = Math.max(edgeInset + 40, Number((opts && opts.cornerKeepoutMil) || 150));
    const viaDiam = Math.max(20, Number((opts && opts.viaDiamMil) || 24.2));
    const viaHole = Math.max(11.9, Number((opts && opts.viaHoleMil) || 12.1));
    const clearance = Math.max(8, Number((opts && opts.clearanceMil) || 16));
    const includeInterior = Boolean(opts && opts.includeInterior);
    const interiorPitch = Math.max(140, Number((opts && opts.interiorPitchMil) || 260));
    const maxVias = Math.min(400, Math.max(10, Number((opts && opts.maxVias) || 180)));

    const vr = viaDiam * 0.5;
    const pads = (obstacles && obstacles.pads) || [];
    const existingVias = (obstacles && obstacles.vias) || [];
    const lines = (obstacles && obstacles.lines) || [];
    const keepouts = (obstacles && obstacles.keepouts) || [];

    const placed = [];

    function isClear(x, y) {
      if (x < bbox.minX + 40 || x > bbox.maxX - 40 || y < bbox.minY + 40 || y > bbox.maxY - 40) {
        return false;
      }
      // Corner keepout (for mounting holes & rounded corners)
      if ((x - bbox.minX) + (y - bbox.minY) < cornerKeepout) return false;
      if ((bbox.maxX - x) + (y - bbox.minY) < cornerKeepout) return false;
      if ((x - bbox.minX) + (bbox.maxY - y) < cornerKeepout) return false;
      if ((bbox.maxX - x) + (bbox.maxY - y) < cornerKeepout) return false;

      for (const k of keepouts) {
        if (x >= k.minX - vr - clearance && x <= k.maxX + vr + clearance &&
            y >= k.minY - vr - clearance && y <= k.maxY + vr + clearance) {
          return false;
        }
      }
      for (const p of pads) {
        const minD = vr + (p.r || 20) + clearance;
        const dx = x - p.x;
        const dy = y - p.y;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const v of existingVias) {
        const minD = vr + (v.r || 13) + Math.max(14, clearance);
        const dx = x - v.x;
        const dy = y - v.y;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const p of placed) {
        const minD = Math.max(viaDiam + 24, pitch * 0.45);
        const dx = x - p.x;
        const dy = y - p.y;
        if (dx * dx + dy * dy < minD * minD) return false;
      }
      for (const ln of lines) {
        // Allow overlapping same-net GND lines? Safer to keep clear of all outer tracks to avoid DRC slivers.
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
      const ixLo = bbox.minX + Math.max(edgeInset + 70, 150);
      const ixHi = bbox.maxX - Math.max(edgeInset + 70, 150);
      const iyLo = bbox.minY + Math.max(edgeInset + 70, 150);
      const iyHi = bbox.maxY - Math.max(edgeInset + 70, 150);
      let row = 0;
      for (let y = iyLo; y <= iyHi; y += interiorPitch) {
        const shift = row % 2 === 1 ? interiorPitch * 0.5 : 0;
        for (let x = ixLo + shift; x <= ixHi; x += interiorPitch) {
          if (tryPlace(x, y, "interior")) interiorCount += 1;
        }
        row += 1;
      }
    }

    return { vias: placed, perimeterCount, interiorCount };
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
      " * @brief Auto-generated from EasyEDA Pro schematic by AgentEDA-Flow Companion v3.8.0",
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

  function auditSilkscreenItems(items, opts) {
    const minFont = Number((opts && opts.minFontMil) || 22);
    const minStroke = Number((opts && opts.minStrokeMil) || 3.8);
    const issues = [];
    for (const it of items || []) {
      const rot = normAngle360(it.rotation);
      const fs = Number(it.fontSize || 0);
      const lw = Number(it.lineWidth || 0);
      if (isUpsideDownAngle(rot)) {
        issues.push({
          sev: "WARN",
          kind: "UPSIDE_DOWN",
          pid: it.pid,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: suggestUprightAngle(rot),
          fontSize: fs,
          lineWidth: lw,
          msg: "朝向 " + rot.toFixed(0) + "° 倒置难读，建议扶正为 " + suggestUprightAngle(rot) + "°。",
        });
      }
      if (fs > 0 && fs < minFont) {
        issues.push({
          sev: "WARN",
          kind: "TINY_FONT",
          pid: it.pid,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: suggestUprightAngle(rot),
          fontSize: fs,
          lineWidth: lw,
          msg: "字高 " + fs.toFixed(1) + " mil 小于门槛 " + minFont + " mil，制板丝印易糊字。",
        });
      } else if (lw > 0 && lw < minStroke) {
        issues.push({
          sev: "WARN",
          kind: "THIN_STROKE",
          pid: it.pid,
          text: it.text || it.designator || "-",
          rotation: rot,
          suggestedRot: suggestUprightAngle(rot),
          fontSize: fs,
          lineWidth: lw,
          msg: "丝印线宽 " + lw.toFixed(1) + " mil 低于 " + minStroke + " mil 嘉立创清晰印刷下限。",
        });
      }
    }
    return issues;
  }

  return {
    isGndNet,
    isPowerNet,
    isAnonNet,
    safeGet,
    levenshtein,
    classifyNetsForRules,
    extractPointsFromPolygonSource,
    extractOutlineBBox,
    planGndStitchVias,
    parseEasyEdaNetlistJson,
    analyzeSchematicData,
    generateBoardPinsArtifacts,
    normAngle360,
    isUpsideDownAngle,
    suggestUprightAngle,
    auditSilkscreenItems,
  };
});
