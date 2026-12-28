#!/usr/bin/env node
'use strict';
/**
 * drc.js — PCB design rule check.
 *
 *   node scripts/drc.js --dir <project> [--pcb PCB1] [--json] [--strict]
 *                       [--clearance 10] [--min-track 8] [--edge 12]
 *                       [--pour-net GND] [--min-score 90]
 *
 * Judges the copper that is actually in the file: spacing between different
 * nets, track width, board-edge clearance, whether every net is fully routed,
 * and whether a ground pour exists — plus the DFM gate (D009 min drill,
 * D010 min annular ring, D011 silk-on-pad, D012 acute track angle;
 * `--rules` prints the whole table). Exit 1 on an error finding.
 */
const fs = require('fs');
const path = require('path');
const E = require('./lib/eprj3');
const { runDrc, RULES } = require('./lib/drc');
const { parseArgs, printHelp, die } = require('./lib/utils');

const SCHEMA = [
  { name: 'dir', desc: 'project directory', required: true },
  { name: 'pcb', desc: 'PCB document title (default: first in the project)' },
  { name: 'json', desc: 'machine-readable output', hasValue: false },
  { name: 'strict', desc: 'treat warnings as errors', hasValue: false },
  { name: 'placed-only', desc: 'force placement-deliverable mode (skip D004 unrouted + D006 missing pour)', hasValue: false },
  { name: 'routed', desc: 'force routed mode (judge D004/D006 even when the file has no tracks)', hasValue: false },
  { name: 'clearance', desc: 'minimum copper-to-copper spacing (mil)' },
  { name: 'min-track', desc: 'minimum track width (mil)' },
  { name: 'edge', desc: 'minimum copper-to-board-edge spacing (mil)' },
  { name: 'pour-net', desc: 'net expected to be poured (default GND)' },
  { name: 'design', desc: 'judge the copper against this design.json contract (pcb.rules/pour/net widths) — same as build.js does' },
  { name: 'min-score', desc: 'fail when the DRC score is below this (0-100)' },
  { name: 'strict-edge', desc: 'disable commercial edge-connector overhang exemptions (strict D003/D014)', hasValue: false },
  { name: 'allow-edge-overhang', desc: 'explicitly enable commercial edge-connector overhang exemptions (D003/D014)', hasValue: false },
  { name: 'rules', desc: 'print the rule table and exit', hasValue: false }
];

function main() {
  const argv = process.argv.slice(2);
  if (!argv.length || argv[0] === '-h' || argv[0] === '--help') {
    printHelp('drc.js [options]', SCHEMA);
    return;
  }
  const { opts } = parseArgs(argv, SCHEMA);
  if (opts.rules) {
    for (const [code, r] of Object.entries(RULES)) {
      console.log(`${code}  ${r.level.padEnd(5)} -${String(r.weight).padStart(2)}  ${r.text}`);
    }
    return;
  }
  const project = E.Project.load(path.resolve(opts.dir));
  const pcbs = Object.values(project.profile.pcbs);
  if (!pcbs.length) die(`no PCB in ${opts.dir}`);
  const pcb = opts.pcb ? project.requirePcb(opts.pcb) : pcbs[0];
  const file = project.pcbFile(pcb);
  if (!fs.existsSync(file)) die(`PCB document missing: ${file}`);

  const rules = {};
  if (opts.clearance !== undefined) rules.clearance = Number(opts.clearance);
  if (opts['min-track'] !== undefined) rules.minTrack = Number(opts['min-track']);
  if (opts.edge !== undefined) rules.edge = Number(opts.edge);

  // `--design <design.json>` judges the copper against the contract the board
  // was built under (pcb.rules, pour net, per-net widths) — exactly what
  // build.js does. Without it the DRC defaults apply, which misjudge boards
  // that legitimately declared fine-pitch rules.
  let pourNet = opts['pour-net'] || 'GND';
  let netWidths = {};
  let noConnect;
  if (opts.design) {
    const D = require('./lib/design');
    const design = D.readDesign(path.resolve(opts.design));
    const dr = design.pcbSpec.rules || {};
    if (dr.clearance !== undefined) rules.clearance = dr.clearance;
    if (dr.trackWidth !== undefined) rules.minTrack = dr.trackWidth;
    if (dr.edgeClearance !== undefined) rules.edge = dr.edgeClearance;
    if (dr.minDrill !== undefined) rules.minDrill = dr.minDrill;
    if (dr.minRing !== undefined) rules.minRing = dr.minRing;
    if (dr.minAngle !== undefined) rules.minAngle = dr.minAngle;
    if (!opts['pour-net'] && design.pcbSpec.pour && design.pcbSpec.pour.net) pourNet = design.pcbSpec.pour.net;
    netWidths = design.netWidths || {};
    noConnect = D.noConnectPins(design);
  }

  if (!opts.design) {
    const D = require('./lib/design');
    const bpPath = path.join(path.resolve(opts.dir), 'board-plan.json');
    if (fs.existsSync(bpPath)) {
      try {
        const bp = JSON.parse(fs.readFileSync(bpPath, 'utf8'));
        const fab = (bp && bp.fabrication) || {};
        if (rules.minTrack === undefined && typeof fab.min_track_mil === 'number') rules.minTrack = fab.min_track_mil;
        if (rules.clearance === undefined && typeof fab.copper_clearance_mil === 'number') rules.clearance = fab.copper_clearance_mil;
        if (rules.edge === undefined && typeof fab.edge_clearance_mil === 'number') rules.edge = fab.edge_clearance_mil;
        if (rules.minDrill === undefined && typeof fab.min_drill_mil === 'number') rules.minDrill = fab.min_drill_mil;
        if (rules.minRing === undefined && typeof fab.min_annular_ring_mil === 'number') rules.minRing = fab.min_annular_ring_mil;
        if (rules.viaMin === undefined && typeof fab.min_drill_mil === 'number' && typeof fab.min_annular_ring_mil === 'number') {
          rules.viaMin = Math.min(16, fab.min_drill_mil + 2 * fab.min_annular_ring_mil - 0.1);
        }
      } catch {}
    }
    // Honor native EasyEDA Pro V4 RULE records written into the .epcb2 (e.g., 6-12L fab_rules)
    // when neither --design nor board-plan.json overrides them.
    try {
      const epcbLines = E.readLines(file);
      const activeCopperLayers = new Set();
      for (const line of epcbLines) {
        const rec = E.parseRecord(line);
        if (!rec || rec.type !== 'LAYER' || !rec.body) continue;
        const lid = Number(rec.body.id ?? rec.body.layerId);
        const st = rec.body.status;
        if ((lid === 1 || lid === 2 || (lid >= 15 && lid <= 52)) && st !== 2 && st !== '2') {
          activeCopperLayers.add(lid);
        }
      }
      const is6Plus = activeCopperLayers.size >= 6;
      for (const line of epcbLines) {
        const rec = E.parseRecord(line);
        if (!rec || rec.type !== 'RULE' || !rec.body || !rec.body.ruleContext) continue;
        const rkey = rec.id || '';
        const rctx = rec.body.ruleContext;
        if (rules.minTrack === undefined && rkey.includes('"TRACK"') && rctx.track && Array.isArray(rctx.track.content)) {
          const mins = rctx.track.content
            .map((it) => (it && typeof it.stroMin === 'number' && it.stroMin > 0 ? it.stroMin : null))
            .filter((v) => v !== null);
          if (mins.length) {
            const mt = Math.min(...mins);
            if (!is6Plus || mt <= 4.5) rules.minTrack = mt;
          }
        } else if (rules.clearance === undefined && rkey.includes('"SAFE"') && Array.isArray(rctx.safeSpacing)) {
          const vals = [];
          for (const ss of rctx.safeSpacing) {
            if (!ss || !Array.isArray(ss.content)) continue;
            for (const row of ss.content) {
              if (!Array.isArray(row)) continue;
              for (const v of row) {
                if (typeof v === 'number' && v > 0 && v <= 10.5) vals.push(v);
              }
            }
          }
          if (vals.length) {
            const mc = Math.min(...vals);
            if (!is6Plus || mc <= 4.5) rules.clearance = mc;
          }
        } else if (rkey.includes('"RADIUS"')) {
          if (rules.minDrill === undefined && typeof rctx.minInner === 'number' && rctx.minInner > 0) {
            const md = Number((rctx.minInner * 2).toFixed(4));
            // Do not let an untouched 2L factory template (11.811 mil) override 6+L 7.8 mil JLCPCB defaults.
            if (!is6Plus || md < 11.5) rules.minDrill = md;
          }
          if (rules.minRing === undefined && typeof rctx.minRadius === 'number' && typeof rctx.minInner === 'number' && rctx.minRadius > rctx.minInner) {
            const mr = Number((rctx.minRadius - rctx.minInner).toFixed(4));
            if (!is6Plus || mr < 3.8) rules.minRing = mr;
          }
        }
      }
    } catch {}
    const specPath = path.join(path.resolve(opts.dir), 'agent_sch_spec.json');
    if (fs.existsSync(specPath)) {
      try {
        noConnect = D.noConnectPins(JSON.parse(fs.readFileSync(specPath, 'utf8')));
      } catch {}
    }
  }

  // The strategy ships placement-only boards; D004/D006 (routing + pour
  // promises) then do not apply. Auto-detect reads it off the copper (no
  // tracks → nothing was routed); --placed-only / --routed force the mode.
  let placedOnly;
  if (opts['placed-only']) placedOnly = true;
  else if (opts.routed) placedOnly = false;

  const drcOpts = { rules, pourNet, netWidths, placedOnly, noConnect };
  if (opts['strict-edge']) drcOpts.strictEdge = true;
  else if (opts['allow-edge-overhang']) drcOpts.edgeOverhangAllow = true;
  const r = runDrc(file, drcOpts);
  if (opts.json) {
    console.log(JSON.stringify(r, null, 2));
  } else {
    for (const f of r.findings) {
      const out = f.level === 'error' ? console.error : console.log;
      const tag = f.level === 'error' ? 'error' : (f.level === 'info' ? 'info' : 'warn');
      out(`${tag} ${f.code}: ${f.msg}${f.fix ? `\n  fix: ${f.fix}` : ''}`);
    }
    console.log(`drc ${r.counts.pads} pads, ${r.counts.tracks} tracks, ${r.counts.vias} vias, ${r.counts.pours} pours`
      + (r.mode === 'placed-only' ? ' · placed-only mode (D004/D006 skipped)' : ''));
    console.log(`drc score ${r.score}/100 (${r.errors} error(s), ${r.warnings} warning(s))`);
  }
  const min = opts['min-score'] !== undefined ? Number(opts['min-score']) : null;
  if (r.errors || (opts.strict && r.warnings) || (min !== null && r.score < min)) process.exit(1);
}

main();
