'use strict';
/**
 * passive-3d.js — Official EasyEDA Pro 3D Model bindings for standard SMD passives.
 *
 * All UUIDs, titles, and transform strings are verified verbatim from the
 * official EasyEDA Pro / LCSC system library (`0819f05c4eef4c71ace90d822a990e87`)
 * and commercial open-source `.epro2` reference boards. Zero fabricated IDs.
 *
 * Keeping this table in a dependency-free module lets `eprj3.js`, `entries.js`,
 * `build.js`, `add-symbol.js`, and `add-footprint.js` share one source of truth
 * without circular imports.
 */

const OFFICIAL_SYS_LIB_UUID = '0819f05c4eef4c71ace90d822a990e87';

const STANDARD_PASSIVE_3D_MODELS = Object.freeze({
  C0201: Object.freeze({
    model: `e8033a7cb35143ffb28e3b81b2577ea0|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'C0201_L0.6-W0.3-H0.3',
    transform: '23.622,11.811,0,0,0,0,0,0,0'
  }),
  C0402: Object.freeze({
    model: `36a51122f27c49738f86b3bfa98863e0|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'C0402_L1.0-W0.5-H0.5',
    transform: '39.37,19.685,0,0,0,0,0,0,0'
  }),
  C0603: Object.freeze({
    model: `ac125912035d415993ca9572d50418b1|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'C0603_L1.6-W0.8-H0.8',
    transform: '62.992,31.496,0,0,0,0,0,0,0'
  }),
  C0805: Object.freeze({
    model: '1ba041120af144c991958decab20d241',
    title: 'C0805_L2.0-W1.3-H1.3',
    transform: '78.74,51.181,0,0,0,0,0,0.0005,0'
  }),
  C1206: Object.freeze({
    model: 'e4be705b945545a48e666415e3682bd8',
    title: 'C1206_L3.2-W1.6-H1.3',
    transform: '125.984,62.992,0,0,0,0,0,0,0'
  }),
  L0201: Object.freeze({
    model: `62bef5db133646c7914ab8b9bdc86b60|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'L0201-RD',
    transform: '23.622,11.811,0,0,0,0,0,0,0'
  }),
  L0402: Object.freeze({
    model: 'd8d36575a3234d4790bfa765c88664a7',
    title: 'L0402_L1.0-W0.5-H0.5_BEAD',
    transform: '39.37,19.685,0,0,0,0,0,0.0005,0'
  }),
  L0603: Object.freeze({
    model: `2bc5ec593d464d6ba9807aec0b5673c2|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'L0603_L1.6-W0.8-H0.5_BEAD',
    transform: '62.992,31.496,0,180,0,0,0.094,0.629,0'
  }),
  R0201: Object.freeze({
    model: `0e006ba4c37b4b73b0e85d5d1c6800cb|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'R0201_L0.6-W0.3-H0.3',
    transform: '23.622,11.811,0,0,0,0,0,-0.0005,0'
  }),
  R0402: Object.freeze({
    model: `98c88bc2b9094f218f3a3e30a7012738|${OFFICIAL_SYS_LIB_UUID}`,
    title: 'R0402_L1.0-W0.5-H0.4',
    transform: '39.37,19.685,0,0,0,0,0,0,0'
  }),
  R0603: Object.freeze({
    model: 'fc143cca1e79419f9cd78b61e9279f08',
    title: 'R0603',
    transform: '31.8897,63.7794,0,90,0,0,0,0,0'
  }),
  R0805: Object.freeze({
    model: '37a81e68749a4138bd2dfa6897b24b85',
    title: 'R0805_L2.0-W1.3-H0.6',
    transform: '78.74,51.181,0,0,0,0,0,-0.0005,0'
  }),
  R1206: Object.freeze({
    model: '89a1f13db2384da588040e0b3c55bf66',
    title: 'R1206_L3.2-W1.6-H0.6',
    transform: '125.984,62.992,0,0,0,0,0,0,0'
  })
});

function inferPassivePrefix(refdesOrPart) {
  if (!refdesOrPart) return '';
  const raw = typeof refdesOrPart === 'string'
    ? refdesOrPart
    : (refdesOrPart.id || refdesOrPart.designator || '');
  const s = String(raw).trim().toUpperCase();
  if (s.startsWith('FB') || s.startsWith('L')) return 'L';
  if (s.startsWith('R')) return 'R';
  if (s.startsWith('C')) return 'C';
  return '';
}

/** Map a footprint name (and optional designator/part) to a canonical key such as `C0402`. */
function canonicalPassiveKey(footprintName, refdesOrPart) {
  if (!footprintName) return null;
  const raw = String(footprintName).trim().toUpperCase().replace(/^FP_/, '');
  if (!raw || /LED|DIODE|SMA|SMB|SMC|SOD|SOT|SOP|SOIC|QFN|QFP|BGA|HDR|USB|CONN|TP/.test(raw)) {
    return null;
  }
  if (STANDARD_PASSIVE_3D_MODELS[raw]) return raw;

  const compact = raw.replace(/[-_]/g, '');
  if (STANDARD_PASSIVE_3D_MODELS[compact]) return compact;

  let m = raw.match(/^(RES|CAP|IND|FB|R|C|L)[-_]?(?:SMD[-_]?)?(0201|0402|0603|0805|1206)(?:$|[-_])/);
  if (m) {
    const map = { RES: 'R', CAP: 'C', IND: 'L', FB: 'L', R: 'R', C: 'C', L: 'L' };
    const key = `${map[m[1]]}${m[2]}`;
    return STANDARD_PASSIVE_3D_MODELS[key] ? key : null;
  }
  m = raw.match(/^(0201|0402|0603|0805|1206)$/);
  if (m) {
    const pref = inferPassivePrefix(refdesOrPart);
    if (!pref) return null;
    const key = `${pref}${m[1]}`;
    return STANDARD_PASSIVE_3D_MODELS[key] ? key : null;
  }
  return null;
}

/** Look up the verified official 3D Model binding for a standard passive footprint. */
function resolvePassive3dModel(footprintName, refdesOrPart) {
  const key = canonicalPassiveKey(footprintName, refdesOrPart);
  return key ? STANDARD_PASSIVE_3D_MODELS[key] : null;
}

/** Populate missing `3D Model` / `3D Model Title` / `3D Model Transform` fields in-place. */
function applyPassive3dAttributes(attrs, footprintName, refdesOrPart) {
  const target = attrs || {};
  if (target['3D Model'] && String(target['3D Model']).trim()) return target;
  const hit = resolvePassive3dModel(footprintName, refdesOrPart);
  if (!hit) return target;
  target['3D Model'] = hit.model;
  if (!target['3D Model Title'] || !String(target['3D Model Title']).trim()) {
    target['3D Model Title'] = hit.title;
  }
  if (!target['3D Model Transform'] || !String(target['3D Model Transform']).trim()) {
    target['3D Model Transform'] = hit.transform;
  }
  return target;
}

module.exports = {
  OFFICIAL_SYS_LIB_UUID,
  STANDARD_PASSIVE_3D_MODELS,
  canonicalPassiveKey,
  resolvePassive3dModel,
  applyPassive3dAttributes
};
