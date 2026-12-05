"""Zero-Dependency Standalone Interactive HTML BOM & Bring-Up Probe Workbench (`agent-eda ibom`).

Inspired by `openscopeproject/InteractiveHtmlBom` (4.6k★), tailored for EasyEDA Pro `.eprj3` & `.epro2`:
generates a single offline HTML5 file (`0` external CDNs) with:
  - Interactive pan/zoom PCB viewer (Top / Bottom / Both layers);
  -Grouped BOM table with persistent `localStorage` hand-soldering / bring-up checkboxes;
  - Oscilloscope / Multimeter Net & Pin Probe Finder (click any net or component -> highlights all pads, vias & traces);
  - Reverse click-to-probe on the PCB canvas (click any pad/component -> shows RefDes, Pin, Net, Value, LCSC).
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

from .eprj3_parser import ParsedPcb, load_project_docs, parse_pcb_from_docs


def build_ibom_payload(pcb: ParsedPcb) -> dict[str, Any]:
    bx1, by1, bx2, by2 = pcb.board_bbox
    comps_data: list[dict[str, Any]] = []
    bom_groups: dict[str, dict[str, Any]] = {}
    net_summary: dict[str, int] = {}

    for des, comp in sorted(pcb.components.items()):
        pads_out = []
        for p in comp.pads:
            if p.net:
                net_summary[p.net] = net_summary.get(p.net, 0) + 1
            pads_out.append(
                {
                    "n": p.num,
                    "net": p.net,
                    "l": p.layer_id,
                    "x": round(p.x, 1),
                    "y": round(p.y, 1),
                    "w": round(p.width, 1),
                    "h": round(p.height, 1),
                }
            )
        comps_data.append(
            {
                "ref": des,
                "l": comp.layer_id,
                "x": round(comp.x, 1),
                "y": round(comp.y, 1),
                "val": comp.value or comp.mpn,
                "mpn": comp.mpn,
                "lcsc": comp.lcsc,
                "fp": comp.footprint_name,
                "bom": comp.add_into_bom,
                "box": [round(v, 1) for v in comp.bbox],
                "pads": pads_out,
            }
        )
        if comp.add_into_bom and not des.upper().startswith(("TP", "MARK")):
            gkey = f"{comp.value or comp.mpn}|{comp.footprint_name}|{comp.lcsc}"
            grp = bom_groups.setdefault(
                gkey,
                {
                    "val": comp.value or comp.mpn or "-",
                    "fp": comp.footprint_name or "-",
                    "lcsc": comp.lcsc or "-",
                    "mpn": comp.mpn or "-",
                    "refs": [],
                },
            )
            grp["refs"].append(des)

    def _natural_ref_key(r: str) -> tuple[str, int]:
        m = re.match(r"^([A-Za-z]+)(\d+)$", r)
        return (m.group(1), int(m.group(2))) if m else (r, 0)

    bom_rows = []
    for grp in bom_groups.values():
        grp["refs"].sort(key=_natural_ref_key)
        grp["qty"] = len(grp["refs"])
        bom_rows.append(grp)
    bom_rows.sort(key=lambda g: (_natural_ref_key(g["refs"][0])[0], -g["qty"]))

    tracks_out = [
        [round(t.x1, 1), round(t.y1, 1), round(t.x2, 1), round(t.y2, 1), round(t.width, 1), t.layer_id, t.net]
        for t in pcb.tracks
    ]
    vias_out = [[round(v.x, 1), round(v.y, 1), round(v.via_d, 1), v.net] for v in pcb.vias]

    return {
        "title": pcb.title,
        "bbox": [round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)],
        "outline": [[round(px, 1), round(py, 1)] for px, py in pcb.board_outline],
        "cutouts": [[round(c[0], 1), round(c[1], 1), round(c[2], 1), round(c[3], 1)] for c in pcb.cutouts],
        "components": comps_data,
        "bom": bom_rows,
        "tracks": tracks_out,
        "vias": vias_out,
        "nets": [{"net": k, "pins": v} for k, v in sorted(net_summary.items())],
    }


def render_ibom_html(pcb: ParsedPcb) -> str:
    payload = build_ibom_payload(pcb)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    safe_title = html.escape(pcb.title)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Interactive BOM &amp; Probe Map — {safe_title}</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Segoe UI',system-ui,-apple-system,sans-serif;background:#0B1218;color:#E2E8F0;height:100vh;display:flex;flex-direction:column;overflow:hidden}}
header{{height:48px;background:#111C26;border-bottom:1px solid #1E293B;display:flex;align-items:center;justify-content:space-between;padding:0 16px;gap:12px}}
.brand{{font-weight:700;font-size:15px;color:#F8FAFC;display:flex;align-items:center;gap:10px}}
.badge{{font-size:11px;font-family:Consolas,monospace;background:#0F766E;color:#CCFBF1;padding:2px 8px;border-radius:4px}}
.controls{{display:flex;align-items:center;gap:8px}}
button{{background:#1E293B;color:#E2E8F0;border:1px solid #334155;border-radius:5px;padding:5px 10px;font-size:12px;cursor:pointer}}
button:hover{{background:#334155}}
button.active{{background:#0284C7;border-color:#38BDF8;color:#FFF}}
input[type="search"]{{background:#0F172A;border:1px solid #334155;color:#F8FAFC;padding:6px 10px;border-radius:5px;font-size:12px;width:240px}}
main{{flex:1;display:flex;overflow:hidden}}
#sidebar{{width:430px;background:#0F172A;border-right:1px solid #1E293B;display:flex;flex-direction:column}}
.tabs{{display:flex;border-bottom:1px solid #1E293B}}
.tab{{flex:1;padding:9px;text-align:center;font-size:12px;font-weight:600;cursor:pointer;background:#0F172A;color:#94A3B8;border:none;border-radius:0}}
.tab.active{{color:#38BDF8;border-bottom:2px solid #38BDF8;background:#132030}}
.list-wrap{{flex:1;overflow-y:auto}}
table{{width:100%;border-collapse:collapse;font-size:12px}}
th{{position:sticky;top:0;background:#162231;color:#94A3B8;text-align:left;padding:7px 8px;font-weight:600;border-bottom:1px solid #1E293B}}
td{{padding:6px 8px;border-bottom:1px solid #16202E;vertical-align:top;word-break:break-all}}
tr.row-item{{cursor:pointer}}
tr.row-item:hover{{background:#172536}}
tr.row-item.selected{{background:#0C4A6E;color:#FFF}}
tr.row-item.done td{{opacity:0.45;text-decoration:line-through}}
#canvas-wrap{{flex:1;position:relative;background:#080E13;overflow:hidden;cursor:grab}}
#canvas-wrap:active{{cursor:grabbing}}
canvas{{display:block;width:100%;height:100%}}
#hud{{position:absolute;left:14px;bottom:14px;right:14px;background:rgba(15,23,42,0.92);border:1px solid #334155;border-radius:6px;padding:8px 14px;font-family:Consolas,monospace;font-size:12px;color:#38BDF8;display:flex;justify-content:space-between;pointer-events:none}}
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>agent-eda-flow Interactive BOM &amp; Probe Map</span>
    <span class="badge">{safe_title}</span>
  </div>
  <div class="controls">
    <input id="q" type="search" placeholder="Search RefDes (U3, C62), Net (VCC3V8, UART), LCSC..."/>
    <button id="btn-all" class="active" onclick="setLayer(0)">All</button>
    <button id="btn-top" onclick="setLayer(1)">Top (L1)</button>
    <button id="btn-bot" onclick="setLayer(2)">Bottom (L4)</button>
    <button onclick="resetView()">Fit Board</button>
    <button onclick="clearSel()">Clear Highlight</button>
  </div>
</header>
<main>
  <aside id="sidebar">
    <div class="tabs">
      <button id="tab-bom" class="tab active" onclick="switchTab('bom')">BOM &amp; Solder Check</button>
      <button id="tab-net" class="tab" onclick="switchTab('net')">Net / Probe Finder</button>
    </div>
    <div id="pane-bom" class="list-wrap">
      <table>
        <thead><tr><th style="width:32px">Done</th><th style="width:38px">Qty</th><th>RefDes</th><th>Value / Footprint</th><th>LCSC</th></tr></thead>
        <tbody id="bom-body"></tbody>
      </table>
    </div>
    <div id="pane-net" class="list-wrap" style="display:none">
      <table>
        <thead><tr><th>Net Name</th><th style="width:72px">Pad Count</th></tr></thead>
        <tbody id="net-body"></tbody>
      </table>
    </div>
  </aside>
  <section id="canvas-wrap">
    <canvas id="pcb"></canvas>
    <div id="hud">
      <span id="hud-msg">Click any BOM row, Net, or PCB pad to highlight &amp; cross-probe. Scroll to zoom, drag to pan.</span>
      <span id="hud-stat"></span>
    </div>
  </section>
</main>
<script>
const DATA = {data_json};
const STORAGE_KEY = 'agent_eda_ibom_done_' + DATA.title;
let doneMap = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{{}}');
let layerFilter = 0;
let selectedRefs = new Set();
let selectedNet = '';
let cam = {{x:0, y:0, scale:1}};
let dragging = false, lastX = 0, lastY = 0;

const cv = document.getElementById('pcb');
const ctx = cv.getContext('2d');
const compByRef = Object.fromEntries(DATA.components.map(c => [c.ref, c]));

function saveDone() {{ localStorage.setItem(STORAGE_KEY, JSON.stringify(doneMap)); updateStats(); }}
function updateStats() {{
  const total = DATA.bom.length;
  const done = DATA.bom.filter((_, i) => doneMap[i]).length;
  document.getElementById('hud-stat').textContent = `Soldered Groups: ${{done}}/${{total}} | Parts: ${{DATA.components.length}} | Nets: ${{DATA.nets.length}}`;
}}

function switchTab(t) {{
  document.getElementById('tab-bom').classList.toggle('active', t==='bom');
  document.getElementById('tab-net').classList.toggle('active', t==='net');
  document.getElementById('pane-bom').style.display = t==='bom' ? '' : 'none';
  document.getElementById('pane-net').style.display = t==='net' ? '' : 'none';
}}

function setLayer(l) {{
  layerFilter = l;
  document.getElementById('btn-all').classList.toggle('active', l===0);
  document.getElementById('btn-top').classList.toggle('active', l===1);
  document.getElementById('btn-bot').classList.toggle('active', l===2);
  draw();
}}

function clearSel() {{
  selectedRefs.clear(); selectedNet = '';
  document.querySelectorAll('tr.selected').forEach(el => el.classList.remove('selected'));
  document.getElementById('hud-msg').textContent = 'Selection cleared.';
  draw();
}}

function renderTables(filterText='') {{
  const q = filterText.trim().toUpperCase();
  const bb = document.getElementById('bom-body');
  bb.innerHTML = '';
  DATA.bom.forEach((row, idx) => {{
    const hay = (row.refs.join(' ') + ' ' + row.val + ' ' + row.fp + ' ' + row.lcsc).toUpperCase();
    if (q && !hay.includes(q)) return;
    const tr = document.createElement('tr');
    tr.className = 'row-item' + (doneMap[idx] ? ' done' : '');
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.checked = !!doneMap[idx];
    cb.onclick = (e) => {{ e.stopPropagation(); doneMap[idx] = cb.checked; tr.classList.toggle('done', cb.checked); saveDone(); }};
    const td0 = document.createElement('td'); td0.appendChild(cb);
    tr.appendChild(td0);
    tr.insertAdjacentHTML('beforeend', `<td>${{row.qty}}</td><td><b>${{row.refs.join(', ')}}</b></td><td>${{row.val}}<br/><span style="color:#64748B">${{row.fp}}</span></td><td style="font-family:Consolas,monospace;color:#38BDF8">${{row.lcsc}}</td>`);
    tr.onclick = () => {{
      document.querySelectorAll('#bom-body tr.selected').forEach(el => el.classList.remove('selected'));
      tr.classList.add('selected');
      selectedRefs = new Set(row.refs); selectedNet = '';
      document.getElementById('hud-msg').textContent = `Highlighted ${{row.qty}}x ${{row.val}} (${{row.lcsc}}): ${{row.refs.join(', ')}}`;
      draw();
    }};
    bb.appendChild(tr);
  }});

  const nb = document.getElementById('net-body');
  nb.innerHTML = '';
  DATA.nets.forEach(n => {{
    if (q && !n.net.toUpperCase().includes(q)) return;
    const tr = document.createElement('tr');
    tr.className = 'row-item' + (selectedNet === n.net ? ' selected' : '');
    tr.innerHTML = `<td style="font-family:Consolas,monospace">${{n.net}}</td><td>${{n.pins}}</td>`;
    tr.onclick = () => {{
      document.querySelectorAll('#net-body tr.selected').forEach(el => el.classList.remove('selected'));
      tr.classList.add('selected');
      selectedNet = n.net; selectedRefs.clear();
      document.getElementById('hud-msg').textContent = `Probing Net: ${{n.net}} (${{n.pins}} pads)`;
      draw();
    }};
    nb.appendChild(tr);
  }});
}}

function resize() {{
  const wrap = document.getElementById('canvas-wrap');
  cv.width = wrap.clientWidth * devicePixelRatio;
  cv.height = wrap.clientHeight * devicePixelRatio;
  draw();
}}

function resetView() {{
  const wrap = document.getElementById('canvas-wrap');
  const [bx1, by1, bx2, by2] = DATA.bbox;
  const bw = Math.max(200, bx2 - bx1), bh = Math.max(200, by2 - by1);
  cam.scale = Math.min((wrap.clientWidth - 60) / bw, (wrap.clientHeight - 80) / bh);
  cam.x = (wrap.clientWidth - bw * cam.scale) / 2 - bx1 * cam.scale;
  cam.y = (wrap.clientHeight - bh * cam.scale) / 2 + by2 * cam.scale;
  draw();
}}

function wx(x) {{ return (cam.x + x * cam.scale) * devicePixelRatio; }}
function wy(y) {{ return (cam.y - y * cam.scale) * devicePixelRatio; }}

function draw() {{
  ctx.setTransform(1,0,0,1,0,0);
  ctx.fillStyle = '#080E13';
  ctx.fillRect(0, 0, cv.width, cv.height);
  const s = cam.scale * devicePixelRatio;

  // Board outline
  ctx.strokeStyle = '#10B981'; ctx.fillStyle = '#0D211A'; ctx.lineWidth = 2;
  ctx.beginPath();
  if (DATA.outline.length >= 3) {{
    DATA.outline.forEach((pt, i) => i===0 ? ctx.moveTo(wx(pt[0]), wy(pt[1])) : ctx.lineTo(wx(pt[0]), wy(pt[1])));
    ctx.closePath();
  }} else {{
    const [bx1, by1, bx2, by2] = DATA.bbox;
    ctx.rect(wx(bx1), wy(by2), (bx2-bx1)*s, (by2-by1)*s);
  }}
  ctx.fill(); ctx.stroke();

  // Tracks
  DATA.tracks.forEach(t => {{
    const [x1,y1,x2,y2,w,lid,net] = t;
    if (layerFilter && lid !== layerFilter) return;
    const hi = selectedNet && net === selectedNet;
    ctx.strokeStyle = hi ? '#22D3EE' : (lid===1 ? 'rgba(185,28,28,0.48)' : 'rgba(37,99,235,0.48)');
    ctx.lineWidth = Math.max(hi ? 2.4 : 1.0, w * s);
    ctx.lineCap = 'round';
    ctx.beginPath(); ctx.moveTo(wx(x1), wy(y1)); ctx.lineTo(wx(x2), wy(y2)); ctx.stroke();
  }});

  // Components & Pads
  DATA.components.forEach(c => {{
    if (layerFilter && c.l !== layerFilter) return;
    const isSel = selectedRefs.has(c.ref);
    const [cx1, cy1, cx2, cy2] = c.box;
    ctx.strokeStyle = isSel ? '#FACC15' : 'rgba(100,116,139,0.5)';
    ctx.lineWidth = isSel ? 2.5 : 1;
    ctx.strokeRect(wx(cx1), wy(cy2), (cx2-cx1)*s, (cy2-cy1)*s);

    c.pads.forEach(p => {{
      const pHi = isSel || (selectedNet && p.net === selectedNet);
      ctx.fillStyle = pHi ? (selectedNet ? '#22D3EE' : '#FACC15') : (p.l===12 ? '#D97706' : (p.l===1 ? '#DC2626' : '#2563EB'));
      const pw = Math.max(2, p.w * s), ph = Math.max(2, p.h * s);
      ctx.fillRect(wx(p.x) - pw/2, wy(p.y) - ph/2, pw, ph);
    }});

    if ((cx2 - cx1) * s > 18) {{
      ctx.fillStyle = isSel ? '#FEF08A' : '#CBD5E1';
      ctx.font = `${{Math.max(9, Math.min(14, 11 * devicePixelRatio))}}px Consolas, monospace`;
      ctx.textAlign = 'center';
      ctx.fillText(c.ref, wx(c.x), wy(c.y) + 4);
    }}
  }});

  // Vias
  DATA.vias.forEach(v => {{
    const [vx, vy, vd, net] = v;
    const hi = selectedNet && net === selectedNet;
    ctx.fillStyle = hi ? '#22D3EE' : 'rgba(202,138,4,0.75)';
    ctx.beginPath(); ctx.arc(wx(vx), wy(vy), Math.max(1.5, (vd/2)*s), 0, Math.PI*2); ctx.fill();
  }});
}}

cv.addEventListener('wheel', e => {{
  e.preventDefault();
  const rect = cv.getBoundingClientRect();
  const mx = e.clientX - rect.left, my = e.clientY - rect.top;
  const factor = e.deltaY < 0 ? 1.18 : 1/1.18;
  cam.x = mx - (mx - cam.x) * factor;
  cam.y = my - (my - cam.y) * factor;
  cam.scale *= factor;
  draw();
}}, {{passive:false}});

cv.addEventListener('mousedown', e => {{ dragging = true; lastX = e.clientX; lastY = e.clientY; }});
window.addEventListener('mouseup', e => {{
  if (dragging && Math.hypot(e.clientX - lastX, e.clientY - lastY) < 4) {{
    const rect = cv.getBoundingClientRect();
    const bx = (e.clientX - rect.left - cam.x) / cam.scale;
    const by = (cam.y - (e.clientY - rect.top)) / cam.scale;
    for (const c of DATA.components) {{
      if (layerFilter && c.l !== layerFilter) continue;
      for (const p of c.pads) {{
        if (Math.abs(bx - p.x) <= p.w/2 + 6 && Math.abs(by - p.y) <= p.h/2 + 6) {{
          selectedRefs = new Set([c.ref]); selectedNet = p.net || '';
          document.getElementById('hud-msg').textContent = `Probed ${{c.ref}} Pin ${{p.n}} -> Net: ${{p.net || '(unconnected)'}} | Value: ${{c.val}} | LCSC: ${{c.lcsc || '-'}}`;
          draw(); return;
        }}
      }}
      if (bx >= c.box[0] && bx <= c.box[2] && by >= c.box[1] && by <= c.box[3]) {{
        selectedRefs = new Set([c.ref]); selectedNet = '';
        document.getElementById('hud-msg').textContent = `Selected ${{c.ref}} (${{c.val}}) | Footprint: ${{c.fp}} | LCSC: ${{c.lcsc || '-'}}`;
        draw(); return;
      }}
    }}
  }}
  dragging = false;
}});
window.addEventListener('mousemove', e => {{
  if (!dragging) return;
  cam.x += e.clientX - lastX; cam.y += e.clientY - lastY;
  lastX = e.clientX; lastY = e.clientY;
  draw();
}});
document.getElementById('q').addEventListener('input', e => renderTables(e.target.value));
window.addEventListener('resize', resize);
renderTables(); updateStats(); resize(); resetView();
</script>
</body>
</html>
"""


def export_ibom_html(project_path: Path, out_html: Path, pcb_title: str | None = None) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    html_text = render_ibom_html(pcb)
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html_text, encoding="utf-8")
    return {
        "ok": True,
        "pcb_title": pcb.title,
        "components": len(pcb.components),
        "nets": len(pcb.nets),
        "ibom_html": str(out_html.resolve()),
        "size_bytes": out_html.stat().st_size,
    }
