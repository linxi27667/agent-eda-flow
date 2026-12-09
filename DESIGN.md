# DESIGN.md — `agent-eda-flow` Hardware Monograph Showcase Contract

> Visual & UI Discipline Contract for `agent-eda-flow` generated GitHub Pages showcases (`docs/index.html`).

## 1. Design Direction

**Swiss Hardware Technical Monograph** — archival drafting-paper editorial clarity inspired by Braun / Dieter Rams hardware spec sheets, Teenage Engineering documentation, and Linear technical precision. Every number, trace, and artifact link earns its space as verifiable engineering evidence.

## 2. Color & Surface Tokens

- **Page Canvas (Archival Paper)**: `#F6F5F0`
- **Primary Sheet / Card**: `#FFFFFF`
- **Secondary Surface / Table Header**: `#EFECE4` and `#F9F8F4`
- **Hairline Structural Borders**: `1px solid #DFDDD4` (controls: `4px` radius, panels: `6px` radius)
- **Isolated CAD Inspection Stage (ONLY inside the PCB/Schematic viewport bezel)**: matte optical bench `#121519` with subtle reticle grid `rgba(255, 255, 255, 0.035)`
- **Ink Hierarchy**:
  - Primary Ink: `#141517`
  - Body Ink: `#3C4047`
  - Muted Caption / Meta: `#666B75`
- **Disciplined 2-Accent Hardware Palette**:
  - **Primary Accent (JLC Solder-Mask Deep Emerald)**: `#0E6B47` (`#EAF5EF` subtle pass tint + uniform `1px solid #B7DEC9`)
  - **Secondary Accent (ENIG Technical Copper)**: `#9A5B13`
  - **Before-Fix Delta Ink Only**: Muted Crimson `#B42318` (soft tint `#FEF2F2` + uniform `1px solid #FECACA`)

## 3. Typography (Zero-CDN Offline Stack)

- **Sans**: `"Microsoft YaHei UI", "PingFang SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif` (`-webkit-font-smoothing: auto`)
- **Monospace**: `ui-monospace, "Cascadia Mono", Consolas, "SFMono-Regular", monospace`
- **Numeric Discipline**: `font-variant-numeric: tabular-nums` on every spec plate, DRC counter, file size ledger, and benchmark cell.
- **Legibility Floor**: Body text `>= 14px`, metadata/captions `>= 12px`.

## 4. Six Anti-UI-Slop Hard Rules

1. **Zero Self-Proving Badges or AI Fluff**: No `LIVE` / `已连通` green dots, no buzzwords (`Next-Gen`, `AI-Powered`, `数智化赋能`), no emoji headings, no `Powered by` footers.
2. **Zero Generic Dark Neon / Glassmorphism**: No Tailwind `#0F172A` neon hero blocks, no purple-blue gradients, no backdrop blur glassmorphism, no glow shadows, no nested card-in-card shells, no rainbow badge clusters.
3. **Zero Crescent Hooks (`border-left` on Rounded Cards)**: All callout panels and alert notes must use uniform `1px` borders around all four sides.
4. **Zero External CDNs**: All styling, interactivity, 4-layer PCB vector data, stackup diagrams, and fonts work 100% offline with zero external `<script>`/`<link>`/`@import` URLs.
5. **No Clipped Controls & Responsive Collapse**: All horizontal tabs, layer toggles, and pills must declare `min-width: 0; flex-shrink: 0; white-space: nowrap;` and cleanly adapt at `390×844` mobile without horizontal page overflow.
6. **Honest Telemetry & Explicit Unverified Slots**: All displayed counts match real parsed `.eprj3` + `SIGNOFF_SUMMARY.md` + `evals/results/*.json`; unrun vendor APIs show `待实测 / Pending`, and unrecorded video slots show real PCB preview without fake play-button overlays.
