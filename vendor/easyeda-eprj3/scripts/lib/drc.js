'use strict';
/**
 * drc.js — PCB design rule check.
 *
 * Reads the finished .epcb2 (not the plan), so it judges what is actually in
 * the file: copper spacing, track width, board-edge clearance, unrouted nets
 * and pour presence. Everything is AABB geometry — good enough for the boards
 * this skill produces, and it never depends on the router's own bookkeeping.
 *
 * Codes:
 *   D001 copper-to-copper spacing below clearance (different nets); also
 *        two pads of ONE footprint overlapping on different nets — that is a
 *        shorted land pattern, not a spacing quibble
 *   D002 track width below the minimum
 *   D003 copper too close to the board edge (measured against the real
 *        outline polygon when the path has 3+ points, not its bbox)
 *   D004 net with 2+ pads is not fully connected by copper
 *   D005 board outline missing / degenerate
 *   D006 no copper pour on a ground net (warning)
 *   D007 pad with no net (warning)
 *   D008 via drill/size out of range
 *   D009 drill below the manufacturing minimum (DFM)
 *   D010 annular ring below the minimum (DFM, warning)
 *   D011 silkscreen text overlapping a copper pad (DFM, warning)
 *   D012 same-net track segments meeting at an acute angle (DFM, warning)
 *   D013 footprint body extents overlap (DFM/error)
 *   D014 footprint body outside the board outline (error)
 */

const fs = require('fs');
const path = require('path');
const E = require('./eprj3');
const G = require('./geom');
const P = require('./parts');

const EDGE_CONN_REF_RE = /^(?:J|CN|SW|CON|P|USB|HDMI|RJ|TF|SIM|JACK)\d+[A-Za-z0-9_]*$/i;
const NON_OVERHANG_REF_RE = /^(?:U|R|C|L|D|Q|F|X|Y|FB|LED|TVS|RV|RLY|TP|MH|MARK|FID|ZD)\d/i;
const MECH_SHIELD_NET_RE = /^(?:|NC|DNC\d*|N\/C|GND\w*|AGND\w*|DGND\w*|PGND\w*|FGND\w*|SGND\w*|CGND\w*|CHASSIS\w*|SHIELD\w*|EARTH\w*|PE|VSS\w*|SHELL\w*|MOUNT\w*|MECH\w*|.*(?:_GND|_SHIELD|_CHASSIS|_FGND|_EARTH))$/i;
const MECH_PAD_NUM_RE = /^(?:SH\d*|MH\d*|MP\d*|MT\d*|M\d+|S[1-9]\d*|G[1-9]\d*|SHELL\d*|CASE\d*|TAB\d*|GND\d*|NPTH\d*|H\d+)$/i;
const OVERHEAD_MECH_TITLE_RE = /(?:heatsink|heat[-_ ]?sink|散热|shield[-_ ]?can|shield[-_ ]?frame|屏蔽罩|bracket|mounting[-_ ]?frame|standoff|spacer|螺丝|螺母|\bscrew\b|\bnut\b|\bbolt\b)/i;
const HOLLOW_CONNECTOR_FP_RE = /(?:TF[-_]?(?:PUSH|SMD|CARD|SLOT)|MICRO[-_]?SD|SD[-_]?CARD|SD[-_]?SLOT|RJ[-_]?(?:45|11|12)|MAGJACK|HDMI|USB[-_]?(?:A|B|C|MICRO|MINI)|TYPE[-_]?C|AUDIO|JACK|PJ[-_]?\d+|FPC|FFC|SIM[-_]?(?:CARD|SLOT|SMD)|CARD[-_]?SLOT|SATA|DISPLAYPORT|DP[-_]?CONN|MINI[-_]?DP|QSFP|SFP)/i;
const HOLLOW_CONNECTOR_REF_RE = /^(?:RJ|HDMI|USB|CARD|TF|SD|SIM|AUDIO|JACK|FPC|FFC|TYPEC)\d*$/i;
const MAX_EDGE_OVERHANG_MIL = 200;
const MAX_D014_OVERHANG_RATIO = 0.50;
const MAX_D014_STRAIGHT_SHELL_OVERHANG_MIL = 65;
const MAX_D014_FLANGE_ARC_RECESS_MIL = 15;

function satPolysOverlap(polyA, polyB, eps = 0.05) {
  if (!Array.isArray(polyA) || !Array.isArray(polyB) || polyA.length < 3 || polyB.length < 3) return false;
  for (const poly of [polyA, polyB]) {
    for (let i = 0; i < poly.length; i += 1) {
      const a = poly[i];
      const b = poly[(i + 1) % poly.length];
      const ex = b.x - a.x;
      const ey = b.y - a.y;
      const elen = Math.hypot(ex, ey);
      if (elen < 1e-9) continue;
      const nx = -ey / elen;
      const ny = ex / elen;
      let minA = Infinity; let maxA = -Infinity;
      for (const p of polyA) {
        const d = p.x * nx + p.y * ny;
        if (d < minA) minA = d;
        if (d > maxA) maxA = d;
      }
      let minB = Infinity; let maxB = -Infinity;
      for (const p of polyB) {
        const d = p.x * nx + p.y * ny;
        if (d < minB) minB = d;
        if (d > maxB) maxB = d;
      }
      if (maxA - eps <= minB || maxB - eps <= minA) return false;
    }
  }
  return true;
}

function cornerArcRecessMil(outlinePts, bb, side, perpLo, perpHi) {
  if (!Array.isArray(outlinePts) || outlinePts.length < 3) return 0;
  let worst = 0;
  for (const q of [perpLo, perpHi]) {
    const hits = [];
    for (let i = 0; i < outlinePts.length; i += 1) {
      const a = outlinePts[i];
      const b = outlinePts[(i + 1) % outlinePts.length];
      if (side === 'left' || side === 'right') {
        if ((a.y <= q && q <= b.y) || (b.y <= q && q <= a.y)) {
          if (Math.abs(b.y - a.y) < 1e-6) hits.push(a.x, b.x);
          else hits.push(a.x + ((q - a.y) / (b.y - a.y)) * (b.x - a.x));
        }
      } else if ((a.x <= q && q <= b.x) || (b.x <= q && q <= a.x)) {
        if (Math.abs(b.x - a.x) < 1e-6) hits.push(a.y, b.y);
        else hits.push(a.y + ((q - a.x) / (b.x - a.x)) * (b.y - a.y));
      }
    }
    if (!hits.length) continue;
    if (side === 'left') worst = Math.max(worst, Math.min(...hits) - bb.x1);
    else if (side === 'right') worst = Math.max(worst, bb.x2 - Math.max(...hits));
    else if (side === 'bottom') worst = Math.max(worst, Math.min(...hits) - bb.y1);
    else worst = Math.max(worst, bb.y2 - Math.max(...hits));
  }
  return Math.max(0, worst);
}

function readEdgeConnectorDecls(file, opts) {
  if (opts && opts.edgeConnectors && typeof opts.edgeConnectors === 'object') {
    return opts.edgeConnectors;
  }
  if (!file || typeof file !== 'string') return {};
  const fileDir = path.dirname(path.resolve(file));
  const projDir = path.resolve(fileDir, '..');
  const candidates = [
    path.join(fileDir, 'board-plan.json'),
    path.join(projDir, 'board-plan.json'),
    path.join(fileDir, 'design.json'),
    path.join(projDir, 'design.json')
  ];
  for (const cand of candidates) {
    try {
      if (!fs.existsSync(cand)) continue;
      const raw = JSON.parse(fs.readFileSync(cand, 'utf8'));
      const decls = (raw && raw.edge_connectors) || (raw && raw.board && raw.board.edge_connectors) || (raw && raw.pcb && raw.pcb.edge_connectors);
      if (decls && typeof decls === 'object') return decls;
    } catch { /* ignore unreadable config */ }
  }
  return {};
}

function getStraightEdgeFlatSpans(outlinePts) {
  if (!Array.isArray(outlinePts) || outlinePts.length < 3) return null;
  const bb = G.bboxOfPoints(outlinePts);
  if (!bb) return null;
  const tol = 0.5;
  const spans = { left: null, right: null, bottom: null, top: null };
  const update = (key, lo, hi) => {
    if (!spans[key] || (hi - lo) > (spans[key][1] - spans[key][0])) spans[key] = [lo, hi];
  };
  for (let i = 0; i < outlinePts.length; i += 1) {
    const a = outlinePts[i];
    const b = outlinePts[(i + 1) % outlinePts.length];
    if (Math.abs(a.x - bb.x1) <= tol && Math.abs(b.x - bb.x1) <= tol) update('left', Math.min(a.y, b.y), Math.max(a.y, b.y));
    if (Math.abs(a.x - bb.x2) <= tol && Math.abs(b.x - bb.x2) <= tol) update('right', Math.min(a.y, b.y), Math.max(a.y, b.y));
    if (Math.abs(a.y - bb.y1) <= tol && Math.abs(b.y - bb.y1) <= tol) update('bottom', Math.min(a.x, b.x), Math.max(a.x, b.x));
    if (Math.abs(a.y - bb.y2) <= tol && Math.abs(b.y - bb.y2) <= tol) update('top', Math.min(a.x, b.x), Math.max(a.x, b.x));
  }
  return { bbox: bb, spans };
}

function evaluateEdgeConnectorOverhang(rect, outlinePts, decl) {
  const info = getStraightEdgeFlatSpans(outlinePts);
  if (!info) return { allowed: false, reason: 'missing_outline', sides: [], maxOverhang: 0, ratio: 0 };
  const { bbox: bb, spans } = info;
  const eps = 0.5;
  const overLeft = Math.max(0, bb.x1 - rect.x1);
  const overRight = Math.max(0, rect.x2 - bb.x2);
  const overBottom = Math.max(0, bb.y1 - rect.y1);
  const overTop = Math.max(0, rect.y2 - bb.y2);
  const activeSides = [];
  if (overLeft > eps) activeSides.push(['left', overLeft, Math.max(1, rect.x2 - rect.x1)]);
  if (overRight > eps) activeSides.push(['right', overRight, Math.max(1, rect.x2 - rect.x1)]);
  if (overBottom > eps) activeSides.push(['bottom', overBottom, Math.max(1, rect.y2 - rect.y1)]);
  if (overTop > eps) activeSides.push(['top', overTop, Math.max(1, rect.y2 - rect.y1)]);
  if (activeSides.length > 1) {
    return { allowed: false, reason: 'multi_side_overhang', sides: activeSides.map((s) => s[0]), maxOverhang: Math.max(...activeSides.map((s) => s[1])), ratio: 1 };
  }
  if (activeSides.length === 0) {
    // Corner-arc protrusion without crossing the axis-aligned outer bbox!
    return { allowed: false, reason: 'corner_arc_protrusion', sides: [], maxOverhang: 0, ratio: 0 };
  }
  const [side, overAmt, spanLen] = activeSides[0];
  const ratio = overAmt / spanLen;
  const flat = spans[side];
  const perpLo = (side === 'left' || side === 'right') ? rect.y1 : rect.x1;
  const perpHi = (side === 'left' || side === 'right') ? rect.y2 : rect.x2;
  if (!flat) {
    return { allowed: false, reason: 'corner_arc_protrusion', sides: [side], maxOverhang: overAmt, ratio };
  }
  if (perpLo < flat[0] - eps || perpHi > flat[1] + eps) {
    const recess = cornerArcRecessMil(outlinePts, bb, side, perpLo, perpHi);
    if (!(overAmt <= MAX_D014_STRAIGHT_SHELL_OVERHANG_MIL && recess <= MAX_D014_FLANGE_ARC_RECESS_MIL && ratio < MAX_D014_OVERHANG_RATIO)) {
      return { allowed: false, reason: 'corner_arc_protrusion', sides: [side], maxOverhang: overAmt, ratio };
    }
  }
  if (decl && typeof decl === 'object') {
    const declSide = String(decl.socket_side || decl.side || '').trim().toLowerCase();
    const maxDecl = Number(decl.max_overhang_mil ?? decl.overhang_mil ?? NaN);
    if (declSide && declSide !== side) {
      return { allowed: false, reason: 'non_socket_side_overhang', sides: [side], maxOverhang: overAmt, ratio };
    }
    if (Number.isFinite(maxDecl) && overAmt > maxDecl + 0.5) {
      return { allowed: false, reason: 'exceeds_declared_overhang', sides: [side], maxOverhang: overAmt, ratio };
    }
    if (ratio >= MAX_D014_OVERHANG_RATIO) {
      return { allowed: false, reason: 'overhang_exceeds_half_body', sides: [side], maxOverhang: overAmt, ratio };
    }
    return { allowed: true, reason: 'declared_edge_connector', sides: [side], maxOverhang: overAmt, ratio };
  }
  // Undeclared connector: strictly single straight edge, zero corner-arc overlap, and < 50% suspended body.
  if (ratio >= MAX_D014_OVERHANG_RATIO) {
    return { allowed: false, reason: 'overhang_exceeds_half_body', sides: [side], maxOverhang: overAmt, ratio };
  }
  return { allowed: true, reason: 'single_straight_edge_overhang', sides: [side], maxOverhang: overAmt, ratio };
}

function netKey(n) {
  return String(n || '').trim().toUpperCase();
}

function isCopperLayerId(lid) {
  if (lid === undefined || lid === null) return true;
  const n = Number(lid);
  return n === 1 || n === 2 || (n >= 15 && n <= 46);
}

/**
 * Determine whether flush/overhanging edge-connector mechanical shield/GND pads
 * are exempted from D003.
 *   'enabled'  — explicit opts.edgeOverhangAllow / --allow-edge-overhang / board-plan.json / design.json
 *   'disabled' — explicit opts.strictEdge / opts.edgeOverhangAllow=false / --strict-edge / config=false
 *   'auto'     — auto-exempt mechanical shield/GND lugs on edge-straddling or flush connectors
 */
function resolveEdgeOverhangMode(file, opts) {
  if (opts) {
    if (opts.strictEdge === true || opts.edgeOverhangAllow === false) return 'disabled';
    if (opts.edgeOverhangAllow === true) return 'enabled';
  }
  const argv = Array.isArray(process.argv) ? process.argv : [];
  if (argv.includes('--strict-edge')) return 'disabled';
  if (argv.includes('--allow-edge-overhang')) return 'enabled';
  if (file && typeof file === 'string') {
    const fileDir = path.dirname(path.resolve(file));
    const projDir = path.resolve(fileDir, '..');
    const parentDir = path.resolve(projDir, '..');
    const candidates = [
      path.join(fileDir, 'board-plan.json'),
      path.join(projDir, 'board-plan.json'),
      path.join(parentDir, 'board-plan.json'),
      path.join(fileDir, 'design.json'),
      path.join(projDir, 'design.json')
    ];
    for (const cand of candidates) {
      try {
        if (!fs.existsSync(cand)) continue;
        const raw = JSON.parse(fs.readFileSync(cand, 'utf8'));
        if (raw && typeof raw.edge_overhang_allow === 'boolean') {
          return raw.edge_overhang_allow ? 'enabled' : 'disabled';
        }
        if (raw && raw.board && typeof raw.board.edge_overhang_allow === 'boolean') {
          return raw.board.edge_overhang_allow ? 'enabled' : 'disabled';
        }
        if (raw && raw.pcb && typeof raw.pcb.edge_overhang_allow === 'boolean') {
          return raw.pcb.edge_overhang_allow ? 'enabled' : 'disabled';
        }
      } catch { /* ignore unreadable config */ }
    }
  }
  return 'auto';
}

const RULES = {
  D001: { level: 'error', weight: 12, text: 'copper-to-copper spacing' },
  D002: { level: 'error', weight: 8, text: 'track narrower than the minimum' },
  D003: { level: 'error', weight: 8, text: 'copper too close to the board edge' },
  D004: { level: 'error', weight: 12, text: 'net not fully routed' },
  D005: { level: 'error', weight: 10, text: 'board outline missing or degenerate' },
  D006: { level: 'warn', weight: 4, text: 'no ground pour' },
  D007: { level: 'warn', weight: 2, text: 'pad without a net' },
  D008: { level: 'warn', weight: 2, text: 'via geometry out of range' },
  D009: { level: 'error', weight: 6, text: 'drill below the manufacturing minimum' },
  D010: { level: 'warn', weight: 3, text: 'annular ring below the minimum' },
  D011: { level: 'warn', weight: 2, text: 'silkscreen text overlaps a pad' },
  D012: { level: 'warn', weight: 2, text: 'track bends at an acute angle' },
  D013: { level: 'error', weight: 6, text: 'footprint body extents overlap' },
  D014: { level: 'error', weight: 6, text: 'footprint body outside the board outline' },
  D015: { level: 'error', weight: 8, text: 'copper or foreign pad too close to slot / cutout hole (< 11.8 mil)' }
};

// minDrill 12 mil = 0.30 mm (JLC basic process); minRing 4 mil ≈ 0.10 mm,
// deliberately below the ~0.15 mm most fabs ask for so the rule warns only on
// clear violations; minAngle 45 keeps a 45° corner/chamfer legal; slotClearance 11.8 mil = 0.30 mm native V4 rule.
const DEFAULTS = { clearance: 10, minTrack: 8, edge: 12, viaMin: 16, viaMax: 60, minDrill: 12, minRing: 4, minAngle: 45, slotClearance: 11.8 };

function docSplit(lines) {
  const docs = [];
  let cur = null;
  for (const l of lines) {
    if (E.isDocHeadLine(l)) {
      const r = E.parseRecord(l);
      cur = { docType: r && r.body && r.body.docType, uuid: r && r.body && r.body.uuid, records: [] };
      docs.push(cur);
    } else if (cur) {
      const r = E.parseRecord(l);
      if (r) cur.records.push(r);
    }
  }
  return docs;
}

/** Extract placed pads and copper from a PCB document. */
function pcbGeometry(file) {
  const lines = E.readLines(file);
  const docs = docSplit(lines);
  const main = docs.find((d) => d.docType === 'PCB') || docs[docs.length - 1]
    // empty/truncated PCB file → no records: D005 reports the missing outline
    || { docType: null, uuid: null, records: [] };
  const fpDocs = new Map();
  for (const d of docs) {
    if (d.docType === 'FOOTPRINT') fpDocs.set(d.uuid, d);
  }
  const recs = main.records;
  const refByComp = new Map();
  for (const r of recs) {
    if (r.type === 'ATTR' && r.body && r.body.key === 'Designator' && r.body.parentId) {
      refByComp.set(r.body.parentId, r.body.value);
    }
  }
  const netByPad = new Map();
  for (const r of recs) {
    if (r.type !== 'PAD_NET') continue;
    let parsed; try { parsed = JSON.parse(r.id); } catch { continue; }
    if (!Array.isArray(parsed) || parsed[0] !== 'PAD_NET') continue;
    netByPad.set(`${parsed[1]}|${parsed[2]}|${parsed[3]}`, r.body.padNet || '');
  }

  const pads = [];
  const footprints = [];   // body extents per placed footprint (L48 POLY+FILL -> L50 -> pad fallback)
  const fpVias = [];       // built-in footprint thermal/shielding vias (counted by D004!)
  const slotHoles = [];    // board cutouts & footprint mechanical slots/holes (11.8 mil EasyEDA Pro rule)

  const detectCircleHole = (pts, rect) => {
    if (!Array.isArray(pts) || pts.length < 12 || !rect) return null;
    const w = rect.x2 - rect.x1;
    const h = rect.y2 - rect.y1;
    if (w <= 0.1 || h <= 0.1 || Math.abs(w - h) > 1.0) return null;
    const cx = (rect.x1 + rect.x2) / 2;
    const cy = (rect.y1 + rect.y2) / 2;
    const radii = pts.map((p) => Math.hypot(p.x - cx, p.y - cy));
    const rMean = radii.reduce((a, b) => a + b, 0) / radii.length;
    if (rMean <= 0.1) return null;
    if (radii.every((r) => Math.abs(r - rMean) <= 0.6)) return { cx, cy, r: rMean };
    return null;
  };
  const extractSubpaths = (rawPath) => {
    if (!Array.isArray(rawPath) || !rawPath.length) return [];
    const subs = Array.isArray(rawPath[0]) ? rawPath : [rawPath];
    const out = [];
    for (const sub of subs) {
      if (!Array.isArray(sub) || !sub.length) continue;
      if (sub[0] === 'CIRCLE' && sub.length >= 4) {
        const cx = Number(sub[1]); const cy = Number(sub[2]); const r = Math.abs(Number(sub[3]));
        if (Number.isFinite(cx) && Number.isFinite(cy) && Number.isFinite(r) && r > 0.1) {
          const ring = [];
          for (let k = 0; k < 16; k += 1) {
            const ang = (2 * Math.PI * k) / 16;
            ring.push({ x: cx + r * Math.cos(ang), y: cy + r * Math.sin(ang) });
          }
          out.push(ring);
        }
        continue;
      }
      const pts = P.pathToPoints(sub);
      if (pts.length >= 3) out.push(pts);
    }
    return out;
  };
  const pushSlotHole = (pts, kind, owner, label) => {
    if (!pts || pts.length < 3) return;
    const rect = G.bboxOfPoints(pts);
    if (!rect || (rect.x2 - rect.x1) < 0.5 || (rect.y2 - rect.y1) < 0.5) return;
    slotHoles.push({
      id: label || `${kind}#${slotHoles.length}`,
      kind,
      owner: owner || '',
      rect,
      pts,
      circle: detectCircleHole(pts, rect)
    });
  };

  for (const r of recs) {
    if (r.type !== 'COMPONENT') continue;
    const b = r.body || {};
    const ref = refByComp.get(r.id) || r.id;
    const fpAttr = recs.find((a) => a.type === 'ATTR' && a.body && a.body.key === 'Footprint' && a.body.parentId === r.id);
    const fpDoc = fpAttr ? fpDocs.get(fpAttr.body.value) : null;
    if (!fpDoc) continue;
    const metaRec = fpDoc.records.find((pr) => pr.type === 'META' && pr.body);
    const fpTitle = String((metaRec && metaRec.body && metaRec.body.title) || '');
    // Footprint body extent: the FOOTPRINT doc's PART BBOX rotated into board
    // coordinates. Pads-only fallback when the doc has no PART record.
    let bodyRect = null;
    const isBot = (b.layerId === 2);
    const xformPt = (lx, ly) => {
      const p = G.rotate(lx, isBot ? -ly : ly, b.angle || 0);
      return { x: G.round(b.x + p.x), y: G.round(b.y + p.y) };
    };
    const partRec = fpDoc.records.find((pr) => pr.type === 'PART' && pr.body && Array.isArray(pr.body.BBOX));
    if (partRec) {
      const [x1, y1, x2, y2] = partRec.body.BBOX;
      const corners = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]].map(([cx, cy]) => xformPt(cx, cy));
      bodyRect = G.bboxOfPoints(corners);
    }
    let hasTht = false;
    const thtPadRects = [];
    const compPadRects = [];
    const compPadPolys = [];
    const compPadsLocal = [];
    const bodyL48Rects = [];
    const bodyL48Polys = [];
    const bodyL50Rects = [];
    const silkL34Rects = [];
    const rawFpVias = [];
    for (const pr of fpDoc.records) {
      if (pr.type === 'PAD') {
        const pb = pr.body;
        const d = pb.defaultPad || {};
        const off = G.rotate(pb.centerX, isBot ? -pb.centerY : pb.centerY, b.angle || 0);
        const net = netByPad.get(`${r.id}|${pb.num}|${pr.id}`) || netByPad.get(`${r.id}|${pb.num}|${pb.elemId}`) || '';
        const rot = ((b.angle || 0) + (pb.padAngle || 0)) * Math.PI / 180;
        const cos = Math.abs(Math.cos(rot)); const sin = Math.abs(Math.sin(rot));
        const pw = d.width || 20; const ph = d.height || 20;
        const padLayer = (pb.layerId === 1 && isBot ? 2 : (pb.layerId === 2 && isBot ? 1 : pb.layerId)) || 1;
        const holeObj = (typeof pb.hole === 'object' && pb.hole) ? pb.hole : null;
        const holeW = holeObj ? (Number(holeObj.width) || 0) : (typeof pb.hole === 'number' ? pb.hole : 0);
        const holeH = holeObj ? (Number(holeObj.height) || holeW) : holeW;
        const holeType = String(holeObj?.holeType || (holeW > 0 ? 'ROUND' : '')).toUpperCase();
        const holeVal = holeW > 0 ? (holeType === 'SLOT' && holeH > 0 ? Math.min(holeW, holeH) : holeW) : null;
        const px = G.round(b.x + off.x);
        const py = G.round(b.y + off.y);
        const rpw = G.round(pw * cos + ph * sin);
        const rph = G.round(pw * sin + ph * cos);
        const isPlated = pb.plated !== false;
        if (!isPlated && holeVal && holeVal > 0.5) {
          const hw = holeW || holeVal;
          const hh = holeH || holeVal;
          const hRing = [];
          for (let k = 0; k < 16; k += 1) {
            const ang = (2 * Math.PI * k) / 16;
            hRing.push(xformPt(pb.centerX + (hw / 2) * Math.cos(ang), pb.centerY + (hh / 2) * Math.sin(ang)));
          }
          pushSlotHole(hRing, 'footprint_hole', ref, `hole(${ref}.NPTH${pb.num})`);
        }
        if (padLayer === 12 || (holeVal && holeVal > 0.1)) {
          hasTht = true;
          const padMargin = 16; // ~0.4mm THT solder-fillet keepout on opposite assembly side
          thtPadRects.push(G.rect(px - rpw / 2 - padMargin, py - rph / 2 - padMargin, px + rpw / 2 + padMargin, py + rph / 2 + padMargin));
        }
        const padObj = {
          ref,
          num: String(pb.num),
          net,
          x: px,
          y: py,
          w: rpw,
          h: rph,
          hole: holeVal,
          holeW: holeW || null,
          holeH: holeH || null,
          holeType: holeType || null,
          layer: padLayer,
          shape: String(d.padType || 'RECT').toUpperCase()
        };
        pads.push(padObj);
        compPadsLocal.push(padObj);
        compPadRects.push(padRect(padObj));
        const pTotalDeg = (b.angle || 0) + (pb.padAngle || 0);
        compPadPolys.push([[-pw / 2, -ph / 2], [pw / 2, -ph / 2], [pw / 2, ph / 2], [-pw / 2, ph / 2]].map(([dx, dy]) => {
          const rp = G.rotate(dx, dy, pTotalDeg);
          return { x: G.round(px + rp.x), y: G.round(py + rp.y) };
        }));
      } else if (pr.type === 'HOLE' && pr.body) {
        const hb = pr.body;
        const hx = Number(hb.centerX || hb.x || 0);
        const hy = Number(hb.centerY || hb.y || 0);
        const hw = Number(hb.width || hb.diameter || (hb.radius ? hb.radius * 2 : 0) || 0);
        const hh = Number(hb.height || hw);
        if (hw > 0.5 && hh > 0.5) {
          const ring = [];
          for (let k = 0; k < 16; k += 1) {
            const ang = (2 * Math.PI * k) / 16;
            ring.push(xformPt(hx + (hw / 2) * Math.cos(ang), hy + (hh / 2) * Math.sin(ang)));
          }
          pushSlotHole(ring, 'footprint_hole', ref, `hole(${ref})`);
        }
      } else if (pr.type === 'SLOTREGION' || pr.type === 'SLOT' || pr.type === 'SLOT_REGION') {
        for (const sub of extractSubpaths(pr.body && pr.body.path)) {
          pushSlotHole(sub.map((pt) => xformPt(pt.x, pt.y)), 'footprint_hole', ref, `slot(${ref})`);
        }
      } else if (pr.type === 'VIA' && pr.body) {
        const vb = pr.body;
        const vcx = Number(vb.centerX !== undefined ? vb.centerX : (vb.x || 0));
        const vcy = Number(vb.centerY !== undefined ? vb.centerY : (vb.y || 0));
        if (Number.isFinite(vcx) && Number.isFinite(vcy)) {
          const vp = xformPt(vcx, vcy);
          const vnetDirect = netByPad.get(`${r.id}|${pr.id}`) || netByPad.get(`${r.id}|${vb.elemId || ''}`) || '';
          rawFpVias.push({
            ref,
            elemId: pr.id,
            net: vnetDirect,
            x: vp.x,
            y: vp.y,
            width: Number(vb.viaDiameter !== undefined ? vb.viaDiameter : (vb.width || 24)),
            hole: Number(vb.holeDiameter !== undefined ? vb.holeDiameter : (vb.hole || 12)),
            fromFootprint: true
          });
        }
      } else if ((pr.type === 'FILL' || pr.type === 'REGION' || pr.type === 'POLY') && pr.body) {
        const plid = Number(pr.body.layerId || 0);
        const ptype = String(pr.body.polyType || '').toUpperCase();
        const rtype = String(pr.body.regionType || '').toUpperCase();
        const isHoleRec = (pr.type === 'FILL' && (plid === 12 || plid === 47))
          || (pr.type === 'REGION' && (plid === 12 || plid === 47 || ['SLOT', 'SLOTREGION', 'SLOT_REGION', 'BOARD_CUTOUT', 'CUTOUT'].includes(rtype)))
          || (pr.type === 'POLY' && (plid === 12 || plid === 47 || ['BOARD_CUTOUT', 'SLOT', 'SLOTREGION', 'SLOT_REGION'].includes(ptype)));
        if (isHoleRec) {
          for (const sub of extractSubpaths(pr.body.path)) {
            pushSlotHole(sub.map((pt) => xformPt(pt.x, pt.y)), 'footprint_hole', ref, `slot(${ref})`);
          }
        } else if (plid === 48 || plid === 50 || plid === 3 || plid === 4) {
          const subs = extractSubpaths(pr.body.path);
          if (!subs.length) {
            const rawP = Array.isArray(pr.body.path) && Array.isArray(pr.body.path[0]) ? pr.body.path[0] : pr.body.path;
            const ptsFlat = P.pathToPoints(rawP);
            if (ptsFlat.length >= 2) subs.push(ptsFlat);
          }
          for (const sub of subs) {
            if (!sub.length) continue;
            const wpts = sub.map((pt) => xformPt(pt.x, pt.y));
            const bb = G.bboxOfPoints(wpts);
            if (!bb) continue;
            if (plid === 48) {
              bodyL48Rects.push(bb);
              if (wpts.length >= 3) bodyL48Polys.push(wpts);
            } else if (plid === 50) bodyL50Rects.push(bb);
            else silkL34Rects.push(bb);
          }
        }
      }
    }
    // Bind built-in footprint vias (e.g. QFN EPAD 3x3 thermal vias) to the containing pad net when PAD_NET lacks an explicit via entry
    for (const fv of rawFpVias) {
      if (!fv.net) {
        const hitPad = compPadsLocal.find((p) => G.rectContains(padRect(p), fv));
        if (hitPad && hitPad.net) fv.net = hitPad.net;
      }
      fpVias.push(fv);
    }
    const unionRects = (arr) => (arr.length
      ? G.bboxOfPoints(arr.flatMap((r2) => [
        { x: r2.x1, y: r2.y1 }, { x: r2.x2, y: r2.y1 }, { x: r2.x2, y: r2.y2 }, { x: r2.x1, y: r2.y2 }
      ]))
      : null);
    const l48Rect = unionRects(bodyL48Rects);
    const l50Rect = unionRects(bodyL50Rects);
    const silkRect = unionRects(silkL34Rects);
    const bodySource = partRec ? 'PART' : (l48Rect ? 'L48' : (l50Rect ? 'L50' : (compPadRects.length ? 'pad' : 'none')));
    if (!bodyRect) {
      bodyRect = l48Rect || l50Rect || unionRects(compPadRects);
    }
    if (bodyRect) {
      const aabbW = Math.max(0, bodyRect.x2 - bodyRect.x1);
      const aabbH = Math.max(0, bodyRect.y2 - bodyRect.y1);
      const aabbArea = aabbW * aabbH;
      const padAreaSum = compPadRects.reduce((acc, pr) => acc + Math.max(0, pr.x2 - pr.x1) * Math.max(0, pr.y2 - pr.y1), 0);
      const hasElectricalSigPad = compPadsLocal.some((p) => p.net && !MECH_SHIELD_NET_RE.test(String(p.net).trim()));
      const isOverheadMech = OVERHEAD_MECH_TITLE_RE.test(fpTitle)
        || (!hasElectricalSigPad && compPadsLocal.length <= 4 && aabbArea > 160000 && aabbArea > padAreaSum * 5);
      let solidRects;
      if (isOverheadMech && compPadRects.length > 0) {
        // Heatsinks / overhead shields / mounting brackets only occupy PCB copper/placement space at their mounting pads/lugs
        solidRects = compPadRects;
      } else if (bodyL48Rects.length > 0) {
        solidRects = bodyL48Rects;
      } else if (!partRec && compPadRects.length >= 2 && (aabbW >= 300 || aabbH >= 300) && aabbArea > padAreaSum * 4) {
        solidRects = bodyL50Rects.length ? [...bodyL50Rects, ...compPadRects] : compPadRects;
      } else {
        solidRects = [bodyRect];
      }
      const isHollowConnector = HOLLOW_CONNECTOR_FP_RE.test(fpTitle) || HOLLOW_CONNECTOR_REF_RE.test(ref);
      const rectToPoly = (rr) => [
        { x: rr.x1, y: rr.y1 }, { x: rr.x2, y: rr.y1 }, { x: rr.x2, y: rr.y2 }, { x: rr.x1, y: rr.y2 }
      ];
      const solidPolys = (!isOverheadMech && bodyL48Polys.length > 0)
        ? bodyL48Polys
        : solidRects.map(rectToPoly);
      footprints.push({
        ref, rect: bodyRect, silkRect: silkRect || bodyRect, bodySource, solidRects, solidPolys,
        padRects: compPadRects, padPolys: compPadPolys, layer: b.layerId || 1, hasTht, thtPadRects,
        fpTitle, isOverheadMech, isHollowConnector
      });
    }
  }

  const tracks = [];
  const vias = [];
  const pours = [];
  const regions = [];    // pour/fill copper regions with readable geometry
  const strings = [];
  const copperLayers = new Set();
  let outline = null;
  let outlinePts = null;
  // POUR/FILL paths are complex polygons: the outer array holds subpaths and
  // the FIRST one is the outline (the format docs decode path = path[0]).
  const regionPoly = (path) => {
    if (!Array.isArray(path) || !path.length) return null;
    const sub = Array.isArray(path[0]) ? path[0] : path;
    const pts = P.pathToPoints(sub);
    return pts.length >= 3 ? pts : null;
  };
  for (const r of recs) {
    if (r.type === 'LAYER' && r.body && r.body.use !== false) {
      const lid = Number(r.body.layerId);
      if (lid === 1 || lid === 2 || (lid >= 15 && lid <= 46)) copperLayers.add(lid);
    } else if (r.type === 'LINE' && r.body) {
      // Skip EasyEDA Pro append-only DELETE tombstones (`{"type":"LINE",...}|||`, empty body)
      // and non-copper graphic lines so ghost NaN geometry never triggers false D003 errors.
      if (!Number.isFinite(r.body.startX) || !Number.isFinite(r.body.startY)
        || !Number.isFinite(r.body.endX) || !Number.isFinite(r.body.endY)) continue;
      if (!isCopperLayerId(r.body.layerId)) continue;
      tracks.push({
        net: r.body.netName || '',
        layer: r.body.layerId,
        x1: r.body.startX, y1: r.body.startY,
        x2: r.body.endX, y2: r.body.endY,
        width: r.body.width || 10
      });
    } else if (r.type === 'VIA' && r.body) {
      // The PCB format spells vias centerX/centerY/viaDiameter/holeDiameter;
      // accept x/y/width/hole too (older/plan shapes).
      const vx = r.body.centerX !== undefined ? r.body.centerX : r.body.x;
      const vy = r.body.centerY !== undefined ? r.body.centerY : r.body.y;
      if (!Number.isFinite(vx) || !Number.isFinite(vy)) continue;
      vias.push({
        net: r.body.netName || '',
        x: vx,
        y: vy,
        width: r.body.viaDiameter !== undefined ? r.body.viaDiameter : (r.body.width || 24),
        hole: r.body.holeDiameter !== undefined ? r.body.holeDiameter : (r.body.hole || 12)
      });
    } else if (r.type === 'POUR' && r.body) {
      pours.push({ net: r.body.netName || '', layer: r.body.layerId });
      const pts = regionPoly(r.body.path);
      if ((r.body.netName || '') && pts) regions.push({ net: r.body.netName, layer: r.body.layerId || 1, pts });
    } else if (r.type === 'FILL' && r.body && r.body.netName) {
      // solid copper of a filled region: same connectivity role as a pour
      const pts = regionPoly(r.body.path);
      if (pts) regions.push({ net: r.body.netName, layer: r.body.layerId || 1, pts });
    } else if (r.type === 'FILL' && r.body && (Number(r.body.layerId) === 12 || Number(r.body.layerId) === 47)) {
      for (const sub of extractSubpaths(r.body.path)) {
        pushSlotHole(sub, 'cutout', '', r.body.name || `cutout_${r.id}`);
      }
    } else if ((r.type === 'SLOTREGION' || r.type === 'SLOT' || r.type === 'SLOT_REGION') && r.body) {
      for (const sub of extractSubpaths(r.body.path)) {
        pushSlotHole(sub, 'cutout', '', r.body.name || `slot_${r.id}`);
      }
    } else if (r.type === 'REGION' && r.body && (Number(r.body.layerId) === 12 || Number(r.body.layerId) === 47
      || ['SLOT', 'SLOTREGION', 'SLOT_REGION', 'BOARD_CUTOUT', 'CUTOUT'].includes(String(r.body.regionType || '').toUpperCase()))) {
      for (const sub of extractSubpaths(r.body.path)) {
        pushSlotHole(sub, 'cutout', '', r.body.name || `cutout_${r.id}`);
      }
    } else if (r.type === 'POLY' && r.body && (['BOARD_CUTOUT', 'SLOT', 'SLOTREGION', 'SLOT_REGION'].includes(String(r.body.polyType || '').toUpperCase())
      || Number(r.body.layerId) === 47)) {
      for (const sub of extractSubpaths(r.body.path)) {
        pushSlotHole(sub, 'cutout', '', r.body.name || `cutout_${r.id}`);
      }
    } else if (r.type === 'STRING' && r.body) {
      strings.push({
        text: String(r.body.text === undefined ? '' : r.body.text),
        x: r.body.x, y: r.body.y,
        layer: r.body.layerId,
        fontSize: r.body.fontSize || 60,
        angle: r.body.angle || 0,
        origin: r.body.origin || 'CENTER_MIDDLE'
      });
    } else if (r.type === 'POLY' && r.body && r.body.polyType === 'BOARD_OUTLINE') {
      // the outline appears both flat (builder's rectPath) and wrapped as a
      // complex polygon (client saves) — decode either
      const raw = Array.isArray(r.body.path) && Array.isArray(r.body.path[0]) ? r.body.path[0] : r.body.path;
      const pts = P.pathToPoints(raw);
      const bb = G.bboxOfPoints(pts);
      if (bb) outline = bb;
      if (pts.length >= 3) outlinePts = pts;
    }
  }
  return { pads, footprints, tracks, vias, fpVias, pours, regions, strings, slotHoles, outline, outlinePts, is4Layer: copperLayers.size >= 4, is6PlusLayer: copperLayers.size >= 6 };
}

function segRect(t) {
  const half = (t.width || 10) / 2;
  return G.rect(
    Math.min(t.x1, t.x2) - half, Math.min(t.y1, t.y2) - half,
    Math.max(t.x1, t.x2) + half, Math.max(t.y1, t.y2) + half
  );
}

function padRect(p) {
  return G.rect(p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2);
}

function rectGap(a, b) {
  const dx = Math.max(0, Math.max(a.x1 - b.x2, b.x1 - a.x2));
  const dy = Math.max(0, Math.max(a.y1 - b.y2, b.y1 - a.y2));
  return Math.hypot(dx, dy);
}

function rectEdgeGap(r, board) {
  const gaps = [r.x1 - board.x1, board.x2 - r.x2, r.y1 - board.y1, board.y2 - r.y2];
  return Math.min(...gaps);
}

function rectCorners(r) {
  return [
    { x: r.x1, y: r.y1 }, { x: r.x2, y: r.y1 },
    { x: r.x2, y: r.y2 }, { x: r.x1, y: r.y2 }
  ];
}

/** Even-odd ray casting; a point on the boundary counts as inside. */
function pointInPoly(pt, pts) {
  let inside = false;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    const a = pts[i]; const b = pts[j];
    const onSegment = Math.min(a.x, b.x) - 1e-9 <= pt.x && pt.x <= Math.max(a.x, b.x) + 1e-9
      && Math.min(a.y, b.y) - 1e-9 <= pt.y && pt.y <= Math.max(a.y, b.y) + 1e-9
      && Math.abs((b.x - a.x) * (pt.y - a.y) - (pt.x - a.x) * (b.y - a.y)) < 1e-6;
    if (onSegment) return true;
    if ((a.y > pt.y) !== (b.y > pt.y)
      && pt.x < (b.x - a.x) * (pt.y - a.y) / (b.y - a.y) + a.x) inside = !inside;
  }
  return inside;
}

/** Distance from a segment to a rect: 0 when they touch, else the closest
 *  rect-corner to the segment. */
function segRectDist(seg, rect) {
  const ends = [{ x: seg.x1, y: seg.y1 }, { x: seg.x2, y: seg.y2 }];
  if (ends.some((p) => G.rectContains(rect, p))) return 0;
  if (G.segIntersectsRect(seg, rect)) return 0;
  return Math.min(...rectCorners(rect).map((c) => G.pointSegDist(c, seg)));
}

// Silk text has no stored bbox: the client renders it from the anchor, so the
// checker estimates one. A glyph cell of 0.6×0.7 em is roughly where Helvetica
// lands; the estimate only feeds a warning, so it errs slightly generous.
const GLYPH_W = 0.6;
const GLYPH_H = 0.7;

function stringRect(s) {
  if (typeof s.x !== 'number' || typeof s.y !== 'number' || !s.text) return null;
  const rows = s.text.split(/\r?\n/);
  const w = rows.reduce((n, r) => Math.max(n, r.length), 0) * s.fontSize * GLYPH_W;
  const h = rows.length * s.fontSize * GLYPH_H;
  const o = String(s.origin || 'CENTER_MIDDLE');
  const x0 = o.indexOf('LEFT') === 0 ? 0 : o.indexOf('RIGHT') === 0 ? -w : -w / 2;
  const y0 = o.indexOf('TOP') >= 0 ? -h : o.indexOf('MIDDLE') >= 0 ? -h / 2 : 0;
  const corners = [[x0, y0], [x0 + w, y0], [x0 + w, y0 + h], [x0, y0 + h]]
    .map(([dx, dy]) => G.rotate(dx, dy, s.angle || 0));
  return G.bboxOfPoints(corners.map((c) => ({ x: c.x + s.x, y: c.y + s.y })));
}

/** Interior angle (deg) between two segments' far vectors at a shared vertex. */
function jointAngle(a, b) {
  const l1 = Math.hypot(a.vx, a.vy);
  const l2 = Math.hypot(b.vx, b.vy);
  if (l1 < 1e-9 || l2 < 1e-9) return null;
  const cos = Math.max(-1, Math.min(1, (a.vx * b.vx + a.vy * b.vy) / (l1 * l2)));
  return Math.acos(cos) * 180 / Math.PI;
}

/**
 * @param file  pcb document path
 * @param opts  {rules, pourNet, netWidths:{net:mil}, placedOnly}
 *
 * placedOnly — the board ships as a placement deliverable: D004 (net fully
 * routed) and D006 (ground pour exists) judge copper that was never promised,
 * so they are skipped. Pass false for a routed board; leave undefined and the
 * mode is read off the file itself (no tracks → nothing was routed).
 */
function runDrc(file, opts) {
  const given = (opts && opts.rules) || {};
  // Undefined overrides must not clobber the defaults.
  for (const k of Object.keys(given)) if (given[k] === undefined) delete given[k];
  const geo = pcbGeometry(file);
  const baseDefaults = geo.is6PlusLayer
    ? Object.assign({}, DEFAULTS, { clearance: 4, minTrack: 4, viaMin: 13.5, minDrill: 7.8, minRing: 3 })
    : (geo.is4Layer
      ? Object.assign({}, DEFAULTS, { clearance: 5, minTrack: 6 })
      : DEFAULTS);
  const rules = Object.assign({}, baseDefaults, given);
  const netWidths = (opts && opts.netWidths) || {};
  const pourNet = (opts && opts.pourNet) || 'GND';
  const findings = [];
  const add = (code, msg, extra) => findings.push(Object.assign({
    code, level: RULES[code].level, msg
  }, extra || {}));

  const placedOnly = opts && opts.placedOnly !== undefined
    ? !!opts.placedOnly
    : geo.tracks.length === 0;

  // D005 — outline
  if (!geo.outline) {
    add('D005', 'no BOARD_OUTLINE poly in the PCB document');
  } else if ((geo.outline.x2 - geo.outline.x1) < 100 || (geo.outline.y2 - geo.outline.y1) < 100) {
    add('D005', `board outline is degenerate (${geo.outline.x2 - geo.outline.x1}×${geo.outline.y2 - geo.outline.y1} mil)`);
  }
  const board = geo.outline || G.rect(0, 0, 4000, 3000);

  // D002 — honor both the fabrication floor and the net-specific floor.
  for (const t of geo.tracks) {
    const floor = Math.max(rules.minTrack, netWidths[t.net] || 0);
    if ((t.width || 10) < floor) {
      add('D002', `track on net "${t.net}" is ${t.width} mil wide (min ${floor === rules.minTrack ? rules.minTrack : netWidths[t.net]})`, {
        net: t.net,
        fix: `increase the explicit width in pcb.tracks and re-run the build`
      });
    }
  }

  // D001 — copper spacing. Copper on DIFFERENT layers never conflicts, except
  // through-hole pads (MULTI, layer 12) which exist on every layer.
  const copper = [];
  for (const t of geo.tracks) copper.push({ net: t.net, rect: segRect(t), kind: 'track', layer: t.layer, track: t });
  for (const p of geo.pads) {
    copper.push({ net: p.net, rect: padRect(p), kind: 'pad', ref: p.ref, num: p.num, layer: p.layer, hole: p.hole, pad: p });
  }
  for (const v of geo.vias) copper.push({ net: v.net, kind: 'via', layer: 12, via: v,
    rect: G.rect(v.x - v.width / 2, v.y - v.width / 2, v.x + v.width / 2, v.y + v.width / 2) });
  const isRoundPad = (item) => Boolean(
    item && item.pad && (item.pad.shape === 'ELLIPSE' || item.pad.shape === 'CIRCLE') && Math.abs(item.pad.w - item.pad.h) <= 0.1
  );
  const pointToBox = (p, box) => rectGap(G.rect(p.x, p.y, p.x, p.y), box);
  const lineGap = (a, b) => G.segsIntersect(a, b, true) ? 0 : Math.min(
    G.pointSegDist({ x: a.x1, y: a.y1 }, b), G.pointSegDist({ x: a.x2, y: a.y2 }, b),
    G.pointSegDist({ x: b.x1, y: b.y1 }, a), G.pointSegDist({ x: b.x2, y: b.y2 }, a));
  const trackGap = (track, other) => {
    if (other.track) return lineGap(track, other.track) - (track.width + other.track.width) / 2;
    if (other.via) return G.pointSegDist(other.via, track) - (track.width + other.via.width) / 2;
    if (isRoundPad(other)) return G.pointSegDist({ x: other.pad.x, y: other.pad.y }, track) - (track.width + other.pad.w) / 2;
    const { x1, y1, x2, y2 } = other.rect;
    if (G.segIntersectsRect(track, other.rect)) return -track.width / 2;
    const corners = [{ x: x1, y: y1 }, { x: x1, y: y2 }, { x: x2, y: y1 }, { x: x2, y: y2 }];
    return Math.min(pointToBox({ x: track.x1, y: track.y1 }, other.rect),
      pointToBox({ x: track.x2, y: track.y2 }, other.rect), ...corners.map((p) => G.pointSegDist(p, track))) - track.width / 2;
  };
  const viaToPadGap = (via, padItem) => (isRoundPad(padItem)
    ? Math.hypot(via.x - padItem.pad.x, via.y - padItem.pad.y) - (via.width + padItem.pad.w) / 2
    : pointToBox(via, padItem.rect) - via.width / 2);
  const onSameLayer = (a, b) => a.layer === b.layer || a.layer === 12 || b.layer === 12;
  for (let i = 0; i < copper.length; i += 1) {
    for (let j = i + 1; j < copper.length; j += 1) {
      const a = copper[i]; const b = copper[j];
      const aNetK = netKey(a.net); const bNetK = netKey(b.net);
      if ((!aNetK && !bNetK) || (aNetK && aNetK === bNetK)) continue;
      if (!onSameLayer(a, b)) continue;
      if (a.kind === 'pad' && b.kind === 'pad' && a.ref && a.ref === b.ref) {
        // The land pattern's INTERNAL spacing is the footprint's business, but
        // two pads of one footprint OVERLAPPING on different nets is a short —
        // inline `{auto:...}` / hand-written footprints made that reachable.
        if (aNetK && bNetK && aNetK !== bNetK && G.rectsOverlap(a.rect, b.rect)) {
          add('D001', `pads ${a.ref}.${a.num} (${a.net}) and ${a.ref}.${b.num} (${b.net}) overlap — the land pattern shorts the two nets`, {
            a: a.net, b: b.net, gapMil: 0, at: [Math.round((a.rect.x1 + a.rect.x2) / 2), Math.round((a.rect.y1 + a.rect.y2) / 2)],
            fix: `fix the land pattern of ${a.ref} in parts[].footprint — its own pads must not touch across nets`
          });
        }
        continue;
      }
      if (rectGap(a.rect, b.rect) >= rules.clearance - 0.001) continue;
      const gap = Math.max(0, a.track ? trackGap(a.track, b) : b.track ? trackGap(b.track, a)
        : a.via && b.via ? Math.hypot(a.via.x - b.via.x, a.via.y - b.via.y) - (a.via.width + b.via.width) / 2
        : a.via ? viaToPadGap(a.via, b)
        : b.via ? viaToPadGap(b.via, a)
        : (isRoundPad(a) && isRoundPad(b)
          ? Math.hypot(a.pad.x - b.pad.x, a.pad.y - b.pad.y) - (a.pad.w + b.pad.w) / 2
          : rectGap(a.rect, b.rect)));
      if (gap < rules.clearance - 0.001) {
        const la = a.kind === 'pad' ? `pad ${a.ref}.${a.num}` : a.kind;
        const lb = b.kind === 'pad' ? `pad ${b.ref}.${b.num}` : b.kind;
        const mid = { x: (a.rect.x1 + a.rect.x2) / 2, y: (a.rect.y1 + a.rect.y2) / 2 };
        add('D001', `${la} (${a.net}) is ${gap.toFixed(1)} mil from ${lb} (${b.net}) at [${mid.x.toFixed(0)},${mid.y.toFixed(0)}] — min ${rules.clearance}`, {
          a: a.net, b: b.net, gapMil: gap, at: [Math.round(mid.x), Math.round(mid.y)],
          fix: `space is tight: move the parts with pcb.place, reroute the segment in pcb.tracks, enlarge board.width/height in design.json, or lower pcb.rules.clearance for fine-pitch parts`
        });
      }
    }
  }

  // D003 — board edge clearance, measured against the real OUTLINE POLYGON
  // when the path is a readable polygon (L-shaped boards and cutouts made the
  // bbox judgement wrong near the notch). Copper crossing the outline is
  // reported as outside, copper inside is measured to the nearest edge.
  const outlineEdges = [];
  if (geo.outlinePts && geo.outlinePts.length >= 3) {
    for (let i = 0; i < geo.outlinePts.length; i += 1) {
      const a = geo.outlinePts[i]; const b = geo.outlinePts[(i + 1) % geo.outlinePts.length];
      outlineEdges.push({ x1: a.x, y1: a.y, x2: b.x, y2: b.y });
    }
  }
  const edgeOverhangMode = resolveEdgeOverhangMode(file, opts);
  const ptInBoard = (pt) => (outlineEdges.length
    ? pointInPoly(pt, geo.outlinePts)
    : (pt.x >= board.x1 - 1e-6 && pt.x <= board.x2 + 1e-6 && pt.y >= board.y1 - 1e-6 && pt.y <= board.y2 + 1e-6));
  const ptDistToOutline = (pt) => {
    if (outlineEdges.length) return Math.min(...outlineEdges.map((e) => G.pointSegDist(pt, e)));
    return Math.min(Math.abs(pt.x - board.x1), Math.abs(board.x2 - pt.x), Math.abs(pt.y - board.y1), Math.abs(board.y2 - pt.y));
  };
  // Identify commercial flush / edge-straddling connectors (J*/CN*/SW*/CON*/P*) whose
  // mechanical mounting / shield / GND shell lugs are legally permitted near/on the edge.
  const edgeConnectorDecls = readEdgeConnectorDecls(file, opts);
  const edgeConnectorInfo = new Map();
  if (edgeOverhangMode !== 'disabled') {
    const padsByRef = new Map();
    for (const p of geo.pads) {
      if (!padsByRef.has(p.ref)) padsByRef.set(p.ref, []);
      padsByRef.get(p.ref).push(p);
    }
    for (const fp of geo.footprints) {
      const decl = edgeConnectorDecls[fp.ref];
      if (!fp.ref || (!decl && !fp.isHollowConnector && (NON_OVERHANG_REF_RE.test(fp.ref) || !EDGE_CONN_REF_RE.test(fp.ref)))) continue;
      const corners = rectCorners(fp.rect);
      const center = { x: (fp.rect.x1 + fp.rect.x2) / 2, y: (fp.rect.y1 + fp.rect.y2) / 2 };
      const insideCount = corners.filter(ptInBoard).length;
      const outsideCorners = corners.filter((pt) => !ptInBoard(pt));
      const maxOverhang = outsideCorners.length ? Math.max(...outsideCorners.map(ptDistToOutline)) : 0;
      const straddles = outsideCorners.length > 0 && (insideCount > 0 || ptInBoard(center));
      const bodyGap = outsideCorners.length
        ? 0
        : (outlineEdges.length ? Math.min(...outlineEdges.map((e) => segRectDist(e, fp.rect))) : rectEdgeGap(fp.rect, board));
      const isFlush = !outsideCorners.length && bodyGap < rules.edge - 0.001;
      const refPads = padsByRef.get(fp.ref) || [];
      const padsInside = refPads.filter((p) => ptInBoard({ x: p.x, y: p.y })).length;
      const anchored = (insideCount >= 1 || ptInBoard(center) || (refPads.length > 0 && padsInside * 2 >= refPads.length))
        && maxOverhang <= MAX_EDGE_OVERHANG_MIL + 0.5;
      if (!anchored || (!straddles && !isFlush)) continue;
      const electricalPads = refPads.filter((p) => p.net && !MECH_SHIELD_NET_RE.test(String(p.net).trim()));
      const hasInnerSignalPad = electricalPads.length > 0;
      const electricalPadsOnBoard = electricalPads.length > 0
        ? electricalPads.every((p) => ptInBoard({ x: p.x, y: p.y }))
        : (refPads.length === 0 || padsInside * 2 >= refPads.length);
      const centerOrAnchoredOnBoard = ptInBoard(center)
        || (insideCount >= 2 && refPads.length > 0 && padsInside * 2 >= refPads.length);
      const overhangEval = (straddles && outlineEdges.length)
        ? evaluateEdgeConnectorOverhang(fp.rect, geo.outlinePts, decl)
        : { allowed: false, reason: 'not_straddling', sides: [], maxOverhang, ratio: 0 };
      const d014ExemptEligible = straddles
        && centerOrAnchoredOnBoard
        && electricalPadsOnBoard
        && overhangEval.allowed;
      edgeConnectorInfo.set(fp.ref, {
        straddles,
        isFlush,
        hasInnerSignalPad,
        maxOverhang: overhangEval.maxOverhang || maxOverhang,
        overhangReason: overhangEval.reason,
        overhangSides: overhangEval.sides,
        overhangRatio: overhangEval.ratio,
        d014ExemptEligible
      });
    }
  }
  const isExemptEdgeConnectorMechPad = (c) => {
    if (edgeOverhangMode === 'disabled' || c.kind !== 'pad' || !c.ref) return false;
    const info = edgeConnectorInfo.get(c.ref);
    if (!info) return false;
    const netStr = String(c.net || '').trim();
    // Strictly never exempt signal or power-rail pads — only mechanical / shield / GND / NC / unnamed pads!
    if (!MECH_SHIELD_NET_RE.test(netStr)) return false;
    const isNamedMechLug = MECH_PAD_NUM_RE.test(String(c.num || '').trim());
    const isThtLug = !!(c.hole && c.hole > 0.1) || c.layer === 12;
    if (edgeOverhangMode === 'enabled' || info.straddles) {
      return true;
    }
    // Auto mode on a flush-to-edge (non-straddling) connector: exempt clear mechanical/shell/mounting pads.
    return isNamedMechLug || isThtLug || info.hasInnerSignalPad || !netStr;
  };
  for (const c of copper) {
    let gap;
    let outside = false;
    if (outlineEdges.length) {
      outside = rectCorners(c.rect).some((p) => !pointInPoly(p, geo.outlinePts));
      gap = outside ? 0 : Math.min(...outlineEdges.map((e) => segRectDist(e, c.rect)));
    } else {
      gap = rectEdgeGap(c.rect, board);
    }
    if (outside || gap < rules.edge - 0.001) {
      const atPt = [Math.round((c.rect.x1 + c.rect.x2) / 2), Math.round((c.rect.y1 + c.rect.y2) / 2)];
      if (isExemptEdgeConnectorMechPad(c)) {
        findings.push({
          code: 'D003',
          level: 'info',
          exempt: true,
          reason: 'edge_connector_mechanical_pad',
          ref: c.ref,
          num: c.num,
          net: c.net,
          at: atPt,
          msg: outside
            ? `pad ${c.ref}.${c.num} (${c.net || 'NC'}) mechanical/shield lug on flush edge connector (exempt)`
            : `pad ${c.ref}.${c.num} (${c.net || 'NC'}) is ${gap.toFixed(1)} mil from board edge (mechanical/shield lug on flush edge connector — exempt)`
        });
        continue;
      }
      add('D003', outside
        ? `${c.kind}${c.ref ? ` ${c.ref}.${c.num}` : ''} crosses the board outline`
        : `${c.kind}${c.ref ? ` ${c.ref}.${c.num}` : ''} is ${gap.toFixed(1)} mil from the board edge — min ${rules.edge}`, {
        net: c.net, at: atPt,
        fix: `move that copper in pcb.tracks / pcb.place, or enlarge board.width/height in design.json, then rebuild`
      });
    }
  }

  // D013 — footprint body extents overlapping. Copper spacing cannot catch
  // two bodies stacked on each other (pads far apart, bodies colliding) —
  // the first thing a layout review checks. Uses per-footprint `solidRects`
  // so irregular heatsinks / hollow mounting frames are judged by their real
  // mounting pads/bodies rather than an inflated diagonal AABB.
  const fps = geo.footprints.slice().sort((a, b) => a.ref.localeCompare(b.ref));
  for (let i = 0; i < fps.length; i += 1) {
    for (let j = i + 1; j < fps.length; j += 1) {
      if (fps[i].ref === fps[j].ref) continue;
      const rectsI = fps[i].solidRects || [fps[i].rect];
      const rectsJ = fps[j].solidRects || [fps[j].rect];
      let hitPair = null;
      // Dual-side opposite-layer check: SMD-vs-SMD never collides; SMD-vs-THT collides ONLY where the
      // opposite-side footprint intersects an actual THT pad/drill fillet (freeing pin-free underside zones!).
      if (fps[i].layer !== fps[j].layer) {
        if (!fps[i].hasTht && !fps[j].hasTht) continue;
        const hitI = fps[i].thtPadRects && fps[i].thtPadRects.find((tr) => rectsJ.some((rj) => G.rectsOverlap(tr, rj)));
        const hitJ = fps[j].thtPadRects && fps[j].thtPadRects.find((tr) => rectsI.some((ri) => G.rectsOverlap(tr, ri)));
        if (!hitI && !hitJ) continue;
        hitPair = hitI ? [hitI, fps[j].rect] : [fps[i].rect, hitJ];
      } else {
        if (fps[i].isHollowConnector || fps[j].isHollowConnector) continue;
        const polysI = fps[i].solidPolys || [];
        const polysJ = fps[j].solidPolys || [];
        if (G.rectsOverlap(fps[i].rect, fps[j].rect)) {
          for (let riIdx = 0; riIdx < rectsI.length; riIdx += 1) {
            for (let rjIdx = 0; rjIdx < rectsJ.length; rjIdx += 1) {
              if (!G.rectsOverlap(rectsI[riIdx], rectsJ[rjIdx])) continue;
              const pI = polysI[riIdx];
              const pJ = polysJ[rjIdx];
              if (pI && pJ && !satPolysOverlap(pI, pJ)) continue;
              hitPair = [rectsI[riIdx], rectsJ[rjIdx]];
              break;
            }
            if (hitPair) break;
          }
        }
        if (!hitPair && !fps[i].isOverheadMech && !fps[j].isOverheadMech) {
          const padsI = fps[i].bodySource === 'L48' ? (fps[j].padRects || []) : [];
          const padPolysI = fps[i].bodySource === 'L48' ? (fps[j].padPolys || []) : [];
          const padsJ = fps[j].bodySource === 'L48' ? (fps[i].padRects || []) : [];
          const padPolysJ = fps[j].bodySource === 'L48' ? (fps[i].padPolys || []) : [];
          let bodyPadMsg = null;
          if (padsI.length) {
            for (let riIdx = 0; riIdx < rectsI.length; riIdx += 1) {
              for (let pjIdx = 0; pjIdx < padsI.length; pjIdx += 1) {
                if (!G.rectsOverlap(rectsI[riIdx], padsI[pjIdx])) continue;
                const pI = polysI[riIdx];
                const ppJ = padPolysI[pjIdx];
                if (pI && ppJ && !satPolysOverlap(pI, ppJ)) continue;
                hitPair = [rectsI[riIdx], padsI[pjIdx]];
                bodyPadMsg = `${fps[i].ref} body covers ${fps[j].ref} pad`;
                break;
              }
              if (hitPair) break;
            }
          }
          if (!hitPair && padsJ.length) {
            for (let rjIdx = 0; rjIdx < rectsJ.length; rjIdx += 1) {
              for (let piIdx = 0; piIdx < padsJ.length; piIdx += 1) {
                if (!G.rectsOverlap(rectsJ[rjIdx], padsJ[piIdx])) continue;
                const pJ = polysJ[rjIdx];
                const ppI = padPolysJ[piIdx];
                if (pJ && ppI && !satPolysOverlap(pJ, ppI)) continue;
                hitPair = [rectsJ[rjIdx], padsJ[piIdx]];
                bodyPadMsg = `${fps[j].ref} body covers ${fps[i].ref} pad`;
                break;
              }
              if (hitPair) break;
            }
          }
          if (hitPair && bodyPadMsg) {
            add('D013', `footprints ${fps[i].ref} and ${fps[j].ref} overlap (${bodyPadMsg})`, {
              refs: [fps[i].ref, fps[j].ref],
              at: [Math.round((Math.max(hitPair[0].x1, hitPair[1].x1) + Math.min(hitPair[0].x2, hitPair[1].x2)) / 2),
                Math.round((Math.max(hitPair[0].y1, hitPair[1].y1) + Math.min(hitPair[0].y2, hitPair[1].y2)) / 2)],
              fix: `move one of them in pcb.place — footprint body must not cover another part's pad`
            });
            continue;
          }
        }
        if (!hitPair) continue;
      }
      add('D013', `footprints ${fps[i].ref} and ${fps[j].ref} overlap`, {
        refs: [fps[i].ref, fps[j].ref],
        at: [Math.round((Math.max(hitPair[0].x1, hitPair[1].x1) + Math.min(hitPair[0].x2, hitPair[1].x2)) / 2),
          Math.round((Math.max(hitPair[0].y1, hitPair[1].y1) + Math.min(hitPair[0].y2, hitPair[1].y2)) / 2)],
        fix: `move one of them in pcb.place — parts[].footprint outlines must not intersect`
      });
    }
  }

  // D014 — footprint body outside the rounded board outline polygon.
  // No blind 180 mil auto-exemption: ordinary parts must stay 100% inside the
  // rounded polygon; edge connectors may only overhang a single flat straight edge
  // (never rounded corner arcs, never non-socket edges, never >= 50% suspended).
  if (geo.outlinePts && geo.outlinePts.length >= 3) {
    for (const fp of fps) {
      if (rectCorners(fp.rect).every((p) => pointInPoly(p, geo.outlinePts))) continue;
      const atPt = [Math.round((fp.rect.x1 + fp.rect.x2) / 2), Math.round((fp.rect.y1 + fp.rect.y2) / 2)];
      const connInfo = edgeConnectorInfo.get(fp.ref);
      if (edgeOverhangMode !== 'disabled' && connInfo && connInfo.d014ExemptEligible) {
        findings.push({
          code: 'D014',
          level: 'info',
          exempt: true,
          reason: connInfo.overhangReason || 'edge_connector_overhang',
          ref: fp.ref,
          side: connInfo.overhangSides[0] || null,
          overhangMil: G.round(connInfo.maxOverhang),
          overhangRatio: G.round(connInfo.overhangRatio),
          at: atPt,
          msg: `footprint ${fp.ref} overhangs straight ${connInfo.overhangSides[0] || 'edge'} by ${connInfo.maxOverhang.toFixed(1)} mil (${(connInfo.overhangRatio * 100).toFixed(0)}% of body — exempt)`
        });
        continue;
      }
      const why = connInfo && connInfo.overhangReason ? ` (${connInfo.overhangReason})` : '';
      add('D014', `footprint ${fp.ref} extends past the board outline${why}`, {
        ref: fp.ref, at: atPt, reason: (connInfo && connInfo.overhangReason) || 'off_board',
        fix: `move ${fp.ref} inside the rounded board outline (or align only its declared flat socket side clear of corner arcs)`
      });
    }
  }

  // D004 — net connectivity through copper (includes built-in footprint vias such as QFN EPAD 3x3 thermal arrays!).
  const allD004Vias = [...geo.vias, ...(geo.fpVias || [])];
  const NC_RE = /^(NC|DNC\d*|N\/C)$/i;
  const pourCovered = new Map();       // netKey -> Set("ref|num") pads inside a pour
  const pourCoveredVias = new Map();   // netKey -> Set(viaIndex) through-vias inside a pour
  for (const rg of geo.regions) {
    const rgKey = netKey(rg.net);
    if (!rgKey) continue;
    for (const p of geo.pads) {
      const pKey = netKey(p.net);
      if (!pKey || pKey !== rgKey) continue;
      if (!(p.layer === rg.layer || p.layer === 12 || rg.layer === 12)) continue;
      if (!pointInPoly({ x: p.x, y: p.y }, rg.pts)) continue;
      if (!pourCovered.has(pKey)) pourCovered.set(pKey, new Set());
      pourCovered.get(pKey).add(`${p.ref}|${p.num}`);
    }
    for (let vi = 0; vi < allD004Vias.length; vi += 1) {
      const v = allD004Vias[vi];
      const vKey = netKey(v.net);
      if (!vKey || vKey !== rgKey) continue;
      if (!pointInPoly({ x: v.x, y: v.y }, rg.pts)) continue;
      if (!pourCoveredVias.has(vKey)) pourCoveredVias.set(vKey, new Set());
      pourCoveredVias.get(vKey).add(vi);
    }
  }
  if (!placedOnly) {
    const byNet = new Map(); // netKey -> { display, pads, tracks, vias }
    const group = (net) => {
      const k = netKey(net);
      if (!byNet.has(k)) byNet.set(k, { display: net, pads: [], tracks: [], vias: [] });
      return byNet.get(k);
    };
    const coveredViaIndicesByNet = new Map();
    for (const p of geo.pads) if (p.net && !NC_RE.test(p.net)) group(p.net).pads.push(p);
    for (const t of geo.tracks) if (t.net && !NC_RE.test(t.net)) group(t.net).tracks.push(t);
    for (let vi = 0; vi < allD004Vias.length; vi += 1) {
      const v = allD004Vias[vi];
      if (!v.net || NC_RE.test(v.net)) continue;
      const g = group(v.net);
      const localIdx = g.vias.length;
      g.vias.push(v);
      const vk = netKey(v.net);
      const cSet = pourCoveredVias.get(vk);
      if (cSet && cSet.has(vi)) {
        if (!coveredViaIndicesByNet.has(vk)) coveredViaIndicesByNet.set(vk, []);
        coveredViaIndicesByNet.get(vk).push(localIdx);
      }
    }
    for (const [nKey, { display: net, pads, tracks, vias }] of byNet) {
      if (pads.length < 2) continue;
      const items = [...pads, ...tracks, ...vias];
      const parent = items.map((_, i) => i);
      const find = (i) => {
        while (parent[i] !== i) { parent[i] = parent[parent[i]]; i = parent[i]; }
        return i;
      };
      // covered pads and fanned-out through-vias inside same-net pours pre-union onto that plane
      const covered = pourCovered.get(nKey);
      const coveredVias = coveredViaIndicesByNet.get(nKey) || [];
      let planeRoot = -1;
      if (covered) {
        for (let i = 0; i < pads.length; i += 1) {
          if (!covered.has(`${pads[i].ref}|${pads[i].num}`)) continue;
          if (planeRoot < 0) planeRoot = i;
          else parent[find(i)] = find(planeRoot);
        }
      }
      for (const lv of coveredVias) {
        const idx = pads.length + tracks.length + lv;
        if (planeRoot < 0) planeRoot = idx;
        else parent[find(idx)] = find(planeRoot);
      }
      const layerOk = (a, b) => a === b || a === 12 || b === 12;
      const ends = (t) => [{ x: t.x1, y: t.y1 }, { x: t.x2, y: t.y2 }];
      const isTrack = (item) => item.x1 !== undefined;
      const isPad = (item) => item.ref !== undefined && !item.fromFootprint;
      function connected(a, b) {
        if (!layerOk(a.layer || 12, b.layer || 12)) return false;
        if (isTrack(a) && isTrack(b)) return G.segsIntersect(a, b, true);
        if (isTrack(a) || isTrack(b)) {
          const t = isTrack(a) ? a : b;
          const p = t === a ? b : a;
          if (isPad(p)) return ends(t).some((pt) => G.rectContains(padRect(p), pt));
          return G.pointSegDist(p, t) <= Math.max(0.05, (p.width || 0) / 2);
        }
        if (isPad(a) && isPad(b)) return false;
        if (isPad(a) || isPad(b)) return isPad(a) ? G.rectContains(padRect(a), b) : G.rectContains(padRect(b), a);
        return Math.hypot(a.x - b.x, a.y - b.y) <= Math.max(0.05, ((a.width || 0) + (b.width || 0)) / 2);
      }
      for (let i = 0; i < items.length; i += 1) {
        for (let j = i + 1; j < items.length; j += 1) if (connected(items[i], items[j])) parent[find(i)] = find(j);
      }
      const padGroups = new Set(pads.map((_, i) => find(i)));
      if (padGroups.size > 1) add('D004', `net "${net}" is not fully routed (${pads.length} pads in ${padGroups.size} disconnected groups)`, {
        net, pads: pads.length,
        fix: 'connect the isolated pad groups with explicit pcb.tracks and use pcb.vias where the layer changes'
      });
    }
  }

  // D006 — ground pour. Only judged on boards that HAVE copper (imported or
  // client-saved); a placed-only board from this skill never promises a plane.
  // A board without the plane net at all (no GND pads) is not asked for one.
  const pourNetKey = netKey(pourNet);
  const hasPlaneNet = geo.pads.some((p) => netKey(p.net) === pourNetKey);
  if (geo.pours.length && hasPlaneNet && !geo.pours.some((p) => netKey(p.net) === pourNetKey)) {
    add('D006', `a pour exists but none on net "${pourNet}"`, {
      fix: `the board has pours but none on "${pourNet}" — fix the pour's net in the client, or judge with --pour-net <net>`
    });
  } else if (!placedOnly && !geo.pours.length && hasPlaneNet) {
    add('D006', 'no copper pour on the board (expected a ground plane)', {
      fix: `add the ground pour in the EasyEDA client (this skill never pours); or record why a plane is not required`
    });
  }

  // D007 — pads without a net
  const orphan = geo.pads.filter((p) => !p.net && !(opts?.noConnect?.has(`${p.ref}.${p.num}`)));
  if (orphan.length) {
    add('D007', `${orphan.length} pad(s) have no net: ${orphan.slice(0, 6).map((p) => `${p.ref}.${p.num}`).join(' ')}`, {
      fix: `re-run build.js --force — PCB pad nets come from parts[].pins; a pad with no net means its pin mapping lost an entry`
    });
  }

  // D008 — via geometry
  for (const v of geo.vias) {
    if (v.width < rules.viaMin || v.width > rules.viaMax || v.hole >= v.width) {
      add('D008', `via at ${v.x},${v.y} has size ${v.width}/drill ${v.hole}`, {
        fix: `set pcb.vias[].diameter/drill inside ${rules.viaMin}–${rules.viaMax} with drill < diameter`
      });
    }
  }

  // D009 — minimum drill (DFM). 0.3 mm ≈ 12 mil is the basic-process floor
  // for plated holes; smaller drills need a special fab capability.
  for (const v of geo.vias) {
    if (v.hole < rules.minDrill - 0.001) {
      add('D009', `via at ${v.x},${v.y} on net "${v.net}" has a ${v.hole} mil drill (min ${rules.minDrill})`, {
        net: v.net,
        fix: `raise pcb.vias[].drill to ${rules.minDrill} mil (0.3 mm) or more and re-run build.js --force`
      });
    }
  }
  for (const p of geo.pads) {
    if (p.hole && p.hole < rules.minDrill - 0.001) {
      add('D009', `pad ${p.ref}.${p.num} is drilled ${p.hole} mil (min ${rules.minDrill})`, {
        net: p.net, ref: p.ref,
        fix: `swap in a footprint whose through-hole pads drill ${rules.minDrill} mil (0.3 mm) or more — sub-12 mil drills are a paid upgrade at most fabs`
      });
    }
  }

  // D010 — minimum annular ring (DFM). ring = (outer − drill) / 2; a ring that
  // is too thin lets the drill break out of the copper pad during plating.
  for (const v of geo.vias) {
    const ring = (v.width - v.hole) / 2;
    if (ring < rules.minRing - 0.001) {
      add('D010', `via at ${v.x},${v.y} has a ${ring.toFixed(1)} mil annular ring (outer ${v.width}, drill ${v.hole}) — min ${rules.minRing}`, {
        net: v.net,
        fix: `enlarge the via diameter (or shrink its drill) so (diameter − drill)/2 reaches ${rules.minRing} mil, then re-run build.js --force`
      });
    }
  }
  for (const p of geo.pads) {
    if (!p.hole) continue;
    let ring;
    let copperRef;
    let drillRef;
    if (p.holeType === 'SLOT' && p.holeW && p.holeH) {
      const rMinor = (Math.min(p.w, p.h) - Math.min(p.holeW, p.holeH)) / 2;
      const rMajor = (Math.max(p.w, p.h) - Math.max(p.holeW, p.holeH)) / 2;
      if (rMinor <= rMajor) {
        ring = rMinor;
        copperRef = Math.min(p.w, p.h);
        drillRef = Math.min(p.holeW, p.holeH);
      } else {
        ring = rMajor;
        copperRef = Math.max(p.w, p.h);
        drillRef = Math.max(p.holeW, p.holeH);
      }
    } else {
      ring = (Math.min(p.w, p.h) - p.hole) / 2;
      copperRef = Math.min(p.w, p.h);
      drillRef = p.hole;
    }
    if (ring < rules.minRing - 0.001) {
      add('D010', `pad ${p.ref}.${p.num} has a ${ring.toFixed(1)} mil annular ring (copper ${copperRef}, drill ${drillRef}) — min ${rules.minRing}`, {
        net: p.net, ref: p.ref,
        fix: `grow the pad in the footprint (generate-footprint.js pads num:x:y:w:h[:drill]) so the ring reaches ${rules.minRing} mil`
      });
    }
  }

  // D011 — silkscreen onto copper pads (DFM). Silk on a pad site prints over
  // solderable metal and bakes into the joint; keep text in the silk-safe gap.
  // Layer 3 (top silk) can only hit top/multi pads, layer 4 only bottom/multi.
  const silkToPad = { 3: [1, 12], 4: [2, 12] };
  for (const s of geo.strings) {
    const padLayers = silkToPad[s.layer];
    if (!padLayers) continue;
    const sr = stringRect(s);
    if (!sr) continue;
    const hit = geo.pads.find((p) => padLayers.indexOf(p.layer) >= 0 && G.rectsOverlap(sr, padRect(p)));
    if (hit) {
      const label = s.text.length > 20 ? `${s.text.slice(0, 20)}…` : s.text;
      add('D011', `silkscreen "${label}" at ${s.x},${s.y} (${s.layer === 3 ? 'top' : 'bottom'} silk) overlaps pad ${hit.ref}.${hit.num}`, {
        net: hit.net, ref: hit.ref,
        fix: `move the text (add-pcb-text.js --x/--y) into the silk-safe gap between pads — silk must not print on exposed copper`
      });
    }
  }

  // D012 — acute-angle track bends (DFM). Only same-net, same-copper-layer
  // segments that SHARE an endpoint count; a sharp bend leaves a wedge of thin
  // insulation and traps etchant. A 0° join is copper folded back on itself
  // (the router emits these next to pads) — that is an overlap, not a wedge,
  // so joins under 1° are left to the spacing rules.
  const joints = new Map();
  geo.tracks.forEach((t, ti) => {
    if (!t.net) return;
    if (t.layer !== 1 && t.layer !== 2 && !(t.layer >= 15 && t.layer <= 44)) return;
    const ends = [
      { vx: t.x2 - t.x1, vy: t.y2 - t.y1, x: t.x1, y: t.y1 },
      { vx: t.x1 - t.x2, vy: t.y1 - t.y2, x: t.x2, y: t.y2 }
    ];
    for (const e of ends) {
      const k = `${netKey(t.net)}|${t.layer}|${G.round(e.x)},${G.round(e.y)}`;
      if (!joints.has(k)) joints.set(k, []);
      joints.get(k).push(Object.assign({ ti }, e));
    }
  });
  const seenPairs = new Set();
  for (const [k, arms] of joints) {
    if (arms.length < 2) continue;
    const [net, layer] = k.split('|');
    for (let i = 0; i < arms.length; i += 1) {
      for (let j = i + 1; j < arms.length; j += 1) {
        if (arms[i].ti === arms[j].ti) continue;
        const pk = arms[i].ti < arms[j].ti ? `${arms[i].ti}:${arms[j].ti}` : `${arms[j].ti}:${arms[i].ti}`;
        if (seenPairs.has(pk)) continue;
        const ang = jointAngle(arms[i], arms[j]);
        if (ang === null || ang < 1 || ang >= rules.minAngle - 0.001) continue;
        seenPairs.add(pk);
        add('D012', `net "${net}" bends ${ang.toFixed(0)}° at ${arms[i].x},${arms[i].y} on layer ${layer} — min ${rules.minAngle}°`, {
          net,
          fix: `reroute that corner as a 45° chamfer or an arc (two segments meeting at ≥ ${rules.minAngle}°) — giving the run more room with pcb.place and re-running build.js --force usually clears it`
        });
      }
    }
  }

  // D015 — native 11.8 mil (0.30 mm) clearance from tracks, vias, and foreign component pads
  // to milled board cutouts & footprint Slot Regions / mechanical holes.
  const slotClr = Number.isFinite(rules.slotClearance) ? rules.slotClearance : 11.8;
  if (geo.slotHoles && geo.slotHoles.length && slotClr > 0) {
    const ptHoleDist = (pt, hole) => {
      if (hole.circle) return Math.max(0, Math.hypot(pt.x - hole.circle.cx, pt.y - hole.circle.cy) - hole.circle.r);
      if (pointInPoly(pt, hole.pts)) return 0;
      let best = Infinity;
      for (let i = 0; i < hole.pts.length; i += 1) {
        const a = hole.pts[i]; const b = hole.pts[(i + 1) % hole.pts.length];
        const d = G.pointSegDist(pt, { x1: a.x, y1: a.y, x2: b.x, y2: b.y });
        if (d < best) best = d;
      }
      return best;
    };
    const segHoleDist = (seg, hole) => {
      if (hole.circle) return Math.max(0, G.pointSegDist({ x: hole.circle.cx, y: hole.circle.cy }, seg) - hole.circle.r);
      if (pointInPoly({ x: seg.x1, y: seg.y1 }, hole.pts) || pointInPoly({ x: seg.x2, y: seg.y2 }, hole.pts)) return 0;
      let best = Infinity;
      for (let i = 0; i < hole.pts.length; i += 1) {
        const a = hole.pts[i]; const b = hole.pts[(i + 1) % hole.pts.length];
        const d = lineGap(seg, { x1: a.x, y1: a.y, x2: b.x, y2: b.y });
        if (d < best) best = d;
      }
      return best;
    };
    for (const t of geo.tracks) {
      const hw = (t.width || 10) / 2;
      const tr = segRect(t);
      for (const hole of geo.slotHoles) {
        if (rectGap(tr, hole.rect) >= slotClr) continue;
        const gap = segHoleDist(t, hole) - hw;
        if (gap < slotClr - 0.05) {
          add('D015', `track on net "${t.net}" (L${t.layer}) is ${gap.toFixed(1)} mil from ${hole.id} — min ${slotClr}`, {
            net: t.net, hole: hole.id, gapMil: G.round(gap),
            at: [Math.round((t.x1 + t.x2) / 2), Math.round((t.y1 + t.y2) / 2)],
            fix: `route "${t.net}" clear of ${hole.id} by >= ${slotClr} mil`
          });
        }
      }
    }
    for (const v of geo.vias) {
      const vr = (v.width || 24) / 2;
      const vrect = G.rect(v.x - vr, v.y - vr, v.x + vr, v.y + vr);
      for (const hole of geo.slotHoles) {
        if (rectGap(vrect, hole.rect) >= slotClr) continue;
        const gap = ptHoleDist(v, hole) - vr;
        if (gap < slotClr - 0.05) {
          add('D015', `via (${v.net}) at [${v.x.toFixed(0)},${v.y.toFixed(0)}] is ${gap.toFixed(1)} mil from ${hole.id} — min ${slotClr}`, {
            net: v.net, hole: hole.id, gapMil: G.round(gap),
            at: [Math.round(v.x), Math.round(v.y)],
            fix: `move via clear of ${hole.id} by >= ${slotClr} mil`
          });
        }
      }
    }
    for (const p of geo.pads) {
      const pr = padRect(p);
      const isRound = (p.shape === 'ELLIPSE' || p.shape === 'CIRCLE') && Math.abs(p.w - p.h) <= 0.1;
      for (const hole of geo.slotHoles) {
        if (hole.owner && hole.owner === p.ref) continue;
        if (rectGap(pr, hole.rect) >= slotClr) continue;
        let gap;
        if (isRound) {
          gap = ptHoleDist({ x: p.x, y: p.y }, hole) - p.w / 2;
        } else if (hole.circle) {
          gap = pointToBox({ x: hole.circle.cx, y: hole.circle.cy }, pr) - hole.circle.r;
        } else if (rectCorners(pr).some((c) => pointInPoly(c, hole.pts)) || hole.pts.some((hp) => G.rectContains(pr, hp))) {
          gap = 0;
        } else {
          const edges = [
            { x1: pr.x1, y1: pr.y1, x2: pr.x2, y2: pr.y1 },
            { x1: pr.x2, y1: pr.y1, x2: pr.x2, y2: pr.y2 },
            { x1: pr.x2, y1: pr.y2, x2: pr.x1, y2: pr.y2 },
            { x1: pr.x1, y1: pr.y2, x2: pr.x1, y2: pr.y1 }
          ];
          gap = Math.min(...edges.map((e) => segHoleDist(e, hole)));
        }
        if (gap < slotClr - 0.05) {
          add('D015', `foreign pad ${p.ref}.${p.num} (${p.net || 'NC'}) is ${gap.toFixed(1)} mil from ${hole.id} — min ${slotClr}`, {
            ref: p.ref, net: p.net, hole: hole.id, gapMil: G.round(gap),
            at: [Math.round(p.x), Math.round(p.y)],
            fix: `move ${p.ref} clear of ${hole.id} by >= ${slotClr} mil`
          });
        }
      }
    }
  }

  const score = Math.max(0, 100 - findings.reduce((n, f) => n + (f.level === 'info' ? 0 : RULES[f.code].weight), 0));
  return {
    mode: placedOnly ? 'placed-only' : 'routed',
    skipped: placedOnly ? ['D004', 'D006'] : [],
    findings,
    errors: findings.filter((f) => f.level === 'error').length,
    warnings: findings.filter((f) => f.level === 'warn').length,
    score,
    counts: {
      pads: geo.pads.length,
      tracks: geo.tracks.length,
      vias: geo.vias.length,
      pours: geo.pours.length
    }
  };
}

module.exports = { RULES, DEFAULTS, runDrc, pcbGeometry, docSplit, stringRect, resolveEdgeOverhangMode };
