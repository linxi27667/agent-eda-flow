'use strict';
/**
 * lint.js — geometric / readability review of a schematic sheet.
 *
 * validate.js answers "is this well formed", erc.js answers "is this
 * electrically right". This answers the question a human reviewer asks next:
 * "can I read it?" Overlapping symbols, wires cutting through bodies, parts
 * outside their block frame, off-grid coordinates, text on top of a part.
 *
 * Every finding is mechanical, so the same check runs in CI, in build and in
 * the eval harness — and a score makes progress measurable.
 *
 * Codes: L001-L009 as listed in RULES below.
 */

const fs = require('fs');
const path = require('path');
const E = require('./eprj3');
const G = require('./geom');
const P = require('./parts');
const N = require('./netlist');
const { partExtent } = require('./design');

const RULES = {
  L001: { level: 'error', weight: 10, text: 'symbols overlap' },
  L002: { level: 'error', weight: 6, text: 'part outside every block frame' },
  L003: { level: 'error', weight: 6, text: 'non-orthogonal wire' },
  L004: { level: 'error', weight: 10, text: 'wire crosses a symbol body' },
  L005: { level: 'warn', weight: 3, text: 'block frames overlap' },
  L006: { level: 'warn', weight: 3, text: 'text sits on top of a part' },
  L007: { level: 'warn', weight: 3, text: 'part outside the drawing frame' },
  L008: { level: 'warn', weight: 1, text: 'coordinate off the 10 mil grid' },
  L009: { level: 'warn', weight: 2, text: 'net label sits on a part' },
  L010: { level: 'warn', weight: 2, text: 'wire endpoint dangles (touches nothing)' },
  L011: { level: 'error', weight: 10, text: 'element overlaps drawing frame title block' }
};

// Drawing frame extent in the SAME units as the sheet records (10 mil — the
// official A4 frame is Width 1170 × Height 825). FRAME_A4 is the fallback for
// sheets without a recognised frame.
const FRAME_A4 = { x1: 0, y1: 0, x2: 1170, y2: 825 };
const FRAME = FRAME_A4;
const GRID = 10;

function isBlockRect(rect) {
  return (rect.x2 - rect.x1) > 80 && (rect.y2 - rect.y1) > 80;
}

function collectSheet(file) {
  const { docs, main } = N.readSheet(file);
  const symbolByUuid = new Map();
  for (const d of docs) {
    if (d.docType !== 'SYMBOL') continue;
    symbolByUuid.set(d.uuid, P.parseSymbolEntry({
      symbolDoc: d.records.map((r) => E.formatRecord(r.head, r.body))
    }));
  }
  const parts = [];
  const rects = [];
  const texts = [];
  const labels = [];
  const segs = [];
  const wireIds = new Set(main.records.filter((r) => r.type === 'WIRE').map((r) => r.id));
  const compIds = new Set(main.records.filter((r) => r.type === 'COMPONENT').map((r) => r.id));
  const attrs = main.records.filter((r) => r.type === 'ATTR' && r.body);

  for (const r of main.records) {
    if (r.type === 'COMPONENT') {
      const b = r.body || {};
      const mine = attrs.filter((a) => a.body.parentId === r.id);
      const des = mine.find((a) => a.body.key === 'Designator');
      const symAttr = mine.find((a) => a.body.key === 'Symbol');
      const sym = symAttr ? symbolByUuid.get(symAttr.body.value) : null;
      const ref = (des && des.body.value) || '?';
      // multi-part units all store the base designator (U34); add the part
      // ordinal for readable findings (U34.2) without touching the file
      const unit = b.partId && /\.(\d+)$/.exec(String(b.partId));
      const label = unit && ref !== '?' ? `${ref}.${unit[1]}` : ref;
      // multi-part: a COMPONENT references one PART; show only that part's pins
      const sym2 = P.partView(sym, b.partId);
      const extent = sym2 ? partExtent(sym2, b.x, b.y, b.rotation || 0) : null;
      parts.push({ ref: label, x: b.x, y: b.y, rotation: b.rotation || 0, sym: sym2, extent });
    } else if (r.type === 'RECT') {
      const b = r.body;
      rects.push({ rect: G.rect(b.dotX1, b.dotY1, b.dotX2, b.dotY2) });
    } else if (r.type === 'TEXT') {
      texts.push({
        x: r.body.x,
        y: r.body.y,
        value: r.body.value,
        size: r.body.fontSize || 10,
        align: r.body.align || 'LEFT_BOTTOM',
        rotation: r.body.rotation || 0
      });
    } else if (r.type === 'LINE' && r.body && wireIds.has(r.body.lineGroup)) {
      segs.push({ x1: r.body.startX, y1: r.body.startY, x2: r.body.endX, y2: r.body.endY, wire: r.body.lineGroup });
    }
  }
  // NET labels live on the WIRE's ATTR, positioned at the wire midpoint.
  for (const a of attrs) {
    if (a.body.key !== 'NET' || !wireIds.has(a.body.parentId)) continue;
    if (typeof a.body.x !== 'number' || typeof a.body.y !== 'number') continue;
    labels.push({ x: a.body.x, y: a.body.y, net: a.body.value });
  }
  void compIds;
  return { parts, rects, texts, labels, segs };
}

/** Frame extent and optional title-block keepout rect of one sheet. */
function frameInfoOf(file) {
  const { docs, main } = N.readSheet(file);
  let width = FRAME_A4.x2;
  let height = FRAME_A4.y2;
  let bladeWidth = 10;
  let titleBlockFlag = null;
  let titleBlockPos = '3';
  let frameSymUuid = null;

  for (const d of docs) {
    if (d.docType !== 'DEVICE') continue;
    const meta = d.records.find((r) => r.type === 'META');
    if (!meta || !meta.body || !String(meta.body.title || '').startsWith('Drawing-Symbol')) continue;
    const a = meta.body.attributes || {};
    const w = Number(a.Width), h = Number(a.Height);
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      width = w;
      height = h;
    }
    const bw = Number(a['Blade Width']);
    if (Number.isFinite(bw) && bw >= 0) bladeWidth = bw;
    if (a['Title Block'] !== undefined && a['Title Block'] !== null && String(a['Title Block']).trim() !== '') {
      titleBlockFlag = String(a['Title Block']).trim();
    }
    if (a['Title Block Position'] !== undefined && a['Title Block Position'] !== null && String(a['Title Block Position']).trim() !== '') {
      titleBlockPos = String(a['Title Block Position']).trim();
    }
    if (a.Symbol) frameSymUuid = String(a.Symbol);
    break;
  }

  const attrs = main.records.filter((r) => r.type === 'ATTR' && r.body);
  for (const r of main.records) {
    if (r.type !== 'COMPONENT' || !r.body) continue;
    const mine = attrs.filter((a) => a.body.parentId === r.id);
    const kv = new Map();
    for (const a of mine) {
      if (a.body.key && a.body.value !== undefined && a.body.value !== null && String(a.body.value).trim() !== '') {
        kv.set(String(a.body.key), String(a.body.value).trim());
      }
    }
    const devNameJson = String((r.body.attrs && r.body.attrs.DeviceName) || '');
    const isFrame = devNameJson.includes('Drawing-Symbol')
      || String(kv.get('DeviceName') || '').includes('Drawing-Symbol')
      || (!kv.has('Designator') && !kv.has('Global Net Name') && (kv.has('Width') || kv.has('Title Block')));
    if (!isFrame) continue;
    const w = Number(kv.get('Width')), h = Number(kv.get('Height'));
    if (Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0) {
      width = w;
      height = h;
    }
    const bw = Number(kv.get('Blade Width'));
    if (Number.isFinite(bw) && bw >= 0) bladeWidth = bw;
    if (kv.has('Title Block')) titleBlockFlag = kv.get('Title Block');
    if (kv.has('Title Block Position')) titleBlockPos = kv.get('Title Block Position');
    if (kv.has('Symbol')) frameSymUuid = kv.get('Symbol');
    break;
  }

  let tableW = 700;
  let tableH = 180;
  let tableTop = null;
  let hasTable = false;
  for (const d of docs) {
    if (d.docType !== 'SYMBOL') continue;
    const meta = d.records.find((r) => r.type === 'META');
    const isFrameSym = (frameSymUuid && d.uuid === frameSymUuid)
      || (meta && meta.body && Number(meta.body.docType) === 20);
    if (!isFrameSym) continue;
    const tbl = d.records.find((r) => r.type === 'TABLE' && r.body);
    if (tbl && tbl.body) {
      hasTable = true;
      if (Array.isArray(tbl.body.colSizes) && tbl.body.colSizes.length) {
        const cw = tbl.body.colSizes.reduce((acc, v) => acc + (Number(v) || 0), 0);
        if (cw > 10) tableW = Math.round(cw * 100) / 100;
      }
      if (Array.isArray(tbl.body.rowSizes) && tbl.body.rowSizes.length) {
        const rh = tbl.body.rowSizes.reduce((acc, v) => acc + (Number(v) || 0), 0);
        if (rh > 10) tableH = Math.round(rh * 100) / 100;
      }
      const sy = Number(tbl.body.startY);
      if (Number.isFinite(sy) && sy > tableH) tableTop = sy;
    }
    break;
  }

  const frame = { x1: 0, y1: 0, x2: width, y2: height };
  const tbEnabled = titleBlockFlag === '1' || (titleBlockFlag === null && hasTable);
  let titleBlock = null;
  if (tbEnabled) {
    const topEdge = Math.min(height, tableTop !== null ? tableTop : (bladeWidth + tableH + 3));
    if (titleBlockPos === '4') {
      titleBlock = { x1: 0, y1: 0, x2: Math.min(width, bladeWidth + tableW), y2: topEdge };
    } else if (titleBlockPos === '2') {
      titleBlock = { x1: Math.max(0, width - bladeWidth - tableW), y1: Math.max(0, height - topEdge), x2: width, y2: height };
    } else if (titleBlockPos === '1') {
      titleBlock = { x1: 0, y1: Math.max(0, height - topEdge), x2: Math.min(width, bladeWidth + tableW), y2: height };
    } else {
      titleBlock = { x1: Math.max(0, width - bladeWidth - tableW), y1: 0, x2: width, y2: topEdge };
    }
  }
  const isStdA4A3 = (width <= 1700 && height <= 1200) && (width >= 1100 && height >= 750);
  return { frame, titleBlock, isStdA4A3 };
}

function frameOf(file) {
  return frameInfoOf(file).frame;
}

function rectsOverlapWithEps(a, b, eps = 1) {
  return (Math.min(a.x2, b.x2) - Math.max(a.x1, b.x1)) > eps
    && (Math.min(a.y2, b.y2) - Math.max(a.y1, b.y1)) > eps;
}

function approxTextRect(t) {
  const s = String(t.value || '');
  const sz = Math.max(Number(t.size) || 10, 6);
  let w = 0;
  for (const ch of s) w += ch.charCodeAt(0) > 127 ? sz * 0.93 : sz * 0.53;
  let h = Math.max(sz * 1.04, 7.2);
  if (Math.abs(Math.round(Number(t.rotation) || 0)) % 180 === 90) {
    const tmp = w; w = h; h = tmp;
  }
  const al = String(t.align || 'LEFT_BOTTOM').toUpperCase();
  let x1 = t.x, x2 = t.x + w;
  if (al.startsWith('RIGHT')) { x1 = t.x - w; x2 = t.x; }
  else if (al.startsWith('CENTER')) { x1 = t.x - w / 2; x2 = t.x + w / 2; }
  let y1 = t.y, y2 = t.y + h;
  if (al.endsWith('TOP')) { y1 = t.y - h; y2 = t.y; }
  else if (al.endsWith('MIDDLE') || al === 'CENTER') { y1 = t.y - h / 2; y2 = t.y + h / 2; }
  return { x1, y1, x2, y2 };
}

function lintSheet(file, sheetLabel) {
  const { frame: FRAME, titleBlock, isStdA4A3 } = frameInfoOf(file);
  const findings = [];
  const add = (code, msg, extra) => {
    const rule = RULES[code];
    findings.push(Object.assign({ code, level: rule.level, msg }, extra || {}));
  };
  const { parts, rects, texts, labels, segs } = collectSheet(file);
  const real = parts.filter((p) => p.ref !== '?' && p.extent);
  const blocks = rects.filter((r) => isBlockRect(r.rect));

  // L001 — symbol overlap
  for (let i = 0; i < real.length; i += 1) {
    for (let j = i + 1; j < real.length; j += 1) {
      if (G.rectsOverlap(G.expand(real[i].extent, -6), G.expand(real[j].extent, -6))) {
        add('L001', `${real[i].ref} and ${real[j].ref} overlap`, { refs: [real[i].ref, real[j].ref] });
      }
    }
  }

  // L002 — part outside every block frame
  if (blocks.length) {
    for (const p of real) {
      const inside = blocks.some((b) => G.rectContainsRect(b.rect, p.extent));
      if (!inside) add('L002', `${p.ref} is not fully inside a block frame`, { ref: p.ref });
    }
  }

  // L005 — block frames overlapping each other
  for (let i = 0; i < blocks.length; i += 1) {
    for (let j = i + 1; j < blocks.length; j += 1) {
      if (G.rectsOverlap(blocks[i].rect, blocks[j].rect)) {
        add('L005', `block frames overlap at ${JSON.stringify(blocks[i].rect)} / ${JSON.stringify(blocks[j].rect)}`);
      }
    }
  }

  // L003 / L004 / L010 — wires
  // The wire-crossing rule judges the SYMBOL BODY (PART BBOX), not the whole
  // part extent: since 1.16.0 wires attach at the pin hotspot, which lies
  // inside the extent by definition — testing the extent would flag every
  // legitimate stub.
  const bodyRectOf = (p) => {
    if (!p.sym || !p.sym.bbox) return p.extent;
    const b = p.sym.bbox;
    const corners = [[b.x1, b.y1], [b.x2, b.y1], [b.x2, b.y2], [b.x1, b.y2]]
      .map(([x, y]) => G.rotate(x, y, p.rotation))
      .map((r) => ({ x: p.x + r.x, y: p.y + r.y }));
    return G.bboxOfPoints(corners);
  };
  const endpoints = new Map();
  for (const s of segs) {
    if (!G.isOrthogonal(s)) {
      add('L003', `wire segment ${s.x1},${s.y1} → ${s.x2},${s.y2} is not orthogonal`);
    }
    for (const p of real) {
      // sample the middle of the segment: a route legitimately leaves its own
      // pin inside that symbol's extent, so the ends cannot be probed.
      const body = G.expand(bodyRectOf(p), -4);
      for (const t of [0.3, 0.5, 0.7]) {
        const pt = { x: s.x1 + (s.x2 - s.x1) * t, y: s.y1 + (s.y2 - s.y1) * t };
        if (G.rectContains(body, pt)) {
          add('L004', `a wire crosses ${p.ref}`, { ref: p.ref, seg: s });
          break;
        }
      }
    }
    for (const k of [`${G.round(s.x1)},${G.round(s.y1)}`, `${G.round(s.x2)},${G.round(s.y2)}`]) {
      endpoints.set(k, (endpoints.get(k) || 0) + 1);
    }
  }
  // a wire end is fine when another wire end or a pin lands on it
  const pinKeys = new Set();
  for (const p of parts) {
    // power flags / ports connect at their ORIGIN and carry no symbol pins
    if (p.ref === '?' || !p.sym) pinKeys.add(`${G.round(p.x)},${G.round(p.y)}`);
    if (!p.sym) continue;
    for (const pin of p.sym.pins) {
      const t = G.pinTip(pin, p.x, p.y, p.rotation);
      pinKeys.add(`${G.round(t.x)},${G.round(t.y)}`);
    }
  }
  // Labels are intentional wire terminations: a dangling end there is by design.
  for (const l of labels) pinKeys.add(`${G.round(l.x)},${G.round(l.y)}`);
  // A wire end is valid when it meets another wire end (junction/corner),
  // lands on another wire's body (T), or hits a pin / flag / port / label
  // anchor. There is NO blanket exemption for named wires: in an authored
  // file every wire carries a net, and a 1-mil miss against a pin tip must be
  // reported instead of passing lint at 100/100.
  const onOtherSeg = (s, x, y) => segs.some((o) => o !== s
    && !(Math.abs(o.x1 - x) < 0.01 && Math.abs(o.y1 - y) < 0.01)
    && !(Math.abs(o.x2 - x) < 0.01 && Math.abs(o.y2 - y) < 0.01)
    && G.pointSegDist({ x, y }, o) < 0.01);
  for (const s of segs) {
    for (const [x, y] of [[s.x1, s.y1], [s.x2, s.y2]]) {
      const k = `${G.round(x)},${G.round(y)}`;
      if ((endpoints.get(k) || 0) >= 2) continue;   // two wire ends meet
      if (pinKeys.has(k)) continue;
      if (onOtherSeg(s, x, y)) continue;
      add('L010', `wire endpoint ${k} touches nothing`, { at: k });
    }
  }

  // L006 — text on top of a part
  for (const t of texts) {
    const hit = real.find((p) => G.rectContains(p.extent, { x: t.x, y: t.y }));
    if (hit) add('L006', `text "${t.value}" overlaps ${hit.ref}`, { ref: hit.ref });
  }

  // L009 — net label on top of a part
  for (const l of labels) {
    const hit = real.find((p) => G.rectContains(G.expand(p.extent, -10), { x: l.x, y: l.y }));
    if (hit) add('L009', `label "${l.net}" sits on ${hit.ref}`, { ref: hit.ref });
  }

  // L007 — outside the drawing frame
  for (const p of real) {
    if (!G.rectContainsRect(FRAME, p.extent)) {
      add('L007', `${p.ref} is outside the A4 drawing frame`, { ref: p.ref });
    }
  }

  // L008 — grid alignment
  // Half-grid-symmetric symbols (even pin count / SYS_LIB pins at ±5) placed
  // on a 5-unit half-grid so ALL pin tips land squarely on the 10-unit wire
  // grid are intentional pin-aligned placements (zero NETOBJECTONGRID in Pro).
  for (const p of real) {
    const originOff = p.x % GRID !== 0 || p.y % GRID !== 0;
    if (!originOff) continue;
    const onHalfGrid = p.x % 5 === 0 && p.y % 5 === 0;
    const pinsAllOnGrid = onHalfGrid && p.sym && Array.isArray(p.sym.pins) && p.sym.pins.length > 0
      && p.sym.pins.every((pin) => {
        const t = G.pinTip(pin, p.x, p.y, p.rotation);
        return Math.abs(G.round(t.x) % GRID) < 0.01 && Math.abs(G.round(t.y) % GRID) < 0.01;
      });
    if (!pinsAllOnGrid) {
      add('L008', `${p.ref} origin ${p.x},${p.y} is off the ${GRID} mil grid`, { ref: p.ref });
    }
  }

  // L011 — standard A4 (1170x825) / A3 (1680x1170) drawing frame title block keepout overlap
  if (titleBlock && isStdA4A3) {
    const tbDesc = `[${titleBlock.x1},${titleBlock.y1},${titleBlock.x2},${titleBlock.y2}]`;
    for (const p of real) {
      let pinInside = false;
      if (p.sym && Array.isArray(p.sym.pins)) {
        for (const pin of p.sym.pins) {
          const tip = G.pinTip(pin, p.x, p.y, p.rotation);
          if (tip.x > titleBlock.x1 + 1 && tip.x < titleBlock.x2 - 1 && tip.y > titleBlock.y1 + 1 && tip.y < titleBlock.y2 - 1) {
            pinInside = true;
            break;
          }
        }
      }
      if (rectsOverlapWithEps(p.extent, titleBlock, 1) || pinInside) {
        add('L011', `${p.ref} overlaps drawing frame title block ${tbDesc}`, { ref: p.ref, titleBlock });
      }
    }
    for (const b of blocks) {
      const isOuterBorder = b.rect.x1 <= 15 && b.rect.x2 >= FRAME.x2 - 15 && b.rect.y1 <= 15 && b.rect.y2 >= FRAME.y2 - 15;
      if (!isOuterBorder && rectsOverlapWithEps(b.rect, titleBlock, 1)) {
        add('L011', `block frame ${JSON.stringify(b.rect)} overlaps drawing frame title block ${tbDesc}`, { rect: b.rect, titleBlock });
      }
    }
    for (const t of texts) {
      if (!String(t.value || '').trim()) continue;
      if (rectsOverlapWithEps(approxTextRect(t), titleBlock, 1)) {
        add('L011', `text "${t.value}" overlaps drawing frame title block ${tbDesc}`, { text: t.value, titleBlock });
      }
    }
  }

  const score = Math.max(0, 100 - findings.reduce((n, f) => n + RULES[f.code].weight, 0));
  return { sheet: sheetLabel, file, findings, score, counts: { parts: real.length, wires: segs.length } };
}

/** Lint every sheet of a project. */
function lintProject(dir) {
  const project = E.Project.load(dir);
  const sheets = [];
  for (const sheet of Object.values(project.profile.sheets)) {
    const file = project.sheetFile(sheet);
    if (!fs.existsSync(file)) continue;
    const sch = project.profile.schematics[sheet.schematic_uuid];
    sheets.push(lintSheet(file, `${sch ? sch.name : '?'}/${sheet.title}`));
  }
  const all = sheets.flatMap((s) => s.findings);
  return {
    sheets,
    findings: all,
    errors: all.filter((f) => f.level === 'error').length,
    warnings: all.filter((f) => f.level === 'warn').length,
    score: sheets.length ? Math.round(sheets.reduce((n, s) => n + s.score, 0) / sheets.length) : 0
  };
}

module.exports = { RULES, lintSheet, lintProject, collectSheet, frameInfoOf, FRAME, GRID };
void path;
