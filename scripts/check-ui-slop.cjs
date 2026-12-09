#!/usr/bin/env node
/**
 * Zero-dependency Anti-UI-Slop gate for static showcase pages and frontend assets.
 * Usage:
 *   node scripts/check-ui-slop.cjs [--offline-strict] [targetDirOrFile...]
 */
'use strict';

const fs = require('fs');
const path = require('path');

const CWD = process.cwd();
const args = process.argv.slice(2);
const OFFLINE_STRICT = args.includes('--offline-strict');
const cliTargets = args.filter((a) => !a.startsWith('--'));
const DEFAULT_TARGETS = ['docs'];
const IGNORE_DIRS = new Set(['node_modules', '.git', '.venv', 'out', 'fab', 'shots']);
const SCAN_EXTS = new Set(['.html', '.css', '.js']);

const BASE_RULES = [
  {
    regex: /实时已连通|系统已连通|接口已连通|API\s*已连通|●\s*LIVE\b|\bLIVE\s*CONNECTED\b/gi,
    reason: 'Prohibited self-proving LIVE/connected status badge.',
  },
  {
    regex: /数智化赋能|Next-Gen\s+AI|AI-Powered\s+Revolution|革命性突破|颠覆性/gi,
    reason: 'Prohibited AI hype buzzword.',
  },
  {
    regex: /Powered\s+by\s+(Vue|React|Next\.js|Tailwind|Bootstrap|Antigravity)/gi,
    reason: 'Prohibited Powered-by stack footer.',
  },
  {
    regex: /\bDEMO-[A-Z0-9-]+\b|\bMOCK-[A-Z0-9-]+\b/g,
    reason: 'Prohibited hardcoded DEMO/MOCK placeholder identifier.',
  },
  {
    regex: /border-left\s*:\s*[3-9]px\s+solid/gi,
    reason: 'Prohibited thick border-left on rounded cards (use uniform 1px border).',
  },
  {
    regex: /linear-gradient\([^)]*(#7c3aed|#8b5cf6|#6366f1|#a855f7)/gi,
    reason: 'Prohibited generic purple-blue AI gradient.',
  },
];

const OFFLINE_RULES = [
  {
    regex: /https?:\/\/(fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|at\.alicdn\.com)/gi,
    reason: '[--offline-strict] Prohibited external font/icon/JS CDN URL.',
  },
];

function collectFiles(targetPath, out = []) {
  if (!fs.existsSync(targetPath)) return out;
  const st = fs.statSync(targetPath);
  if (st.isFile()) {
    if (SCAN_EXTS.has(path.extname(targetPath).toLowerCase())) {
      out.push(targetPath);
    }
    return out;
  }
  for (const entry of fs.readdirSync(targetPath, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (IGNORE_DIRS.has(entry.name)) continue;
      // Exclude generated ibom.html from custom template checks if scanning docs root?
      // Wait: ibom.html is also self-contained offline, so scanning it under offline-strict verifies zero CDNs too!
      collectFiles(path.join(targetPath, entry.name), out);
    } else {
      collectFiles(path.join(targetPath, entry.name), out);
    }
  }
  return out;
}

function main() {
  const targets = cliTargets.length > 0 ? cliTargets : DEFAULT_TARGETS;
  const files = [];
  for (const t of targets) {
    collectFiles(path.resolve(CWD, t), files);
  }
  if (files.length === 0) {
    console.warn('[Anti-UI-Slop Gate WARN] No scannable .html/.css/.js files found.');
    process.exit(0);
  }
  const rules = OFFLINE_STRICT ? [...BASE_RULES, ...OFFLINE_RULES] : BASE_RULES;
  const hits = [];
  for (const file of files) {
    const raw = fs.readFileSync(file, 'utf8');
    const lines = raw.split(/\r?\n/);
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      for (const rule of rules) {
        rule.regex.lastIndex = 0;
        const m = line.match(rule.regex);
        if (m) {
          hits.push({
            file: path.relative(CWD, file),
            line: i + 1,
            matched: m[0],
            reason: rule.reason,
          });
        }
      }
    }
  }
  if (hits.length > 0) {
    console.error(`[Anti-UI-Slop Gate FAILED] ${hits.length} violation(s):`);
    for (const h of hits) {
      console.error(`  - ${h.file}:${h.line} [${h.matched}] -> ${h.reason}`);
    }
    process.exit(1);
  }
  const mode = OFFLINE_STRICT ? 'offline-strict' : 'standard';
  console.log(`[Anti-UI-Slop Gate PASSED] (${mode}) Checked ${files.length} file(s), 0 violations.`);
}

main();
