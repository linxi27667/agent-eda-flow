"""Universal Specctra `.dsn` Exporter, `.ses` Session Importer & Headless Freerouting Runner (`v0.4.0`).

Bridges EasyEDA Pro `.eprj3` folders and `.epro2` archives cleanly with the global open-source
autorouter ecosystem (`freerouting/freerouting`, `easyeda/eext-freerouting-intergration`,
and Rust `parisxmas/fastroute`) while enforcing our 4-layer EMC safety guardrails:
  1. 4-layer inner planes (`L2_GND`, `L3_PWR`) are excluded from signal routing (`0` inner-plane cuts);
  2. Net-class widths (`8 mil` signal, `13.5 mil` `50Ω` RF, `24 mil` `24V/3.8V`, `55 mil` `220VAC`) and
     `>= 105 mil` HV clearance (`IEC 60664-1`) are baked directly into the `.dsn` rules;
  3. Only JLCPCB-free `24.2 / 12.1 mil` and `28.0 / 14.0 mil` vias are exposed (`0` paid microvias);
  4. `.ses` importer rejects any illegal inner-layer segments and writes V4 `LINE` + `VIA` records
     directly into `.eprj3` / `.epro2`.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .env_paths import detect_external_autorouters
from .eprj3_parser import ParsedPcb, load_project_docs, parse_pcb_from_docs
from .pcb_audit import RF_NET_RE, is_hv_net_name
from .pcb_writer import PcbPatch, TrackSpec, ViaSpec, write_pcb_patch

PLANE_NET_SET = {
    "GND",
    "AGND",
    "PGND",
    "DGND",
    "VDD3V3",
    "VCC3V3",
    "VDD3V3_ETH",
    "VCC5V",
    "VDD5V",
    "VBUS",
    "VDD24V",
    "VDD24V_IN",
    "VDD24V_SENSED",
    "VPP24V",
    "VIN_24V",
    "VCC3V8",
}


def is_board_plane_net(net: str) -> bool:
    """Return True if `net` is a board-wide ground or primary supply rail served by 4-layer `L2_GND / L3_PWR` planes."""
    u = (net or "").strip().upper()
    return u in PLANE_NET_SET
LAYER_ID_TO_DSN = {1: "TopLayer", 15: "Inner1", 16: "Inner2", 2: "BottomLayer"}
DSN_TO_LAYER_ID = {v: k for k, v in LAYER_ID_TO_DSN.items()}


def _q(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _fmt(v: float) -> str:
    s = f"{float(v):.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _sexpr_dump(node: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if not isinstance(node, list):
        return str(node)
    if not node:
        return "()"
    if all(not isinstance(x, list) for x in node) and sum(len(str(x)) for x in node) <= 95:
        return pad + "(" + " ".join(str(x) for x in node) + ")"
    head = str(node[0])
    inline_atoms: list[str] = [head]
    idx = 1
    while idx < len(node) and not isinstance(node[idx], list):
        inline_atoms.append(str(node[idx]))
        idx += 1
    lines = [pad + "(" + " ".join(inline_atoms)]
    for sub in node[idx:]:
        lines.append(_sexpr_dump(sub, indent + 1))
    lines[-1] += ")"
    return "\n".join(lines)


def _tokenize_sexpr(text: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "()":
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            tokens.append("".join(buf))
            i = j + 1
            continue
        j = i
        while j < n and (not text[j].isspace()) and text[j] not in '()"':
            j += 1
        tokens.append(text[i:j])
        i = j
    return tokens


def parse_sexpr(text: str) -> list[Any]:
    tokens = _tokenize_sexpr(text)
    stack: list[list[Any]] = [[]]
    for tok in tokens:
        if tok == "(":
            new_list: list[Any] = []
            stack[-1].append(new_list)
            stack.append(new_list)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok)
    return stack[0]


if TYPE_CHECKING:
    from .board_plan import BoardPlan


def export_pcb_to_dsn(
    pcb: ParsedPcb,
    dsn_out: Path,
    *,
    skip_plane_nets_on_4layer: bool = True,
    boundary_inset_mil: float = 25.0,
    default_clearance_mil: float = 10.5,
    board_plan: BoardPlan | None = None,
) -> dict[str, Any]:
    """Export `ParsedPcb` to a Specctra `.dsn` file with 4-layer outer-only signal lock & net classes."""
    copper_ids = sorted(lid for lid in pcb.layers if lid in LAYER_ID_TO_DSN) or [1, 2]
    is_4layer = len(copper_ids) >= 4
    bx1, by1, bx2, by2 = pcb.board_bbox
    fab = board_plan.fabrication if board_plan else None
    default_width = fab.min_track_mil if fab else 8.0
    net_rules = {rule.name: rule for rule in board_plan.nets} if board_plan else {}
    sig_via, pwr_via = "via_sig_24_12", "via_pwr_28_14"
    sig_outer, pwr_outer = 24.2, 28.0
    if fab:
        default_clearance_mil = fab.copper_clearance_mil
        sig_hole, pwr_hole = max(12.1, fab.min_drill_mil), max(14.0, fab.min_drill_mil)
        sig_outer = max(24.2, sig_hole + 2 * fab.min_annular_ring_mil)
        pwr_outer = max(28.0, pwr_hole + 2 * fab.min_annular_ring_mil)
        sig_via = f"via_mil_{sig_outer}_{sig_hole}".replace(".", "p")
        pwr_via = f"via_mil_{pwr_outer}_{pwr_hole}".replace(".", "p")
        boundary_inset_mil = fab.edge_clearance_mil
    if min(bx2 - bx1, by2 - by1) <= 2 * boundary_inset_mil:
        raise ValueError("Board edge clearance leaves no routing area")

    structure: list[Any] = ["structure"]
    for lid in copper_ids:
        lname = LAYER_ID_TO_DSN[lid]
        # Mark Inner1/Inner2 as 'jumper'/'power' or forbid routing via class use_layer
        ltype = "power" if (is_4layer and lid in {15, 16}) else "signal"
        direction = "horizontal" if lid == 1 else ("vertical" if lid == 2 else "off")
        structure.append(["layer", lname, ["type", ltype], ["property", ["direction", direction]]])

    b_coords = [
        _fmt(bx1 + boundary_inset_mil),
        _fmt(by1 + boundary_inset_mil),
        _fmt(bx2 - boundary_inset_mil),
        _fmt(by1 + boundary_inset_mil),
        _fmt(bx2 - boundary_inset_mil),
        _fmt(by2 - boundary_inset_mil),
        _fmt(bx1 + boundary_inset_mil),
        _fmt(by2 - boundary_inset_mil),
        _fmt(bx1 + boundary_inset_mil),
        _fmt(by1 + boundary_inset_mil),
    ]
    structure.extend(
        [
            ["boundary", ["path", "pcb", "0", *b_coords]],
            ["via", sig_via, pwr_via],
            [
                "rule",
                ["width", _fmt(default_width)],
                ["clearance", _fmt(default_clearance_mil)],
                ["clearance", _fmt(default_clearance_mil), ["type", "default_smd"]],
                ["clearance", _fmt(default_clearance_mil), ["type", "smd_smd"]],
                ["clearance", _fmt(max(default_clearance_mil, 8.0)), ["type", "smd_via"]],
                ["clearance", _fmt(default_clearance_mil), ["type", "via_via"]],
            ],
        ]
    )

    # Board cutouts + Keepout regions
    for idx, (cx1, cy1, cx2, cy2) in enumerate(pcb.cutouts):
        kpts = [
            _fmt(cx1 - 12), _fmt(cy1 - 12),
            _fmt(cx2 + 12), _fmt(cy1 - 12),
            _fmt(cx2 + 12), _fmt(cy2 + 12),
            _fmt(cx1 - 12), _fmt(cy2 + 12),
            _fmt(cx1 - 12), _fmt(cy1 - 12),
        ]
        for lid in (1, 2):
            structure.append(["keepout", f"cutout_{idx}_{lid}", ["polygon", LAYER_ID_TO_DSN[lid], "0", *kpts]])

    for idx, reg in enumerate(pcb.regions):
        if reg.layer_id not in {1, 2} or not reg.polygon:
            continue
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rpts: list[str] = []
            for px, py in reg.polygon:
                rpts.extend([_fmt(px), _fmt(py)])
            rpts.extend([_fmt(reg.polygon[0][0]), _fmt(reg.polygon[0][1])])
            structure.append(["keepout", f"reg_{idx}", ["polygon", LAYER_ID_TO_DSN[reg.layer_id], "0", *rpts]])

    # Flatten board into single `board` image with exact world-transformed padstacks (zero rotation ambiguity!)
    image: list[Any] = ["image", "board"]
    library: list[Any] = [
        "library",
        image,
        [
            "padstack",
            sig_via,
            *(["shape", ["circle", LAYER_ID_TO_DSN[lid], _fmt(sig_outer)]] for lid in copper_ids),
            ["attach", "off"],
        ],
        [
            "padstack",
            pwr_via,
            *(["shape", ["circle", LAYER_ID_TO_DSN[lid], _fmt(pwr_outer)]] for lid in copper_ids),
            ["attach", "off"],
        ],
    ]

    nets_pins: dict[str, list[str]] = {}
    pad_idx = 0
    for _des, comp in sorted(pcb.components.items()):
        for p in comp.pads:
            pname = f"pad_{pad_idx}"
            pad_idx += 1
            hw, hh = p.width / 2.0, p.height / 2.0
            rect_pts = [_fmt(-hw), _fmt(-hh), _fmt(hw), _fmt(-hh), _fmt(hw), _fmt(hh), _fmt(-hw), _fmt(hh), _fmt(-hw), _fmt(-hh)]
            p_layers = [1, 2] if p.layer_id == 12 else ([p.layer_id] if p.layer_id in {1, 2} else [1])
            pstack: list[Any] = ["padstack", pname]
            for pl in p_layers:
                pstack.append(["shape", ["polygon", LAYER_ID_TO_DSN[pl], "0", *rect_pts]])
            pstack.append(["attach", "off"])
            library.append(pstack)
            image.append(["pin", pname, pname, _fmt(p.x), _fmt(p.y)])
            if p.net:
                if is_4layer and skip_plane_nets_on_4layer and p.net.upper() in PLANE_NET_SET:
                    continue
                nets_pins.setdefault(p.net, []).append(f"board-{pname}")

    network: list[Any] = ["network"]
    default_nets: list[str] = []
    explicit_nets = []
    rf_nets: list[str] = []
    pwr_nets: list[str] = []
    hv_nets: list[str] = []

    for net_name, pin_refs in sorted(nets_pins.items()):
        if len(pin_refs) < 2:
            continue
        qnet = _q(net_name)
        network.append(["net", qnet, ["pins", *pin_refs]])
        if net_name in net_rules:
            explicit_nets.append((net_name, qnet))
        elif is_hv_net_name(net_name):
            hv_nets.append(qnet)
        elif RF_NET_RE.search(net_name):
            rf_nets.append(qnet)
        elif re.search(r"(24V|3V8|5V|3V3|GND)", net_name, re.IGNORECASE):
            pwr_nets.append(qnet)
        else:
            default_nets.append(qnet)

    def _make_class(cname: str, members: list[str], width: str, clr: str,
                    via_name: str, layers: tuple[int, ...] = (1, 2)) -> list[Any]:
        return [
            "class",
            cname,
            *members,
            ["circuit", ["use_layer", *(LAYER_ID_TO_DSN[lid] for lid in layers)], ["use_via", via_name]],
            ["rule", ["width", width], ["clearance", clr]],
        ]

    for i, (name, qname) in enumerate(explicit_nets):
        rule = net_rules[name]
        hv = is_hv_net_name(name)
        rf = bool(RF_NET_RE.search(name))
        required_width = 55.0 if hv else 13.5 if rf else default_width
        required_clearance = 105.0 if hv else 12.0 if rf else default_clearance_mil
        network.append(_make_class(
            f"planned_{i}", [qname], _fmt(max(default_width, required_width, rule.min_width_mil)),
            _fmt(max(default_clearance_mil, required_clearance)), pwr_via if hv else sig_via, rule.layers,
        ))
    if default_nets:
        network.append(_make_class("sig_default", default_nets, _fmt(default_width), _fmt(default_clearance_mil), sig_via))
    if rf_nets:
        network.append(_make_class("rf_50ohm", rf_nets, _fmt(max(13.5, default_width)), _fmt(max(12.0, default_clearance_mil)), sig_via))
    if pwr_nets:
        power_width = max(default_width, 12.0) if fab else 24.0
        network.append(_make_class("pwr_trunks", pwr_nets, _fmt(power_width), _fmt(default_clearance_mil), pwr_via))
    if hv_nets:
        network.append(_make_class("hv_220vac", hv_nets, _fmt(max(55.0, default_width)), _fmt(max(105.0, default_clearance_mil)), pwr_via))

    # Preserve ONLY explicitly locked tracks (e.g. P7.0 critical EMC/diff/RF trunks) as pre-wired wiring block
    wiring: list[Any] = ["wiring"]
    for t in pcb.tracks:
        if t.locked and t.layer_id in LAYER_ID_TO_DSN and t.net:
            wiring.append(
                [
                    "wire",
                    ["path", LAYER_ID_TO_DSN[t.layer_id], _fmt(t.width), _fmt(t.x1), _fmt(t.y1), _fmt(t.x2), _fmt(t.y2)],
                    ["net", _q(t.net)],
                    ["type", "protect"],
                ]
            )

    root = [
        "pcb",
        _q(pcb.title),
        ["parser", ["string_quote", '"'], ["space_in_quoted_tokens", "on"], ["host_cad", "agent-eda-flow"], ["host_version", "0.4.0"]],
        ["resolution", "mil", "1000"],
        ["unit", "mil"],
        structure,
        ["placement", ["component", "board", ["place", "board", "0", "0", "front", "0"]]],
        library,
        network,
        wiring,
    ]

    dsn_out.parent.mkdir(parents=True, exist_ok=True)
    dsn_out.write_text(_sexpr_dump(root) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "dsn_path": str(dsn_out.resolve()),
        "routable_nets": sum(1 for v in nets_pins.values() if len(v) >= 2),
        "pads_exported": pad_idx,
        "four_layer_outer_only": is_4layer,
    }


def parse_ses_routes(ses_path: Path, *, forbid_inner_layers: bool = True) -> dict[str, Any]:
    """Parse a Specctra `.ses` session file into validated `TrackSpec` and `ViaSpec` lists (in `mil`)."""
    trees = parse_sexpr(ses_path.read_text(encoding="utf-8", errors="replace"))
    if not trees:
        raise ValueError(f"Empty or invalid Specctra .ses file: {ses_path}")

    root = trees[0]
    res_div = 1000.0  # default `(resolution mil 1000)` -> coordinates in 1/1000 mil

    tracks: list[TrackSpec] = []
    vias: list[ViaSpec] = []
    rejected_inner = 0

    def _walk(node: Any) -> None:
        nonlocal res_div, rejected_inner
        if not isinstance(node, list) or not node:
            return
        tag = str(node[0])
        if tag == "resolution" and len(node) >= 3:
            unit = str(node[1]).lower()
            scale = float(node[2])
            if unit == "mil":
                res_div = scale
            elif unit == "mm":
                res_div = scale / 39.3700787
            elif unit == "um":
                res_div = scale * 25.4
            return

        if tag == "net" and len(node) >= 2:
            net_name = str(node[1])
            for sub in node[2:]:
                if not isinstance(sub, list) or not sub:
                    continue
                stag = str(sub[0])
                if stag == "wire":
                    for wsub in sub[1:]:
                        if isinstance(wsub, list) and wsub and str(wsub[0]) == "path" and len(wsub) >= 7:
                            lname = str(wsub[1])
                            lid = DSN_TO_LAYER_ID.get(lname, 1)
                            if forbid_inner_layers and lid in {15, 16}:
                                rejected_inner += 1
                                continue
                            width = float(wsub[2]) / res_div
                            if not width > 0.0:
                                raise ValueError(f"Invalid SES track width on {net_name}: {width}")
                            coords = [float(c) / res_div for c in wsub[3:] if not isinstance(c, list)]
                            pts = [(coords[k], coords[k + 1]) for k in range(0, len(coords) - 1, 2)]
                            for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                                if abs(x2 - x1) > 1e-3 or abs(y2 - y1) > 1e-3:
                                    tracks.append(TrackSpec(net=net_name, layer_id=lid, x1=x1, y1=y1, x2=x2, y2=y2, width=width))
                elif stag == "via" and len(sub) >= 4:
                    vname = str(sub[1])
                    vx = float(sub[2]) / res_div
                    vy = float(sub[3]) / res_div
                    if vname.startswith("via_mil_"):
                        _, _, outer, drill = vname.split("_")
                        vd, hd = (float(item.replace("p", ".")) for item in (outer, drill))
                        if not vd > hd > 0.0:
                            raise ValueError(f"Invalid SES via diameter: {vname}")
                    else:
                        vd, hd = (28.0, 14.0) if "28" in vname else (24.2, 12.1)
                    vias.append(ViaSpec(net=net_name, x=vx, y=vy, via_d=vd, hole_d=hd))
            return

        for child in node[1:]:
            _walk(child)

    _walk(root)
    return {
        "tracks": tracks,
        "vias": vias,
        "tracks_count": len(tracks),
        "vias_count": len(vias),
        "rejected_inner_segments": rejected_inner,
    }


def import_ses_to_project(
    project_path: Path,
    ses_path: Path,
    *,
    out_path: Path | None = None,
    replace_unlocked_copper: bool = True,
) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    is_4layer = sum(1 for lid in pcb.layers if lid in {1, 2, 15, 16}) >= 4
    parsed = parse_ses_routes(ses_path, forbid_inner_layers=is_4layer)
    patch = PcbPatch(
        clear_existing_tracks=replace_unlocked_copper,
        clear_existing_vias=replace_unlocked_copper,
        tracks=parsed["tracks"],
        vias=parsed["vias"],
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": True,
        "written_path": str(written),
        "tracks_imported": parsed["tracks_count"],
        "vias_imported": parsed["vias_count"],
        "rejected_inner_segments": parsed["rejected_inner_segments"],
    }


def run_freerouting_headless(
    dsn_path: Path,
    ses_path: Path,
    *,
    freerouting_jar: Path | None = None,
    java_bin: Path | None = None,
    max_passes: int = 12,
    timeout_s: int = 600,
) -> dict[str, Any]:
    """Invoke headless `Freerouting` JAR or `fastroute` CLI on a `.dsn` file to produce `.ses`."""
    ar = detect_external_autorouters()
    if ar.fastroute_bin and freerouting_jar is None:
        try:
            proc = subprocess.run(
                [str(ar.fastroute_bin), str(dsn_path), "-o", str(ses_path)],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "engine": "fastroute", "returncode": -1, "error": f"timeout_after_{timeout_s}s", "stderr": ""}
        return {"ok": proc.returncode == 0 and ses_path.is_file(), "engine": "fastroute", "returncode": proc.returncode, "stderr": proc.stderr[-500:]}

    jbin = java_bin or ar.java_bin
    fjar = freerouting_jar or ar.freerouting_jar
    if not jbin or not fjar:
        raise FileNotFoundError(
            "Headless Freerouting requires Java + freerouting.jar (or fastroute). "
            "Use `--engine builtin` (zero-dependency 45-deg A*) or pass `--freerouting-jar <path>`."
        )

    ses_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(jbin),
        "-jar",
        str(fjar),
        "-de",
        str(dsn_path),
        "-do",
        str(ses_path),
        "--gui.enabled=false",
        f"--router.autorouter.max_passes={max_passes}",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "engine": "freerouting",
            "returncode": -1,
            "ses_path": str(ses_path),
            "error": f"timeout_after_{timeout_s}s",
            "stderr": f"Freerouting exceeded timeout ({timeout_s}s) on {dsn_path.name}.",
        }
    runtime_error = ""
    if "UnsupportedClassVersionError" in proc.stderr:
        runtime_error = "The selected Java runtime cannot run this Freerouting JAR. Match the JAR class-file version to the installed JRE."
    return {
        "ok": proc.returncode == 0 and ses_path.is_file(),
        "error": runtime_error,
        "engine": "freerouting",
        "returncode": proc.returncode,
        "ses_path": str(ses_path),
        "stderr": proc.stderr[-500:],
    }
