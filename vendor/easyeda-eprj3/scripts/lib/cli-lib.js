'use strict';
/**
 * cli-lib.js — system-library geometry and instance placement through the CLI.
 *
 * 2.x rule: a library part is never downloaded as source text and spliced into
 * the project. The client owns the official symbol/footprint documents:
 *   - geometry for layout comes from lib_Symbol.getGeometry /
 *     lib_Footprint.getGeometry (structured, one call per part, made for
 *     external layout tools);
 *   - the INSTANCES are placed by the client itself:
 *       schematic  -> sch_SourcePrimitiveComponent.add
 *       PCB        -> pcb_Document.importChanges(schUuid, true): the client's
 *                     own "schematic → PCB" update creates every footprint and
 *                     links every pad net; the planned positions are then
 *                     applied with pcb_PrimitiveComponent.modify.
 *
 * The import is the same operation as the client's "导入更新" command, so the
 * resulting PCB netlist is complete by construction — no netlist comparison is
 * needed afterwards.
 *
 * Placement uses two headless sessions: one places the symbols (and saves), a
 * second reopens the project for the PCB import — the client only exposes
 * freshly placed primitives to its netlist engine after a reload. The DRC check
 * runs in its own session.
 */
const CLI = require('./cli');
const fs = require('fs');
const os = require('os');
const path = require('path');

const CACHE_FILE = path.join(os.tmpdir(), 'agent-eda-syslib-geo-cache-v1.json');

function isValidBBox(b) {
  if (!b || typeof b !== 'object') return false;
  for (const k of ['minX', 'minY', 'maxX', 'maxY']) {
    if (typeof b[k] !== 'number' || !Number.isFinite(b[k])) return false;
  }
  return b.maxX >= b.minX && b.maxY >= b.minY && (b.maxX > b.minX || b.maxY > b.minY);
}

function isValidSymbolGeo(sym) {
  if (!sym || typeof sym !== 'object') return false;
  if (!isValidBBox(sym.bodyBBox) && !isValidBBox(sym.fullBBox)) return false;
  if (!Array.isArray(sym.pins)) return false;
  return sym.pins.every(
    (p) => p && typeof p === 'object'
      && typeof p.x === 'number' && Number.isFinite(p.x)
      && typeof p.y === 'number' && Number.isFinite(p.y)
  );
}

function normalizeLcscId(raw) {
  return String(raw || '').trim().toUpperCase();
}

function isValidDeviceUuid(raw) {
  return typeof raw === 'string' && /^[0-9a-f]{32}$/i.test(raw.trim());
}

/** Build one `PLACE_SYMBOLS` plan entry from a placed library part, carrying
 *  exact `deviceUuid` and `lcsc` so client placement never falls back to a
 *  colliding generic MPN name. */
function buildLibrarySchEntry(pl, pageName, schematicName) {
  const entry = (pl && pl.part && pl.part.libraryEntry) || {};
  const ref = (pl && pl.part && pl.part.libraryRef) || {};
  const deviceUuid = entry.uuid || ref.deviceUuid || null;
  const lcsc = normalizeLcscId(entry.supplierId || ref.lcsc || (pl && pl.part && pl.part.lcsc)) || null;
  return {
    schematicName,
    pageName,
    deviceName: entry.name || ref.name || null,
    deviceUuid: deviceUuid ? String(deviceUuid).trim() : null,
    lcsc,
    footprintName: entry.footprintName || null,
    model3d: entry.model3d || (entry.otherProperty && entry.otherProperty['3D Model']) || null,
    subPartName: entry.subPartName,
    libraryUuid: entry.libraryUuid,
    designator: (pl && pl.part && (pl.part.multiUnitBase || pl.part.id)) || null,
    x: pl ? pl.x : 0,
    y: pl ? pl.y : 0,
    rotation: (pl && pl.rotation) || 0
  };
}

/** Verify that a placed schematic component's properties match the requested
 *  LCSC Supplier Part (and optional expected footprint). */
function checkPlacedDeviceIdentity({ wantLcsc, gotProperties }) {
  const want = normalizeLcscId(wantLcsc);
  const props = (gotProperties && typeof gotProperties === 'object') ? gotProperties : {};
  const got = normalizeLcscId(props['Supplier Part'] || props.supplierId || props['LCSC Part'] || '');
  if (!want) return { ok: true, wantLcsc: null, gotLcsc: got || null, reason: null };
  if (got === want) return { ok: true, wantLcsc: want, gotLcsc: got, reason: null };
  return {
    ok: false,
    wantLcsc: want,
    gotLcsc: got || null,
    reason: `LCSC mismatch: expected ${want}, got ${got || 'NONE'}`
  };
}

function isValidGeoCacheEntry(entry, req) {
  if (!entry || typeof entry !== 'object' || entry.error || !isValidSymbolGeo(entry.symbol)) return false;
  if (req && typeof req === 'object') {
    const wantLcsc = normalizeLcscId(req.lcsc);
    const cachedLcsc = normalizeLcscId(entry.supplierId || (entry.otherProperty && entry.otherProperty['Supplier Part']));
    if (wantLcsc && cachedLcsc && cachedLcsc !== wantLcsc) return false;
    const wantUuid = isValidDeviceUuid(req.deviceUuid) ? req.deviceUuid.trim().toLowerCase() : '';
    const cachedUuid = isValidDeviceUuid(entry.uuid) ? entry.uuid.trim().toLowerCase() : '';
    if (wantUuid && cachedUuid && cachedUuid !== wantUuid) return false;
  }
  return true;
}

function readGeoCache() {
  try {
    return JSON.parse(fs.readFileSync(CACHE_FILE, 'utf8'));
  } catch (e) {
    return {};
  }
}

function writeGeoCache(cache) {
  const tmp = `${CACHE_FILE}.tmp.${process.pid}.${Math.floor(Math.random() * 1e6)}`;
  try {
    fs.writeFileSync(tmp, JSON.stringify(cache), 'utf8');
    fs.renameSync(tmp, CACHE_FILE);
  } catch (e) {
    try { fs.unlinkSync(tmp); } catch (_) { /* ignore */ }
  }
}

const GEOMETRY_HELPER = `
async function try2(fn) {
  let last;
  for (let i = 0; i < 3; i += 1) {
    try { return await fn(); } catch (e) { last = e; await new Promise((r) => setTimeout(r, 800)); }
  }
  throw last;
}
`;

// Shared readiness helpers: waitReady, pagesOf (schematic pages), pcbsOf (PCB
// documents). Every snippet that touches the editor waits for the project to
// load and polls the document tree until it is populated (adaptive for large
// >3 MB .epcb2/.esch2 boards and AEF_CLIENT_MOUNT_TIMEOUT_S; zero extra wait once ready).
function readyHelperSnippet(mountTimeoutMs) {
  const budgetMs = Math.max(1000, Number(mountTimeoutMs) || 60000);
  const pollMs = 750;
  const maxRounds = Math.max(1, Math.ceil(budgetMs / pollMs));
  const budgetSec = Math.round(budgetMs / 1000);
  return `
async function waitReady() {
  try { await eda.dmt_Project.waitForReady(); } catch (e) { /* older builds */ }
}
async function pagesOf() {
  await waitReady();
  let p = await eda.dmt_Schematic.getAllSchematicPagesInfo();
  for (let i = 0; i < ${maxRounds} && (!Array.isArray(p) || !p.length); i += 1) { await new Promise((r) => setTimeout(r, ${pollMs})); p = await eda.dmt_Schematic.getAllSchematicPagesInfo(); }
  if (!Array.isArray(p) || !p.length) throw new Error('schematic pages unavailable after ${budgetSec}s (project not loaded?)');
  return p;
}
async function schsOf() {
  await waitReady();
  let s = await eda.dmt_Schematic.getAllSchematicsInfo();
  for (let i = 0; i < ${maxRounds} && (!Array.isArray(s) || !s.length); i += 1) { await new Promise((r) => setTimeout(r, ${pollMs})); s = await eda.dmt_Schematic.getAllSchematicsInfo(); }
  if (!Array.isArray(s) || !s.length) throw new Error('schematic list unavailable after ${budgetSec}s (project not loaded?)');
  return s;
}
async function pcbsOf() {
  await waitReady();
  let p = await eda.dmt_Pcb.getAllPcbsInfo();
  for (let i = 0; i < ${maxRounds} && (!Array.isArray(p) || !p.length); i += 1) { await new Promise((r) => setTimeout(r, ${pollMs})); p = await eda.dmt_Pcb.getAllPcbsInfo(); }
  if (!Array.isArray(p) || !p.length) throw new Error('PCB list unavailable after ${budgetSec}s (project not loaded?)');
  return p;
}
`;
}

const READY_HELPER = readyHelperSnippet(60000);

/** Resolve device geometry for a batch of library references.
 *  requests: [{ key, name?, lcsc? }] -> [{key, name, uuid, libraryUuid,
 *  designator, symbol:{bbox,pins}, footprint:{bbox,pads}}] */
function resolveDevices(requests, opts) {
  const cache = (opts && opts.noCache) ? {} : readGeoCache();
  const hitByKey = new Map();
  const missing = [];
  for (const r of requests || []) {
    const ck = JSON.stringify([normalizeLcscId(r.lcsc), String(r.name || ''), String(r.subPartName || '')]);
    if (isValidGeoCacheEntry(cache[ck], r)) {
      hitByKey.set(r.key, Object.assign({}, cache[ck], { key: r.key }));
    } else {
      missing.push(Object.assign({}, r, { _ck: ck }));
    }
  }
  if (missing.length) {
    const info = CLI.requireCli(opts);
    const session = CLI.openProject(info.bin, null);
    let fresh;
    try {
      const code = `
${GEOMETRY_HELPER}
const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
await eda.lib_LibrariesList.getAllLibrariesList().catch(() => {});
try { await eda.lib_Device.searchByProperties({ supplierId: 'C7950' }, sys, undefined, undefined, 1, 1); } catch (e) { /* warm-up */ }
const reqs = __CLI__.args.reqs;
const out = [];
for (const r of reqs) {
  const wantLcsc = String(r.lcsc || '').trim().toUpperCase();
  const wantUuid = (typeof r.deviceUuid === 'string' && /^[0-9a-f]{32}$/i.test(r.deviceUuid.trim())) ? r.deviceUuid.trim() : '';
  const lcscOf = (x) => String(
    (x && x.otherProperty && x.otherProperty['Supplier Part'])
    || (x && x.property && x.property.otherProperty && x.property.otherProperty['Supplier Part'])
    || (x && x.supplierId)
    || ''
  ).trim().toUpperCase();
  let items = [];
  if (wantUuid && eda.lib_Device && typeof eda.lib_Device.get === 'function') {
    try {
      const byId = await try2(() => eda.lib_Device.get(wantUuid, sys));
      if (byId && byId.uuid) {
        const props = (byId.property && byId.property.otherProperty) || byId.otherProperty || {};
        const byIdLcsc = lcscOf(byId);
        if (!wantLcsc || !byIdLcsc || byIdLcsc === wantLcsc) {
          items = [Object.assign({}, byId, {
            otherProperty: props,
            symbolUuid: (byId.association && byId.association.symbolUuid) || byId.symbolUuid || (byId.symbol && byId.symbol.uuid),
            footprintUuid: (byId.association && byId.association.footprintUuid) || byId.footprintUuid || (byId.footprint && byId.footprint.uuid),
            footprintName: (byId.association && byId.association.footprintName) || byId.footprintName || (byId.footprint && byId.footprint.name) || props['Supplier Footprint'] || null,
            symbolName: (byId.association && byId.association.symbolName) || byId.symbolName || (byId.symbol && byId.symbol.name) || byId.name || null
          })];
        }
      }
    } catch (e) { /* fall back to supplierId/name search */ }
  }
  if (!items.length && wantLcsc) {
    items = await try2(() => eda.lib_Device.searchByProperties({ supplierId: wantLcsc }, sys, undefined, undefined, 10, 1));
    if (!items || !items.length) {
      items = await try2(() => eda.lib_Device.search(wantLcsc, sys, undefined, undefined, 10, 1));
    }
    const exactLcsc = (items || []).filter((x) => lcscOf(x) === wantLcsc);
    if (exactLcsc.length) {
      items = exactLcsc;
    } else {
      const noConflict = (items || []).filter((x) => !lcscOf(x));
      items = noConflict;
    }
  } else if (!items.length && r.name) {
    items = await try2(() => eda.lib_Device.search(r.name, sys, undefined, undefined, 10, 1));
  }
  const exactUuid = wantUuid ? (items || []).find((x) => String(x.uuid || '').toLowerCase() === wantUuid.toLowerCase()) : null;
  const exact = exactUuid || (items || []).find((x) => String(x.name || '').toLowerCase() === String(r.name || '').toLowerCase());
  const d = exact || (items && items[0]) || null;
  if (!d || (wantLcsc && lcscOf(d) && lcscOf(d) !== wantLcsc)) {
    out.push({ key: r.key, error: wantLcsc ? ('lcsc not found or mismatched: ' + wantLcsc) : 'not found', name: r.name || r.lcsc });
    continue;
  }
  const symUuid = (d.symbol && d.symbol.uuid) || d.symbolUuid;
  const fpUuid = (d.footprint && d.footprint.uuid) || d.footprintUuid;
  const sym = symUuid ? await try2(() => eda.lib_Symbol.getGeometry(symUuid, sys, r.subPartName)) : null;
  const fp = fpUuid ? await try2(() => eda.lib_Footprint.getGeometry(fpUuid, sys)) : null;
  out.push({
    key: r.key,
    subPartName: r.subPartName,
    name: d.name,
    uuid: d.uuid,
    libraryUuid: sys,
    designator: (d.otherProperty && d.otherProperty.Designator) || 'U?',
    supplierId: (d.otherProperty && d.otherProperty['Supplier Part']) || d.supplierId || null,
    manufacturer: (d.otherProperty && d.otherProperty.Manufacturer) || d.manufacturer || null,
    description: (d.otherProperty && d.otherProperty.Description) || d.description || null,
    supplierFootprint: (d.otherProperty && d.otherProperty['Supplier Footprint']) || d.supplierFootprint || null,
    otherProperty: d.otherProperty || null,
    model3d: (d.otherProperty && d.otherProperty['3D Model']) || null,
    model3dTitle: (d.otherProperty && d.otherProperty['3D Model Title']) || null,
    model3dTransform: (d.otherProperty && d.otherProperty['3D Model Transform']) || null,
    symbolName: d.symbolName || (d.symbol && d.symbol.name) || null,
    footprintName: d.footprintName || (d.footprint && d.footprint.name) || null,
    symbol: sym,
    footprint: fp
  });
}
return out;
`;
      fresh = CLI.invoke(info.bin, session, code, { args: { reqs: missing }, timeout: Number((opts && opts.timeout) || 240000) });
    } finally {
      CLI.closeSession(info.bin, session);
    }
    const ckByKey = new Map(missing.map((m) => [m.key, m._ck]));
    let dirty = false;
    for (const item of fresh || []) {
      hitByKey.set(item.key, item);
      const ck = ckByKey.get(item.key);
      if (ck && isValidGeoCacheEntry(item)) {
        cache[ck] = item;
        dirty = true;
      }
    }
    if (dirty && !(opts && opts.noCache)) writeGeoCache(cache);
  }
  return (requests || []).map((r) => hitByKey.get(r.key) || { key: r.key, error: 'not resolved' });
}

/** Split a plan into invocations small enough for a Windows command line
 *  (`--args` travels as an argument; large boards exceed ~32 KB). */
function chunkBySize(items, budget) {
  const out = [];
  let cur = [];
  let len = 2;
  for (const it of items || []) {
    const s = JSON.stringify(it).length;
    if (cur.length && len + s > budget) { out.push(cur); cur = []; len = 2; }
    cur.push(it);
    len += s + 1;
  }
  if (cur.length) out.push(cur);
  return out;
}

// A record whose body is empty carries no data, except NET: the file format
// keeps one empty NET record as a placeholder.
const SHELL_TYPES = new Set(['COMPONENT', 'ATTR', 'PAD_NET', 'RULE_SELECTOR']);

/** Drop the empty COMPONENT / ATTR / PAD_NET / RULE_SELECTOR records the
 *  client leaves behind when it deletes footprints on a schematic → PCB
 *  import (4.1.94). They are invisible in the editor but the netlist reader
 *  still counts their pads, so a stale PAD_NET turns into phantom pins.
 *  Returns the number of records removed. */
function stripEmptyShells(projectDir) {
  let removed = 0;
  const visit = (dir) => {
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return; }
    for (const ent of entries) {
      const file = path.join(dir, ent.name);
      if (ent.isDirectory()) { visit(file); continue; }
      if (!/\.epcb2$/i.test(ent.name)) continue;
      const raw = fs.readFileSync(file, 'utf8');
      const lines = raw.split(/\r?\n/);
      const kept = [];
      for (const line of lines) {
        const sep = line.indexOf('||');
        if (sep > 0) {
          let head = null;
          try { head = JSON.parse(line.slice(0, sep)); } catch (e) { /* not a record head */ }
          const body = line.slice(sep + 2);
          if (head && SHELL_TYPES.has(head.type) && /^(\{\})?\|*$/.test(body)) {
            removed += 1;
            continue;
          }
        }
        kept.push(line);
      }
      if (kept.length !== lines.length) {
        fs.writeFileSync(file, kept.join('\n'), 'utf8');
      }
    }
  };
  visit(projectDir);
  return removed;
}

/** Reset stale hardcoded Name overrides on SYS_LIB schematic instances whose
 *  embedded DEVICE defines a formula Name (`={Value}` / `={Manufacturer Part}`).
 *  Some SYS_LIB symbols (e.g. CC0603KRX7R9BB104, CL31A106KBHNNNE, SMCJ33CA) bake
 *  a literal Name attr inside the symbol; updateAttribute copies it onto the
 *  instance, overriding `={Value}` (showing ugly MPN instead of `100nF`) and
 *  triggering EasyEDA Pro's ATTRMATCHCODE warning. Setting `value: null`
 *  restores clean formula inheritance identical to clean SYS_LIB parts. */
function normalizeLibraryNameAttrs(projectDir) {
  let fixed = 0;
  const visit = (dir) => {
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return; }
    for (const ent of entries) {
      const file = path.join(dir, ent.name);
      if (ent.isDirectory()) { visit(file); continue; }
      if (!/\.esch2$/i.test(ent.name)) continue;
      const raw = fs.readFileSync(file, 'utf8');
      const lines = raw.split(/\r?\n/);
      // Pass 1: find embedded DEVICE docs with formula Name (`={...}`) and map compId -> deviceUuid
      const formulaDevices = new Set();
      let curDocType = null;
      let curDocUuid = null;
      let inMainDoc = false;
      const compDevice = new Map();
      for (const line of lines) {
        const sep = line.indexOf('||');
        if (sep <= 0) continue;
        let head, body;
        try {
          head = JSON.parse(line.slice(0, sep));
          body = JSON.parse(line.slice(sep + 2).replace(/\|+$/, '') || '{}');
        } catch (e) { continue; }
        if (head.type === 'DOCHEAD') {
          curDocType = body.docType || null;
          curDocUuid = body.uuid || null;
          inMainDoc = curDocType === 'SCH_PAGE';
          continue;
        }
        if (curDocType === 'DEVICE' && head.type === 'META') {
          const nm = body && body.attributes && body.attributes.Name;
          if (typeof nm === 'string' && nm.startsWith('={')) {
            formulaDevices.add(curDocUuid);
          }
        } else if (inMainDoc && head.type === 'ATTR' && body.key === 'Device' && body.parentId && body.value) {
          compDevice.set(body.parentId, body.value);
        }
      }
      if (!formulaDevices.size) continue;
      // Pass 2: clear hardcoded Name overrides on SCH_PAGE instances of formula devices
      inMainDoc = false;
      let dirty = false;
      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i];
        const sep = line.indexOf('||');
        if (sep <= 0) continue;
        let head, body;
        try {
          head = JSON.parse(line.slice(0, sep));
          body = JSON.parse(line.slice(sep + 2).replace(/\|+$/, '') || '{}');
        } catch (e) { continue; }
        if (head.type === 'DOCHEAD') {
          inMainDoc = body.docType === 'SCH_PAGE';
          continue;
        }
        if (inMainDoc && head.type === 'ATTR' && body.key === 'Name' && body.parentId
          && formulaDevices.has(compDevice.get(body.parentId))
          && typeof body.value === 'string' && body.value.length && !body.value.startsWith('={')) {
          body.value = null;
          body.keyVisible = null;
          lines[i] = line.slice(0, sep + 2) + JSON.stringify(body) + '|';
          fixed += 1;
          dirty = true;
        }
      }
      if (dirty) fs.writeFileSync(file, lines.join('\n'), 'utf8');
    }
  };
  visit(projectDir);
  return fixed;
}

/** Rewrite the BOARD_OUTLINE rectangle in the project's main PCB document.
 *  Used after the client's auto layout when its arrangement needs more room
 *  than the planned outline (the engine may park a part just outside the
 *  board, which the DRC's edge rule rejects). Returns the number of files
 *  changed. */
function resizeBoardOutline(projectDir, rect) {
  let changed = 0;
  const visit = (dir) => {
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return; }
    for (const ent of entries) {
      const file = path.join(dir, ent.name);
      if (ent.isDirectory()) { visit(file); continue; }
      if (!/\.epcb2$/i.test(ent.name)) continue;
      const raw = fs.readFileSync(file, 'utf8');
      const lines = raw.split(/\r?\n/);
      let hit = false;
      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i];
        const sep = line.indexOf('||');
        if (sep <= 0) continue;
        let head;
        try { head = JSON.parse(line.slice(0, sep)); } catch (e) { continue; }
        if (!head || head.type !== 'POLY') continue;
        let body;
        try { body = JSON.parse(line.slice(sep + 2).replace(/\|+$/, '')); } catch (e) { continue; }
        if (!body || body.polyType !== 'BOARD_OUTLINE') continue;
        body.path = ['R', rect.x, rect.y + rect.h, rect.w, rect.h, 0, 0];
        lines[i] = line.slice(0, sep + 2) + JSON.stringify(body) + '|';
        hit = true;
      }
      if (hit) {
        fs.writeFileSync(file, lines.join('\n'), 'utf8');
        changed += 1;
      }
    }
  };
  visit(projectDir);
  return changed;
}

/** Place library instances in an EXISTING project (already on disk).
 *  - symbols: sch_SourcePrimitiveComponent.add, per size-bounded batch;
 *  - PCB: importChanges(force) once, then planned positions per batch. */
function placeInstances(projectDir, placement, opts) {
  const info = CLI.requireCli(opts);
  const results = {
    symbols: [],
    flags: [],
    wires: [],
    footprints: [],
    imported: false,
    importError: null,
    schematicParts: 0,
    removed: 0,
    missing: [],
    moved: 0,
    shellsRemoved: 0,
    batches: 0,
    attrs: [],
    nc: { marked: [], failed: [] }
  };
  const timeout = Number((opts && opts.timeout) || 600000);
  // Flush all modified schematic pages to disk: sch_SourcePrimitive* writes to
  // the client's in-memory source store and only persists to .esch2 once each
  // page is opened (loading the updated source store) and saved.
  const flushSchPages = (session, pageNames) => {
    const uniqPages = [...new Set((pageNames || []).filter(Boolean))];
    CLI.invoke(info.bin, session, FLUSH_SCH_PAGES, {
      args: { pageNames: uniqPages },
      timeout
    });
    results.batches += 1;
  };
  // Designator/name rows go through the source API (updateAttribute): the
  // positions are derived from the authored schematic but applied by the client, so
  // they also cover symbols the client placed itself.
  const applyAttrs = (session) => {
    const touchedPages = new Set();
    for (const chunk of chunkBySize(placement.attrPlan || [], 9000)) {
      for (const a of chunk) if (a.pageName) touchedPages.add(a.pageName);
      const at = CLI.invoke(info.bin, session, UPDATE_ATTRS, {
        args: { plan: { schematicName: placement.schematicName, attrs: chunk } },
        timeout
      });
      results.attrs.push(...((at && at.attrs) || []));
      results.batches += 1;
    }
    if (touchedPages.size) flushSchPages(session, [...touchedPages]);
  };
  // No-connect markers are client-managed state (not expressible in the source
  // records), so they are applied through sch_PrimitivePin.modify after the
  // symbols exist.
  const applyNc = (session) => {
    if (!(placement.ncPlan || []).length) return;
    try {
      const nc = CLI.invoke(info.bin, session, MARK_NC, {
        args: { plan: { items: placement.ncPlan } },
        timeout
      });
      results.nc.marked.push(...((nc && nc.marked) || []));
      results.nc.failed.push(...((nc && nc.failed) || []));
      results.batches += 1;
    } catch (e) {
      results.nc.failed.push({ ref: '*', error: String(e && e.message || e) });
    }
  };

  // Phase 1 — place the official symbols and draw the wiring through the
  // source API, then save. The client only exposes these source edits to its
  // netlist engine after the project is (re)loaded, so the PCB import gets a
  // fresh session in phase 2.
  if ((placement.sch || []).length || (placement.flagPlan || []).length
    || (placement.wirePlan || []).length) {
    const session = CLI.openProject(info.bin, projectDir);
    try {
      for (const chunk of chunkBySize(placement.sch || [], 9000)) {
        const res = CLI.invoke(info.bin, session, PLACE_SYMBOLS, {
          args: { plan: { sch: chunk } },
          timeout
        });
        results.symbols.push(...((res && res.symbols) || []));
        results.batches += 1;
      }
      // flags and ports first: they name the nets the wires connect to
      for (const chunk of chunkBySize(placement.flagPlan || [], 9000)) {
        const fl = CLI.invoke(info.bin, session, ADD_FLAGS, {
          args: { plan: { schematicName: placement.schematicName, flags: chunk } },
          timeout
        });
        results.flags.push(...((fl && fl.flags) || []));
        results.batches += 1;
      }
      for (const chunk of chunkBySize(placement.wirePlan || [], 9000)) {
        const wr = CLI.invoke(info.bin, session, DRAW_WIRES, {
          args: { plan: { schematicName: placement.schematicName, wires: chunk } },
          timeout
        });
        results.wires.push(...((wr && wr.wires) || []));
        results.batches += 1;
      }
      const touchedPages = [
        ...(placement.sch || []).map((s) => s.pageName),
        ...(placement.flagPlan || []).map((f) => f.pageName),
        ...(placement.wirePlan || []).map((w) => w.pageName)
      ];
      // no PCB pass will reopen the project: apply attrs before flushing pages
      if (!(placement.pcbPlan || []).length) {
        applyAttrs(session);
        flushSchPages(session, touchedPages);
        applyNc(session);
      } else {
        flushSchPages(session, touchedPages);
      }
    } finally {
      CLI.closeSession(info.bin, session);
    }
  }

  // Phase 2 — let the client build the PCB from the schematic and apply the
  // planned positions.
  if ((placement.pcbPlan || []).length) {
    const session = CLI.openProject(info.bin, projectDir);
    try {
      if ((placement.pcbPlan || []).length) {
        const imp = CLI.invoke(info.bin, session, IMPORT_PCB, {
        args: {
          plan: {
            schematicName: placement.schematicName,
            designators: placement.pcbPlan.map((p) => p.designator),
            expectedParts: placement.pcbPlan.length
          }
        },
        timeout
      });
      results.imported = !!(imp && imp.imported);
      results.importError = (imp && imp.importError) || null;
      results.schematicParts = (imp && imp.schematicParts) || 0;
      results.removed = (imp && imp.removed) || 0;
      results.missing = (imp && imp.missing) || [];
      results.batches += 1;

      for (const chunk of chunkBySize(placement.pcbPlan, 9000)) {
        const mv = CLI.invoke(info.bin, session, MOVE_FOOTPRINTS, {
          args: { moves: chunk },
          timeout
        });
        results.moved += (mv && mv.moved) || 0;
        results.footprints.push(...((mv && mv.footprints) || []));
        results.batches += 1;
      }
      // fresh session: every component (authored + client-placed) is loaded,
      // so the source API can address each one by designator
      applyAttrs(session);
      applyNc(session);
      }
    } finally {
      CLI.closeSession(info.bin, session);
    }
    // Safety net for the fallback path above (a pre-existing board whose
    // footprints had to be deleted): the client leaves empty shells behind.
    results.shellsRemoved = stripEmptyShells(projectDir);
  }
  results.nameAttrsFixed = normalizeLibraryNameAttrs(projectDir);
  return results;
}

const DRAW_WIRES = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const schs = await schsOf();
const projectId = schs[0].parentProjectUuid;
const sch = schs.find((x) => x.name === plan.schematicName) || schs[0];
const out = { wires: [] };
for (const w of plan.wires || []) {
  for (const pts of w.chains || []) {
    const line = [];
    for (let i = 0; i + 1 < pts.length; i += 2) line.push([pts[i], pts[i + 1]]);
    if (line.length < 2) continue;
    try {
      const opts = { projectId, schematicName: sch.name, pageName: w.pageName, line };
      if (w.net && !w.hideLabel) opts.net = w.net;
      const r = await eda.sch_SourcePrimitiveWire.add(opts);
      const wid = r && r.value && r.value.primitiveId;
      out.wires.push({ net: w.net, ok: !!(r && r.ok !== false), id: wid });
      if (!r || r.ok === false) out.wires[out.wires.length - 1].error = r && r.error;
    } catch (e) {
      out.wires.push({ net: w.net, ok: false, error: String(e && e.message || e) });
    }
  }
}
await eda.sch_Document.save().catch(() => {});
return out;
`;

const ADD_FLAGS = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const schs = await schsOf();
const projectId = schs[0].parentProjectUuid;
const sch = schs.find((x) => x.name === plan.schematicName) || schs[0];
const out = { flags: [] };
for (const f of plan.flags || []) {
  try {
    const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({
      projectId,
      schematicName: sch.name,
      pageName: f.pageName,
      type: f.type || 'Power',
      net: f.net,
      x: f.x,
      y: f.y,
      rotation: f.rotation || 0
    });
    out.flags.push({ net: f.net, ok: !!(r && r.ok !== false), id: r && r.value && r.value.primitiveId });
    if (!r || r.ok === false) out.flags[out.flags.length - 1].error = r && r.error;
  } catch (e) {
    out.flags.push({ net: f.net, ok: false, error: String(e && e.message || e) });
  }
}
await eda.sch_Document.save().catch(() => {});
return out;
`;

const PLACE_SYMBOLS = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const out = { symbols: [] };
const pages = await pagesOf();
const schs = await schsOf();
const projectId = schs[0].parentProjectUuid;
const sys = await eda.lib_LibrariesList.getSystemLibraryUuid();
const normLcsc = (v) => String(v || '').trim().toUpperCase();
const isUuid32 = (v) => typeof v === 'string' && /^[0-9a-f]{32}$/i.test(v.trim());
const lcscFromDevice = (d) => normLcsc(
  (d && d.otherProperty && d.otherProperty['Supplier Part'])
  || (d && d.property && d.property.otherProperty && d.property.otherProperty['Supplier Part'])
  || (d && d.supplierId)
  || ''
);
const lcscFromProps = (props) => normLcsc(
  (props && (props['Supplier Part'] || props.supplierId || props['LCSC Part'])) || ''
);

// Warm library lookup when any item carries an explicit deviceUuid or LCSC ID.
const hasExactIdentity = (plan.sch || []).some((s) => isUuid32(s.deviceUuid) || normLcsc(s.lcsc));
if (hasExactIdentity) {
  await eda.lib_LibrariesList.getAllLibrariesList().catch(() => {});
  try { await eda.lib_Device.searchByProperties({ supplierId: 'C7950' }, sys, undefined, undefined, 1, 1); } catch (e) { /* warm-up */ }
}

// Resolve canonical EasyEDA Pro device name + verified UUID/LCSC per unique
// (libraryUuid, deviceUuid, lcsc) so sch_SourcePrimitiveComponent.add never
// fuzzy-matches a colliding generic MPN (e.g. 2SK3018 C194460 -> C727148).
const metaCache = new Map();
async function resolveExactDeviceMeta(libUuid, rawUuid, rawLcsc) {
  const wantUuid = isUuid32(rawUuid) ? rawUuid.trim() : '';
  const wantLcsc = normLcsc(rawLcsc);
  const ck = libUuid + '|' + wantUuid + '|' + wantLcsc;
  if (metaCache.has(ck)) return metaCache.get(ck);
  let meta = { uuid: wantUuid || null, canonicalName: null, expectedLcsc: wantLcsc || null };
  if (wantUuid && eda.lib_Device && typeof eda.lib_Device.get === 'function') {
    try {
      const dev = await eda.lib_Device.get(wantUuid, libUuid);
      if (dev && dev.uuid) {
        const dLcsc = lcscFromDevice(dev);
        meta = {
          uuid: dev.uuid,
          canonicalName: dev.name || null,
          expectedLcsc: wantLcsc || dLcsc || null
        };
      }
    } catch (e) { /* fallback to LCSC search */ }
  }
  if ((!meta.canonicalName || !meta.uuid) && wantLcsc && eda.lib_Device) {
    try {
      let items = await eda.lib_Device.searchByProperties({ supplierId: wantLcsc }, libUuid, undefined, undefined, 10, 1);
      if (!items || !items.length) {
        items = await eda.lib_Device.search(wantLcsc, libUuid, undefined, undefined, 10, 1);
      }
      const hit = (items || []).find((x) => lcscFromDevice(x) === wantLcsc) || null;
      if (hit) {
        meta = {
          uuid: meta.uuid || hit.uuid || null,
          canonicalName: meta.canonicalName || hit.name || null,
          expectedLcsc: wantLcsc
        };
      }
    } catch (e) { /* keep partial meta */ }
  }
  metaCache.set(ck, meta);
  return meta;
}

const uuidFallbacks = [];
for (const s of plan.sch || []) {
  const page = pages.find((p) => p.name === s.pageName) || pages.find((p) => (p.parentSchematicUuid || '') === s.schematicUuid) || pages[0];
  const sch = schs.find((x) => x.name === s.schematicName) || schs[0];
  const libUuid = s.libraryUuid || sys;
  const wantLcsc = normLcsc(s.lcsc);
  const meta = (isUuid32(s.deviceUuid) || wantLcsc)
    ? await resolveExactDeviceMeta(libUuid, s.deviceUuid, wantLcsc)
    : { uuid: null, canonicalName: null, expectedLcsc: null };
  const targetUuid = (isUuid32(s.deviceUuid) ? s.deviceUuid.trim() : null) || meta.uuid || null;
  const expectedLcsc = wantLcsc || meta.expectedLcsc || '';
  const placeName = meta.canonicalName || s.deviceName;

  if (s.forceUuidCreate === true && targetUuid) {
    uuidFallbacks.push({
      outIdx: out.symbols.length,
      s, page, sch, libUuid, targetUuid, expectedLcsc,
      reason: 'forceUuidCreate'
    });
    out.symbols.push(null);
    continue;
  }

  try {
    const r = await eda.sch_SourcePrimitiveComponent.add({
      projectId,
      schematicName: sch.name,
      pageName: page.name,
      libraryUuid: libUuid,
      name: placeName,
      subPartName: s.subPartName,
      x: s.x, y: s.y,
      designator: s.designator,
      rotation: s.rotation || 0
    });
    const okAdd = !!(r && r.ok !== false);
    const pid = r && ((r.value && r.value.primitiveId) || r.primitiveId);
    if (!okAdd) {
      const errMsg = (r && r.error && (r.error.message || JSON.stringify(r.error))) || 'sch_SourcePrimitiveComponent.add failed';
      if (targetUuid) {
        uuidFallbacks.push({ outIdx: out.symbols.length, s, page, sch, libUuid, targetUuid, expectedLcsc, reason: 'source_add_failed: ' + errMsg });
        out.symbols.push(null);
      } else {
        out.symbols.push({ ref: s.designator, ok: false, error: errMsg });
      }
      continue;
    }

    // Post-placement Supplier Part verification: catch any silent MPN hijack immediately!
    let gotLcsc = '';
    let gotFp = null;
    if (expectedLcsc && pid) {
      const got = await eda.sch_SourcePrimitiveComponent.get({
        projectId, schematicName: sch.name, pageName: page.name, primitiveId: pid
      }).catch(() => null);
      const gotProps = got && got.ok !== false && got.value && got.value.properties ? got.value.properties : null;
      gotLcsc = lcscFromProps(gotProps);
      gotFp = (gotProps && (gotProps['Supplier Footprint'] || gotProps['3D Model Title'])) || null;
      if (gotLcsc !== expectedLcsc) {
        await eda.sch_SourcePrimitiveComponent.remove({
          projectId, schematicName: sch.name, pageName: page.name, primitiveId: pid
        }).catch(() => {});
        const reason = 'LCSC mismatch after source add: expected ' + expectedLcsc + ', got ' + (gotLcsc || 'NONE');
        if (targetUuid) {
          uuidFallbacks.push({ outIdx: out.symbols.length, s, page, sch, libUuid, targetUuid, expectedLcsc, reason });
          out.symbols.push(null);
        } else {
          out.symbols.push({ ref: s.designator, ok: false, error: reason });
        }
        continue;
      }
    }

    out.symbols.push({
      ref: s.designator,
      ok: true,
      id: pid,
      lcsc: gotLcsc || expectedLcsc || null,
      deviceUuid: targetUuid,
      canonicalName: placeName,
      footprint: gotFp,
      method: 'source_add'
    });
  } catch (e) {
    const errMsg = String(e && e.message || e);
    if (targetUuid) {
      uuidFallbacks.push({ outIdx: out.symbols.length, s, page, sch, libUuid, targetUuid, expectedLcsc, reason: 'source_add_throw: ' + errMsg });
      out.symbols.push(null);
    } else {
      out.symbols.push({ ref: s.designator, ok: false, error: errMsg });
    }
  }
}

// Exact-UUID recovery path via eda.sch_PrimitiveComponent.create({ libraryUuid, uuid })
// Immune to any name collisions in EasyEDA Pro's library search index.
if (uuidFallbacks.length) {
  const byPage = new Map();
  for (const item of uuidFallbacks) {
    const k = item.page.uuid;
    if (!byPage.has(k)) byPage.set(k, []);
    byPage.get(k).push(item);
  }
  for (const [pageUuid, items] of byPage) {
    await eda.dmt_EditorControl.openDocument(pageUuid);
    await new Promise((r) => setTimeout(r, 900));
    for (const item of items) {
      const s = item.s;
      try {
        const c = await eda.sch_PrimitiveComponent.create(
          { libraryUuid: item.libUuid, uuid: item.targetUuid },
          s.x, s.y,
          s.subPartName || undefined,
          s.rotation || 0,
          false, true, true
        );
        if (!c) {
          out.symbols[item.outIdx] = { ref: s.designator, ok: false, error: item.reason + '; uuid create returned null' };
          continue;
        }
        if (c.setState_Designator) {
          c.setState_Designator(s.designator);
          await c.done();
        }
        const cid = c.getState_PrimitiveId ? c.getState_PrimitiveId() : null;
        const other = c.getState_OtherProperty ? c.getState_OtherProperty() : null;
        const gotLcsc = normLcsc((c.getState_SupplierId ? c.getState_SupplierId() : '') || (other && other['Supplier Part']) || '');
        const fpObj = c.getState_Footprint ? c.getState_Footprint() : null;
        const gotFp = (fpObj && fpObj.name) || (other && other['Supplier Footprint']) || null;
        if (item.expectedLcsc && gotLcsc !== item.expectedLcsc) {
          if (cid && eda.sch_PrimitiveComponent && eda.sch_PrimitiveComponent.delete) {
            await eda.sch_PrimitiveComponent.delete([cid]).catch(() => {});
          }
          out.symbols[item.outIdx] = {
            ref: s.designator,
            ok: false,
            error: 'LCSC mismatch even after exact-UUID create: expected ' + item.expectedLcsc + ', got ' + (gotLcsc || 'NONE')
          };
          continue;
        }
        out.symbols[item.outIdx] = {
          ref: s.designator,
          ok: true,
          id: cid,
          lcsc: gotLcsc || item.expectedLcsc || null,
          deviceUuid: item.targetUuid,
          footprint: gotFp,
          method: 'uuid_create_fallback',
          fallbackReason: item.reason
        };
      } catch (e) {
        out.symbols[item.outIdx] = {
          ref: s.designator,
          ok: false,
          error: item.reason + '; uuid create error: ' + String(e && e.message || e)
        };
      }
    }
    await eda.sch_Document.save().catch(() => {});
    await new Promise((r) => setTimeout(r, 500));
  }
}
return out;
`;

const FLUSH_SCH_PAGES = `
${READY_HELPER}
const want = new Set((__CLI__.args && __CLI__.args.pageNames) || []);
const pages = await pagesOf();
const targets = want.size ? pages.filter((p) => want.has(p.name)) : pages;
const saved = [];
for (const p of targets) {
  await eda.dmt_EditorControl.openDocument(p.uuid);
  await new Promise((r) => setTimeout(r, 450));
  const ok = await eda.sch_Document.save().catch(() => false);
  saved.push({ page: p.name, ok: !!ok });
}
return { saved };
`;

const IMPORT_PCB = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const out = { imported: false, removed: 0, schematicParts: 0 };

// The import reads what the client has loaded, so make sure every schematic
// page is open and its netlist sees all components before asking for the
// update (freshly placed library symbols become visible asynchronously).
const pages = await pagesOf();
for (const p of pages) {
  await eda.dmt_EditorControl.openDocument(p.uuid);
  await new Promise((r) => setTimeout(r, 400));
}
if (pages.length) await eda.dmt_EditorControl.openDocument(pages[pages.length - 1].uuid);
await new Promise((r) => setTimeout(r, 900));
for (let i = 0; i < 20; i += 1) {
  try {
    const f = await eda.sch_ManufactureData.getNetlistFile('sch', 'JLCEDA');
    if (f) {
      const raw = JSON.parse(await f.text());
      const refs = new Set(Object.values(raw.components || {}).map((c) => c.props && c.props.Designator).filter(Boolean));
      out.schematicParts = refs.size;
      if (refs.size >= (plan.expectedParts || 0)) break;
    }
  } catch (e) { /* retry */ }
  await new Promise((r) => setTimeout(r, 700));
}

const pcbs = await pcbsOf();
await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
await new Promise((r) => setTimeout(r, 1500));
// Drop the skill's own footprint instances first: the import then takes its
// clean "create from schematic" path. (Updating the pre-placed instances in
// place leaves a few multi-part footprints out on 4.1.94.) PCB-only parts that
// are not in the schematic keep their instances.
const planned = new Set((plan.designators || []).map(String));
const comps = await eda.pcb_PrimitiveComponent.getAll();
const stale = comps
  .filter((c) => {
    const ref = c.getState_Designator ? c.getState_Designator() : null;
    return ref && planned.has(String(ref));
  })
  .map((c) => (c.getState_PrimitiveId ? c.getState_PrimitiveId() : null))
  .filter(Boolean);
if (stale.length) {
  await eda.pcb_PrimitiveComponent.delete(stale);
  out.removed = stale.length;
}
await eda.pcb_Document.save();
await new Promise((r) => setTimeout(r, 800));
const schs = await schsOf();
const sch = schs.find((x) => x.name === plan.schematicName) || schs[0];
try {
  out.imported = await eda.pcb_Document.importChanges(sch.uuid, true);
} catch (e) {
  out.importError = String(e && e.message || e);
}
await new Promise((r) => setTimeout(r, 1200));
// The import commits asynchronously inside the client: poll until every
// planned designator is visible (or give up after 20 s and report).
const pollMissing = async (ms) => {
  const deadline = Date.now() + ms;
  out.missing = [];
  for (;;) {
    const all = await eda.pcb_PrimitiveComponent.getAll();
    const have = new Set(all.map((c) => (c.getState_Designator ? String(c.getState_Designator()) : '')).filter(Boolean));
    out.missing = (plan.designators || []).filter((d) => !have.has(String(d)));
    if (!out.missing.length || Date.now() > deadline) break;
    await new Promise((r) => setTimeout(r, 600));
  }
};
await pollMissing(20000);
// importChanges takes the SCHEMATIC uuid (the page uuid is not the API
// contract). A true return with zero footprints created is a client API
// bug, not a wrong-uuid symptom: surface it as such instead of retrying with
// a page uuid, which would hide the defect.
out.created = (plan.designators || []).length - out.missing.length;
if (out.imported && (plan.designators || []).length && out.created === 0) {
  // Measured: a schematic with no footprint-bearing component (only power
  // flags / symbol-only parts) imports "successfully" with nothing to place.
  // Nothing else about the schematic UUID or the API is wrong.
  out.importEmpty = 'importChanges returned true but created 0 footprints — no footprint-bearing component in the schematic netlist (or the import was skipped)';
}
await eda.pcb_Document.save();
return out;
`;

const MOVE_FOOTPRINTS = `
${READY_HELPER}
const pcbs = await pcbsOf();
await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
await new Promise((r) => setTimeout(r, 800));
const comps = await eda.pcb_PrimitiveComponent.getAll();
const byRef = new Map();
for (const c of comps) {
  const ref = c.getState_Designator ? c.getState_Designator() : null;
  if (ref) byRef.set(String(ref), c);
}
const out = { moved: 0, footprints: [] };
for (const p of __CLI__.args.moves || []) {
  const c = byRef.get(String(p.designator));
  const id = c && c.getState_PrimitiveId ? c.getState_PrimitiveId() : null;
  if (!id) {
    out.footprints.push({ ref: p.designator, ok: false, error: 'not in the PCB after import' });
    continue;
  }
  try {
    await eda.pcb_PrimitiveComponent.modify(id, { x: p.x, y: p.y, rotation: p.rotation || 0 });
    out.moved += 1;
    out.footprints.push({ ref: p.designator, ok: true, id });
  } catch (e) {
    out.footprints.push({ ref: p.designator, ok: false, error: String(e && e.message || e) });
  }
}
await eda.pcb_Document.save();
return out;
`;

/** Set the client's no-connect marker on the design's NC pins.
 *  Document-scoped API: the page must be opened (rendered) first, then
 *  sch_PrimitiveComponent.getAllPinsByPrimitiveId + sch_PrimitivePin.modify
 *  with noConnected:true. The state is client-managed — it is not written into
 *  the sheet source records, so offline builds keep the NC stub+label. */
const MARK_NC = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const pages = await pagesOf();
const out = { marked: [], failed: [] };
if (!plan.items || !plan.items.length) return out;
if (!eda.sch_PrimitivePin || typeof eda.sch_PrimitivePin.modify !== 'function') {
  out.failed.push({ ref: '*', error: 'sch_PrimitivePin.modify is unavailable in this client build' });
  return out;
}
const byPage = new Map();
for (const it of plan.items) {
  const k = it.pageName || (pages[0] && pages[0].name) || 'P1';
  if (!byPage.has(k)) byPage.set(k, []);
  byPage.get(k).push(it);
}
for (const [pageName, items] of byPage) {
  const page = pages.find((p) => p.name === pageName) || pages[0];
  if (!page) {
    for (const it of items) out.failed.push({ ref: it.designator, error: 'page not found' });
    continue;
  }
  await eda.dmt_EditorControl.openDocument(page.uuid);
  await new Promise((r) => setTimeout(r, 1200));
  let comps = [];
  for (let i = 0; i < 20 && !comps.length; i += 1) {
    try { comps = await eda.sch_PrimitiveComponent.getAll(); } catch (e) { comps = []; }
    if (!comps.length) await new Promise((r) => setTimeout(r, 500));
  }
  for (const it of items) {
    const matched = [];
    for (const c of comps) {
      const d = c.getState_Designator ? String(c.getState_Designator()) : '';
      if (!d) continue;
      if (d === it.designator || d.indexOf(it.designator + '.') === 0
        || new RegExp('^' + it.designator + '[A-Z]$').test(d)) { matched.push(c); }
    }
    if (!matched.length) {
      out.failed.push({ ref: it.designator, error: 'component not found on ' + page.name });
      continue;
    }
    const pins = [];
    for (const comp of matched) {
      const id = comp && (comp.getState_PrimitiveId ? comp.getState_PrimitiveId() : comp.primitiveId);
      if (!id) continue;
      try {
        const upins = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(id);
        if (Array.isArray(upins)) pins.push(...upins);
      } catch (e) { /* skip unit */ }
    }
    for (const num of it.pins || []) {
      const pin = pins.find((p) => String(p.pinNumber) === String(num));
      if (!pin || !pin.primitiveId) {
        out.failed.push({ ref: it.designator, pin: String(num), error: 'pin not found' });
        continue;
      }
      try {
        await eda.sch_PrimitivePin.modify(pin.primitiveId, { noConnected: true });
        out.marked.push({ ref: it.designator, pin: String(num) });
      } catch (e) {
        out.failed.push({ ref: it.designator, pin: String(num), error: String(e && e.message || e) });
      }
    }
  }
}
await eda.sch_Document.save().catch(() => {});
return out;
`;

/** Place the designator/name rows through the source API.
 *  `updateAttribute` addresses an attribute by (component id, key); the
 *  component is looked up by designator on the named page. Coordinates are the
 *  sheet coordinates the offline engine computed — identical to the values in
 *  the authored ATTR records, so a client build and an offline build agree. */
const UPDATE_ATTRS = `
${READY_HELPER}
const plan = __CLI__.args.plan;
const schs = await schsOf();
const projectId = schs[0].parentProjectUuid;
const sch = schs.find((x) => x.name === plan.schematicName) || schs[0];
const out = { attrs: [] };
for (const a of plan.attrs || []) {
  const rec = { ref: a.designator, key: a.key, ok: false };
  try {
    const g = await eda.sch_SourcePrimitiveComponent.get({
      projectId, schematicName: sch.name, pageName: a.pageName, designator: a.designator
    });
    const detail = g && g.ok !== false ? (g.value || g) : null;
    const id = detail && (detail.primitiveId || detail.id);
    if (!id) {
      rec.error = (g && g.error && g.error.message) || 'component not found';
      out.attrs.push(rec);
      continue;
    }
    const r = await eda.sch_SourcePrimitiveComponent.updateAttribute({
      projectId, schematicName: sch.name, pageName: a.pageName,
      primitiveId: id, key: a.key, x: a.x, y: a.y, rotation: 0, valueVisible: true
    });
    rec.ok = !!(r && r.ok !== false);
    if (!rec.ok) rec.error = (r && r.error && r.error.message) || 'updateAttribute failed';
  } catch (e) {
    rec.error = String(e && e.message || e);
  }
  out.attrs.push(rec);
}
await eda.sch_Document.save().catch(() => {});
return out;
`;

/** Run the client's schematic DRC on an existing project.
 *  Returns {passed, counts, violations} — violations keep rule / net / the
 *  primitives (designator, pin name, sheet) needed for a fix. */
function schDrc(projectDir, opts) {
  const info = CLI.requireCli(opts);
  const o = opts || {};
  let mountMs = Number(o.mountTimeoutMs || 0);
  if (!Number.isFinite(mountMs) || mountMs <= 0) {
    const envSec = Number(process.env.AEF_CLIENT_MOUNT_TIMEOUT_S);
    if (Number.isFinite(envSec) && envSec > 0) {
      mountMs = Math.max(1000, Math.round(envSec * 1000));
    } else {
      mountMs = 60000;
    }
  }
  const session = CLI.openProject(info.bin, projectDir, { timeout: Math.max(120000, mountMs + 30000) });
  try {
    const code = buildSchDrcSnippet(mountMs);
    return CLI.invoke(info.bin, session, code, {
      timeout: Math.max(Number(o.timeout || 180000), mountMs + 90000)
    });
  } finally {
    CLI.closeSession(info.bin, session);
  }
}

function buildSchDrcSnippet(mountTimeoutMs) {
  return `
${readyHelperSnippet(mountTimeoutMs)}
const pages = await pagesOf();
const validPages = (Array.isArray(pages) ? pages : []).filter((p) => p && typeof p.uuid === 'string' && p.uuid.length > 0);
if (!validPages.length) return { error: 'schematic pages unavailable (no valid page uuid)' };
let firstTab;
// EasyEDA Pro V4.1+ sch_Drc.check(true, false, true) runs project-wide across all schematic sheets
// once any schematic tab is active. For large multi-page schematics (>10 pages), opening every single
// page sequentially can take >4 minutes and trigger timeout/empty-page races; open page 0 directly.
const pagesToOpen = validPages.length <= 10 ? validPages : [validPages[0]];
for (const p of pagesToOpen) {
  const tab = await eda.dmt_EditorControl.openDocument(p.uuid);
  if (!firstTab && tab) firstTab = tab;
  await new Promise((r) => setTimeout(r, 300));
}
let raw;
for (let attempt = 0; attempt < 4; attempt += 1) {
  const activate = typeof eda.dmt_EditorControl.activateDocument === 'function';
  if (!firstTab || !activate || !await eda.dmt_EditorControl.activateDocument(firstTab)) {
    firstTab = await eda.dmt_EditorControl.openDocument(validPages[0].uuid);
    if (firstTab && activate) await eda.dmt_EditorControl.activateDocument(firstTab);
  }
  await new Promise((r) => setTimeout(r, 900 + attempt * 500));
  try {
    raw = await eda.sch_Drc.check(true, false, true);
    break;
  } catch (e) {
    const error = String(e && e.message || e);
    if (!error.includes('doctype(0)') || attempt === 3) return { error };
  }
}
if (!Array.isArray(raw)) return { error: 'Native schematic DRC returned no detailed result' };
const arr = raw;
const counts = { fatalError: 0, error: 0, warn: 0 };
const violations = [];
for (const v of arr) {
  if (typeof v === 'string') {
    counts.error += 1;
    violations.push({ type: 'error', rule: null, net: null, message: v, primitives: [] });
    continue;
  }
  const type = v.type || 'error';
  counts[type] = (counts[type] || 0) + 1;
  violations.push({
    type,
    rule: v.rule || null,
    net: v.net || null,
    primitives: (v.primitives || []).map((p) => ({
      name: p.name || null,
      designator: p.designator || null,
      sheet: p.sheet || null,
      id: p.primitiveId || null
    }))
  });
}
return { passed: counts.fatalError === 0 && counts.error === 0, counts, violations };
`;
}

module.exports = {
  resolveDevices,
  placeInstances,
  schDrc,
  stripEmptyShells,
  normalizeLibraryNameAttrs,
  resizeBoardOutline,
  isValidBBox,
  isValidSymbolGeo,
  isValidGeoCacheEntry,
  normalizeLcscId,
  isValidDeviceUuid,
  buildLibrarySchEntry,
  checkPlacedDeviceIdentity
};

