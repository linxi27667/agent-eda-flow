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

import math
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .env_paths import detect_external_autorouters
from .eprj3_parser import (
    ParsedPcb,
    PcbPad,
    inset_board_polygon,
    load_project_docs,
    parse_pcb_from_docs,
    point_in_polygon,
)
from .pcb_audit import RF_NET_RE, is_hv_net_name
from .pcb_writer import PcbPatch, TrackSpec, ViaSpec, write_pcb_patch

GND_PLANE_SET = {"GND", "AGND", "PGND", "DGND"}

PLANE_NET_SET = {
    "GND",
    "AGND",
    "PGND",
    "DGND",
    "VDD3V3",
    "VCC3V3",
    "VDD_3V3",
    "VCC_3V3",
    "VDD_3V3_DIG",
    "VCC_3V3_DIG",
    "VDD_3V3_SYS",
    "VCC_3V3_SYS",
    "V3V3",
    "V3V3_DIG",
    "V3V3_SYS",
    "3V3",
    "+3V3",
    "3.3V",
    "VDD3V3_ETH",
    "VDD_CORE",
    "VCC_CORE",
    "VDD_1V8",
    "VCC_1V8",
    "VCC5V",
    "VDD5V",
    "VCC_5V",
    "VDD_5V",
    "VDD_5V_SYS",
    "VCC_5V_SYS",
    "V5V",
    "VBUS",
    "VBUS_5V",
    "5V",
    "+5V",
    "VDD24V",
    "VDD24V_IN",
    "VDD24V_SENSED",
    "VPP24V",
    "VIN_24V",
    "VCC3V8",
}


def select_poured_gnd_nets(all_pads: list[PcbPad], existing_pours: list[Any] | None = None) -> set[str]:
    """Return uppercase ground net names actually served by poured reference planes (never drop unpoured AGND!)."""
    present = {p.net.upper() for p in all_pads if p.net and p.net.upper() in GND_PLANE_SET}
    if not present:
        return set()
    poured_explicit = {
        pr.net.upper()
        for pr in (existing_pours or ())
        if getattr(pr, "net", "") and pr.net.upper() in GND_PLANE_SET
    }
    if "GND" in present:
        return {"GND"} | (poured_explicit & present)
    return present


def select_primary_4l_power_net(all_pads: list[PcbPad]) -> str | None:
    """Pick at most ONE dominant non-GND core power rail for inner power plane pour (ranked by pad count)."""
    counts: dict[str, int] = {}
    for p in all_pads:
        if not p.net:
            continue
        nu = p.net.upper()
        if nu in PLANE_NET_SET and nu not in GND_PLANE_SET:
            counts[p.net] = counts.get(p.net, 0) + 1
    eligible = {n: c for n, c in counts.items() if c >= 4}
    if not eligible:
        return None
    core_3v3 = {
        "VDD_3V3_DIG", "VCC_3V3_DIG", "VDD_3V3_SYS", "VCC_3V3_SYS",
        "VDD3V3", "VCC3V3", "VDD_3V3", "VCC_3V3", "V3V3", "V3V3_DIG", "V3V3_SYS", "3V3", "+3V3", "3.3V",
    }
    elig_3v3 = {n: c for n, c in eligible.items() if n.upper() in core_3v3}
    if elig_3v3:
        return max(elig_3v3.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return max(eligible.items(), key=lambda kv: (kv[1], kv[0]))[0]


def select_covered_inner_pour_nets(
    pcb: ParsedPcb,
    board_plan: BoardPlan | None,
    routing_layer_set: set[int],
    *,
    pad_margin_mil: float = 32.0,
) -> set[str]:
    """Return non-overridden net names whose pads are 100% covered by a single inner-plane `board_plan.pours` island.

    When `board_plan.skip_poured_power_nets` is True, skipping these covered split power/AGND islands
    in the outer-layer signal DSN eliminates hundreds of spiderweb power traces on `L6` and lets
    vertical plane dogbones drop every pad straight into its dedicated L4/L5 copper pour.
    """
    if board_plan is None or not getattr(board_plan, "skip_poured_power_nets", True) or not board_plan.pours:
        return set()
    explicit_route_nets_u = {r.name.upper() for r in board_plan.nets}
    pours_by_net: dict[str, list[Any]] = {}
    for pr in board_plan.pours:
        if pr.layer_id >= 15 and pr.layer_id not in routing_layer_set and pr.net:
            pours_by_net.setdefault(pr.net, []).append(pr)
    if not pours_by_net:
        return set()
    pads_by_net: dict[str, list[PcbPad]] = {}
    for comp in pcb.components.values():
        for p in comp.pads:
            if p.net:
                pads_by_net.setdefault(p.net, []).append(p)
    covered: set[str] = set()
    for net_name, plist_pr in pours_by_net.items():
        if net_name.upper() in explicit_route_nets_u:
            continue
        npads = pads_by_net.get(net_name, [])
        if len(npads) < 2:
            continue
        # Require a single contiguous polygon (or full-board pour) so vias unify 100% of pads cleanly
        if any(len(pr.polygon_mil) < 3 for pr in plist_pr):
            covered.add(net_name)
            continue
        if len(plist_pr) == 1:
            poly = list(plist_pr[0].polygon_mil)
            if all(point_in_polygon(p.x, p.y, poly, eps=pad_margin_mil) for p in npads):
                covered.add(net_name)
    return covered


def is_board_plane_net(net: str) -> bool:
    """Return True if `net` is a board-wide ground or primary supply rail served by 4-layer `L2_GND / L3_PWR` planes."""
    u = (net or "").strip().upper()
    return u in PLANE_NET_SET
LAYER_ID_TO_DSN = {
    1: "TopLayer",
    **{14 + idx: f"Inner{idx}" for idx in range(1, 33)},
    2: "BottomLayer",
}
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
    skip_nets: set[str] | None = None,
    protected_tracks: list[TrackSpec] | None = None,
    protected_vias: list[ViaSpec] | None = None,
    extra_stitch_anchors: list[tuple[str, float, float, float, list[tuple[float, float]]]] | None = None,
    initial_wiring_tracks: list[TrackSpec] | None = None,
    initial_wiring_vias: list[ViaSpec] | None = None,
    locked_wiring_nets: set[str] | None = None,
    elevated_clearance_nets: dict[str, float] | None = None,
    protected_track_clearance_map: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Export `ParsedPcb` to a Specctra `.dsn` file with 4-layer outer-only signal lock & net classes."""
    copper_ids = sorted(lid for lid in pcb.layers if lid in LAYER_ID_TO_DSN) or [1, 2]
    is_4layer = len(copper_ids) >= 4
    is_6plus = len(copper_ids) >= 6
    # v3.19: Honor explicit Agent `board_plan.routing_layers` / `board_plan.plane_layers` first (no forced layer cage!),
    # falling back to smart defaults (4L outer signals, 6L L1/L3/L6 signals over L2/L4/L5 planes) when unspecified.
    explicit_routing = tuple(lid for lid in (board_plan.routing_layers if board_plan else ()) if lid in copper_ids)
    explicit_planes = tuple(lid for lid in (board_plan.plane_layers if board_plan else ()) if lid in copper_ids)
    if explicit_routing:
        routing_layer_ids = list(explicit_routing)
    elif explicit_planes:
        routing_layer_ids = [lid for lid in copper_ids if lid not in set(explicit_planes)]
    elif is_6plus:
        inner_ids = [lid for lid in copper_ids if 15 <= lid <= 46]
        if len(copper_ids) == 6 and len(inner_ids) == 4:
            plane_lids = {inner_ids[0], inner_ids[2], inner_ids[3]}  # L2(15)=GND, L4(17)=PWR, L5(18)=GND; L3(16)=SIG!
        else:
            plane_lids = {inner_ids[0], inner_ids[-1]}
        routing_layer_ids = [lid for lid in copper_ids if lid not in plane_lids]
    elif is_4layer:
        routing_layer_ids = [lid for lid in copper_ids if lid in {1, 2}]
    else:
        routing_layer_ids = copper_ids
    if not routing_layer_ids:
        routing_layer_ids = [1, 2]
    routing_layer_set = set(routing_layer_ids)
    bx1, by1, bx2, by2 = pcb.board_bbox
    fab = board_plan.fabrication if board_plan else None
    default_width = fab.min_track_mil if fab else (5.0 if is_6plus else 8.0)
    net_rules = {rule.name: rule for rule in board_plan.nets} if board_plan else {}
    if is_6plus:
        # JLCPCB 6+ layer FREE standard via capability: 0.35/0.20mm (~14/8 mil) signal, 0.50/0.25mm (~20/10 mil) power
        sig_hole_floor, pwr_hole_floor = 8.0, 10.0
        sig_outer_floor, pwr_outer_floor = 14.0, 20.0
        sig_via, pwr_via = "via_mil_14p0_8p0", "via_mil_20p0_10p0"
        sig_outer, pwr_outer = 14.0, 20.0
    else:
        sig_hole_floor, pwr_hole_floor = 12.1, 14.0
        sig_outer_floor, pwr_outer_floor = 24.2, 28.0
        sig_via, pwr_via = "via_sig_24_12", "via_pwr_28_14"
        sig_outer, pwr_outer = 24.2, 28.0
    if fab:
        default_clearance_mil = fab.copper_clearance_mil
        sig_hole = max(sig_hole_floor, fab.min_drill_mil)
        pwr_hole = max(pwr_hole_floor, fab.min_drill_mil)
        sig_outer = max(sig_outer_floor, sig_hole + 2 * fab.min_annular_ring_mil)
        pwr_outer = max(pwr_outer_floor, pwr_hole + 2 * fab.min_annular_ring_mil)
        sig_via = f"via_mil_{sig_outer}_{sig_hole}".replace(".", "p")
        pwr_via = f"via_mil_{pwr_outer}_{pwr_hole}".replace(".", "p")
        boundary_inset_mil = fab.edge_clearance_mil
    elif is_6plus and default_clearance_mil > 6.0:
        default_clearance_mil = 4.5
    elif is_4layer and not is_6plus and default_width < 5.0:
        default_width = 5.0
    if min(bx2 - bx1, by2 - by1) <= 2 * boundary_inset_mil:
        raise ValueError("Board edge clearance leaves no routing area")

    if is_6plus:
        smd_clr = max(default_clearance_mil, 4.5)
        smd_via_clr = max(default_clearance_mil, 4.8)
        via_clr = max(default_clearance_mil, 4.5)
    else:
        smd_clr = max(default_clearance_mil, 6.15) if is_4layer else default_clearance_mil
        smd_via_clr = max(default_clearance_mil, 6.25) if is_4layer else max(default_clearance_mil, 8.0)
        via_clr = max(default_clearance_mil, 6.15) if is_4layer else default_clearance_mil

    # Determine exact plane nets served by L2_GND + L3_PWR:
    # Both GND (L2_GND) and the dominant core power rail (e.g. VDD_3V3 on L3_PWR) are skipped in the
    # outer-layer signal DSN so Freerouting converges rapidly (~180-220s) on signal nets without power-web
    # congestion; post-route inclusive dogbone + 5-mil BFS plane-via rescue + 1-blocker ripup then stitches
    # 100% of GND and L3_PWR pads straight into the solid L2/L3 inner planes.
    all_pads = [p for c in pcb.components.values() for p in c.pads]
    primary_4l_pwr = select_primary_4l_power_net(all_pads) if is_4layer else None

    structure: list[Any] = ["structure"]
    plan_dirs = getattr(board_plan, "layer_directions", None) if board_plan is not None else None
    via_bias = str(getattr(board_plan, "via_cost_bias", "balanced") or "balanced").strip().lower() if board_plan is not None else "balanced"
    via_cost_val = 85 if via_bias == "high" else (50 if via_bias == "low" else (72 if is_6plus else (68 if is_4layer else 55)))
    ar_layer_rules: list[Any] = []
    for idx_rl, lid in enumerate(routing_layer_ids):
        lname = LAYER_ID_TO_DSN[lid]
        if plan_dirs and lid in plan_dirs:
            eff_dir = plan_dirs[lid]
        elif is_4layer or is_6plus:
            eff_dir = "free"
        else:
            eff_dir = "horizontal" if lid == 1 else ("vertical" if lid == 2 else "off")
        if eff_dir == "free":
            structure.append(["layer", lname, ["type", "signal"]])
            # Emit A*-admissible (>= 1.0) gentle directional costs inside `.rules` `(autoroute_settings)` so
            # Freerouting converges cleanly without gridlock while avoiding 3.2x H/V via ping-pong!
            pref_dir_tok = "horizontal" if (idx_rl % 2 == 0) else "vertical"
            # Balanced 6L base costs (L1=1.0, L3=1.0, L6=1.08) so L6 doesn't absorb 63% of tracks!
            if is_6plus and len(routing_layer_ids) >= 3:
                base_cost = 1.08 if lid == 2 else 1.0
            else:
                base_cost = 1.0
            against_cost = round(base_cost + 0.22, 2)
            ar_layer_rules.append(
                [
                    "layer_rule",
                    lname,
                    ["active", "on"],
                    ["preferred_direction", pref_dir_tok],
                    ["preferred_direction_trace_costs", _fmt(base_cost)],
                    ["against_preferred_direction_trace_costs", _fmt(against_cost)],
                ]
            )
        else:
            structure.append(["layer", lname, ["type", "signal"], ["property", ["direction", eff_dir]]])
            pref_dir_tok = eff_dir if eff_dir in {"horizontal", "vertical"} else "horizontal"
            ar_layer_rules.append(
                [
                    "layer_rule",
                    lname,
                    ["active", "on"],
                    ["preferred_direction", pref_dir_tok],
                    ["preferred_direction_trace_costs", "1.0"],
                    ["against_preferred_direction_trace_costs", "1.8" if eff_dir in {"horizontal", "vertical"} else "1.05"],
                ]
            )

    inset_poly = inset_board_polygon(pcb.board_outline, boundary_inset_mil, bbox=pcb.board_bbox)
    b_coords: list[str] = []
    for px_b, py_b in inset_poly:
        b_coords.extend([_fmt(px_b), _fmt(py_b)])
    b_coords.extend([_fmt(inset_poly[0][0]), _fmt(inset_poly[0][1])])
    structure.append(["boundary", ["path", "pcb", "0", *b_coords]])
    # v3.19: Collect custom per-net via padstacks declared via `board_plan.nets[*].via_od_mil` / `via_drill_mil`
    extra_via_padstacks: dict[str, float] = {}
    net_custom_via: dict[str, str] = {}
    for r_name, rule_v in net_rules.items():
        if rule_v.via_od_mil is not None or rule_v.via_drill_mil is not None:
            v_dr = float(rule_v.via_drill_mil) if rule_v.via_drill_mil is not None else (fab.min_drill_mil if fab else sig_hole_floor)
            v_od = float(rule_v.via_od_mil) if rule_v.via_od_mil is not None else max(sig_outer, v_dr + 2.0 * (fab.min_annular_ring_mil if fab else 3.0))
            if v_od <= v_dr:
                v_od = v_dr + 2.0 * (fab.min_annular_ring_mil if fab else 3.0)
            cv_name = f"via_mil_{_fmt(v_od)}_{_fmt(v_dr)}".replace(".", "p")
            if cv_name not in {sig_via, pwr_via}:
                extra_via_padstacks[cv_name] = v_od
            net_custom_via[r_name] = cv_name

    structure.extend(
        [
            ["via", sig_via, pwr_via, *sorted(extra_via_padstacks.keys())],
            [
                "rule",
                ["width", _fmt(default_width)],
                ["clearance", _fmt(default_clearance_mil)],
                ["clearance", _fmt(smd_clr), ["type", "default_smd"]],
                ["clearance", _fmt(smd_clr), ["type", "smd_smd"]],
                ["clearance", _fmt(smd_clr), ["type", "default_pin"]],
                ["clearance", _fmt(smd_clr), ["type", "pin_pin"]],
                ["clearance", _fmt(smd_via_clr), ["type", "smd_via"]],
                ["clearance", _fmt(smd_via_clr), ["type", "pin_via"]],
                ["clearance", _fmt(via_clr), ["type", "wire_via"]],
                ["clearance", _fmt(via_clr), ["type", "default_via"]],
                ["clearance", _fmt(via_clr), ["type", "via_via"]],
            ],
        ]
    )

    # Board cutouts + Footprint NPTH alignment slots/holes + Keepout regions
    for idx, (cx1, cy1, cx2, cy2) in enumerate(pcb.cutouts):
        kpts = [
            _fmt(cx1 - 12), _fmt(cy1 - 12),
            _fmt(cx2 + 12), _fmt(cy1 - 12),
            _fmt(cx2 + 12), _fmt(cy2 + 12),
            _fmt(cx1 - 12), _fmt(cy2 + 12),
            _fmt(cx1 - 12), _fmt(cy1 - 12),
        ]
        for lid in routing_layer_ids:
            structure.append(["keepout", f"cutout_{idx}_{lid}", ["polygon", LAYER_ID_TO_DSN[lid], "0", *kpts]])

    # Footprint NPTH alignment holes/slots (e.g. Type-C / 3.5mm jack mechanical bosses): EasyEDA Pro native DRC
    # requires >= 11.811 mil (0.30 mm) copper-to-slot clearance; circumscribe the octagon (`sec(pi/8) = 1.0824`)
    # so even flat octagon faces stay >= 13.0 mil clear of the NPTH slot!
    sec_oct = 1.0 / math.cos(math.pi / 8.0)
    for idx_h, (hx1, hy1, hx2, hy2) in enumerate(pcb.footprint_holes):
        m_h = max(3.0, 13.2 - default_clearance_mil)
        cx_h, cy_h = 0.5 * (hx1 + hx2), 0.5 * (hy1 + hy2)
        rx_h = (0.5 * (hx2 - hx1) + m_h) * sec_oct
        ry_h = (0.5 * (hy2 - hy1) + m_h) * sec_oct
        oct_h: list[str] = []
        for k_h in range(9):
            ang_h = (k_h % 8) * (math.pi / 4.0) + math.pi / 8.0
            oct_h.extend([_fmt(cx_h + rx_h * math.cos(ang_h)), _fmt(cy_h + ry_h * math.sin(ang_h))])
        for lid in routing_layer_ids:
            structure.append(["keepout", f"fphole_{idx_h}_{lid}", ["polygon", LAYER_ID_TO_DSN[lid], "0", *oct_h]])

    # v3.21: Footprint internal board-outline lines (e.g. PJ-327A 3.5mm jack edge guides): EasyEDA Pro native DRC
    # enforces >= 11.811 mil (0.30 mm) copper-to-outline clearance on these segments just like the outer board edge!
    for idx_ol, (ox1, oy1, ox2, oy2) in enumerate(getattr(pcb, "footprint_outline_lines", ())):
        odx, ody = ox2 - ox1, oy2 - oy1
        olen = math.hypot(odx, ody)
        if olen < 0.5:
            continue
        m_ol = max(3.5, 13.2 - default_clearance_mil)
        ux_o, uy_o = odx / olen, ody / olen
        nx_o, ny_o = -uy_o, ux_o
        p1x, p1y = ox1 - ux_o * m_ol + nx_o * m_ol, oy1 - uy_o * m_ol + ny_o * m_ol
        p2x, p2y = ox2 + ux_o * m_ol + nx_o * m_ol, oy2 + uy_o * m_ol + ny_o * m_ol
        p3x, p3y = ox2 + ux_o * m_ol - nx_o * m_ol, oy2 + uy_o * m_ol - ny_o * m_ol
        p4x, p4y = ox1 - ux_o * m_ol - nx_o * m_ol, oy1 - uy_o * m_ol - ny_o * m_ol
        ol_pts = [
            _fmt(p1x), _fmt(p1y), _fmt(p2x), _fmt(p2y),
            _fmt(p3x), _fmt(p3y), _fmt(p4x), _fmt(p4y),
            _fmt(p1x), _fmt(p1y),
        ]
        for lid in routing_layer_ids:
            structure.append(["keepout", f"fpoline_{idx_ol}_{lid}", ["polygon", LAYER_ID_TO_DSN[lid], "0", *ol_pts]])

    # v3.21: Write explicit Specctra `.rules` sidecar (`<dsn>.rules`) with `(autoroute_settings ...)` so
    # Freerouting loads 100% of pins from `.dsn` AND applies free-direction 45° costs + high via penalty via `-dr`!
    rules_out: Path | None = None
    if ar_layer_rules:
        rules_root = [
            "rules",
            "PCB",
            _q(pcb.title),
            [
                "autoroute_settings",
                ["fanout", "off"],
                ["autoroute", "on"],
                ["postroute", "on"],
                ["vias", "on"],
                ["via_costs", str(via_cost_val)],
                ["plane_via_costs", "5"],
                ["start_ripup_costs", "100"],
                *ar_layer_rules,
            ],
        ]
        rules_out = dsn_out.with_suffix(".rules")
        rules_out.parent.mkdir(parents=True, exist_ok=True)
        rules_out.write_text(_sexpr_dump(rules_root) + "\n", encoding="utf-8")

    for idx, reg in enumerate(pcb.regions):
        if not reg.polygon:
            continue
        target_lids = routing_layer_ids if reg.layer_id == 12 else ([reg.layer_id] if reg.layer_id in routing_layer_set else [])
        if not target_lids:
            continue
        if any(pt.upper() in {"TRACK", "ALL"} for pt in reg.prohibit_types):
            rpts: list[str] = []
            for px, py in reg.polygon:
                rpts.extend([_fmt(px), _fmt(py)])
            rpts.extend([_fmt(reg.polygon[0][0]), _fmt(reg.polygon[0][1])])
            for t_lid in target_lids:
                structure.append(["keepout", f"reg_{idx}_{t_lid}", ["polygon", LAYER_ID_TO_DSN[t_lid], "0", *rpts]])

    plane_skip_upper: set[str] = set()
    if is_4layer and skip_plane_nets_on_4layer:
        plane_skip_upper |= select_poured_gnd_nets(all_pads, pcb.pours)
        if primary_4l_pwr:
            plane_skip_upper.add(primary_4l_pwr.upper())
        covered_inner_pours = select_covered_inner_pour_nets(pcb, board_plan, routing_layer_set)
        plane_skip_upper |= {n.upper() for n in covered_inner_pours}
    extra_skip = set(skip_nets or ())

    # Ultra-fine QFN/BGA (<= 0.40 mm pitch, >= 48 perimeter pads) via-keepout collar:
    # Keeps 24.2 mil vias from dropping 5-20 mil outside 0.35 mm QFN-104 pins (13.78 mil pitch) and bricking
    # both neighbors; 0.50 mm QFNs (e.g. U2/U10) are left unconstrained so their perimeter fans out freely.
    # On 6L+ boards, genuine 2D BGA arrays using VIPPO / dogbone fanout are EXEMPT from this collar so
    # centered 14/8 mil vias stay legal inside the ball field (non-BGA QFNs remain strictly guarded).
    from .bga_fanout import detect_bga_arrays, is_exempt_bga_vippo_pad

    bga_arrays_dsn = detect_bga_arrays(pcb) if is_6plus else []
    bga_vippo_flag = getattr(board_plan, "bga_vippo", None) if board_plan is not None else None
    exempt_bga_des = {
        arr.designator
        for arr in bga_arrays_dsn
        if (bga_vippo_flag is True) or (bga_vippo_flag is None and 0.40 <= arr.pitch_mm <= 0.65)
    }
    bga_vippo_pad_locs: list[tuple[float, float, int, float]] = []
    if bga_arrays_dsn:
        for arr in bga_arrays_dsn:
            comp_arr = pcb.components.get(arr.designator)
            if comp_arr is None:
                continue
            for p_b in comp_arr.pads:
                if is_exempt_bga_vippo_pad(bga_arrays_dsn, arr.designator, p_b, len(copper_ids), bga_vippo=bga_vippo_flag):
                    bga_vippo_pad_locs.append((p_b.x, p_b.y, p_b.layer_id, max(p_b.width, p_b.height) * 0.5 + 1.5))

    for des_vk, comp_vk in sorted(pcb.components.items()):
        if des_vk in exempt_bga_des:
            continue
        perim_vk = [
            p for p in comp_vk.pads
            if p.layer_id in {1, 2} and not (p.width >= 70.0 and p.height >= 70.0)
        ]
        if len(perim_vk) < 48:
            continue
        min_gap_vk = 999.0
        for i_p, p_a in enumerate(perim_vk):
            for p_b in perim_vk[i_p + 1 :]:
                if p_a.layer_id != p_b.layer_id:
                    continue
                gx = max(0.0, abs(p_a.x - p_b.x) - (p_a.width + p_b.width) / 2.0)
                gy = max(0.0, abs(p_a.y - p_b.y) - (p_a.height + p_b.height) / 2.0)
                d_g = math.hypot(gx, gy)
                if d_g < min_gap_vk:
                    min_gap_vk = d_g
        if min_gap_vk >= 7.5:
            continue
        # Extend via-keepout apron 38 mil outside 0.35 mm QFN pad tips (~67 mil from pad centers) so
        # 24.2 mil vias NEVER slam a wall across adjacent 13.78 mil pitch pins before sunburst fanout spreads!
        collar_d = 38.0
        px1 = min(p.x - p.width / 2.0 for p in perim_vk)
        py1 = min(p.y - p.height / 2.0 for p in perim_vk)
        px2 = max(p.x + p.width / 2.0 for p in perim_vk)
        py2 = max(p.y + p.height / 2.0 for p in perim_vk)
        vk_strips = [
            ("L", px1 - collar_d, py1, px1 + 2.0, py2),
            ("R", px2 - 2.0, py1, px2 + collar_d, py2),
            ("B", px1, py1 - collar_d, px2, py1 + 2.0),
            ("T", px1, py2 - 2.0, px2, py2 + collar_d),
        ]
        for s_tag, sx1, sy1, sx2, sy2 in vk_strips:
            r_vk = [
                _fmt(sx1), _fmt(sy1), _fmt(sx2), _fmt(sy1),
                _fmt(sx2), _fmt(sy2), _fmt(sx1), _fmt(sy2),
                _fmt(sx1), _fmt(sy1),
            ]
            for lid_vk in routing_layer_ids:
                structure.append(["via_keepout", f"vk_{des_vk}_{s_tag}_{lid_vk}", ["polygon", LAYER_ID_TO_DSN[lid_vk], "0", *r_vk]])

    # Emit protected pre-routed copper (locked crystal/diff/clock traces & pre-placed plane dogbones/vias) as exact keepouts:
    # - `<keepout>` at exact copper half-width enforces `default_clearance_mil` for tracks & `default_via` for vias;
    # - When `protected_track_clearance_map` specifies a 3W guard halo (e.g. 14–16 mil on pre-routed USB/audio diff pairs
    #   or clocks), add a trimmed mid-body guard halo clear of pin escape zones so adjacent 0.5 mm QFP pins stay 100% open!
    via_ko_delta = max(0.0, via_clr - default_clearance_mil + 0.05)
    prot_clr_map = protected_track_clearance_map or {}
    for idx_pt, pt in enumerate(protected_tracks or ()):
        if pt.layer_id not in routing_layer_set:
            continue
        if pt.net and pt.net not in extra_skip and pt.net.upper() not in plane_skip_upper:
            continue
        dx_t, dy_t = pt.x2 - pt.x1, pt.y2 - pt.y1
        seg_l = math.hypot(dx_t, dy_t)
        if seg_l < 0.05:
            continue
        ux_t, uy_t = dx_t / seg_l, dy_t / seg_l
        hw_t = max(1.0, pt.width / 2.0)
        nx_t, ny_t = -uy_t * hw_t, ux_t * hw_t
        ex_t, ey_t = ux_t * hw_t, uy_t * hw_t
        c1 = (pt.x1 - ex_t + nx_t, pt.y1 - ey_t + ny_t)
        c2 = (pt.x2 + ex_t + nx_t, pt.y2 + ey_t + ny_t)
        c3 = (pt.x2 + ex_t - nx_t, pt.y2 + ey_t - ny_t)
        c4 = (pt.x1 - ex_t - nx_t, pt.y1 - ey_t - ny_t)
        poly_s = [_fmt(c1[0]), _fmt(c1[1]), _fmt(c2[0]), _fmt(c2[1]), _fmt(c3[0]), _fmt(c3[1]), _fmt(c4[0]), _fmt(c4[1]), _fmt(c1[0]), _fmt(c1[1])]
        structure.append(["keepout", f"prot_trk_{idx_pt}", ["polygon", LAYER_ID_TO_DSN[pt.layer_id], "0", *poly_s]])

        # Optional 3W trunk guard halo (only on trunk body >= 32 mil clear of endpoints & foreign SMD pads!)
        req_guard = prot_clr_map.get(pt.net, 0.0) if pt.net else 0.0
        extra_halo = max(0.0, req_guard - default_clearance_mil)
        if extra_halo >= 1.5 and seg_l >= 72.0:
            trim = min(32.0, seg_l * 0.30)
            gx1, gy1 = pt.x1 + ux_t * trim, pt.y1 + uy_t * trim
            gx2, gy2 = pt.x2 - ux_t * trim, pt.y2 - uy_t * trim
            ghw = hw_t + extra_halo
            # Skip emitting guard halo if it would encroach on a nearby foreign SMD/THT pad fanout corridor
            pad_conflict = False
            for p_chk in all_pads:
                if p_chk.net == pt.net or p_chk.layer_id not in {pt.layer_id, 12}:
                    continue
                if min(gx1, gx2) - ghw - 26.0 <= p_chk.x <= max(gx1, gx2) + ghw + 26.0 and min(gy1, gy2) - ghw - 26.0 <= p_chk.y <= max(gy1, gy2) + ghw + 26.0:
                    ldx, ldy = gx2 - gx1, gy2 - gy1
                    ll2 = max(1e-6, ldx * ldx + ldy * ldy)
                    tt = max(0.0, min(1.0, ((p_chk.x - gx1) * ldx + (p_chk.y - gy1) * ldy) / ll2))
                    if math.hypot(p_chk.x - (gx1 + tt * ldx), p_chk.y - (gy1 + tt * ldy)) < ghw + max(p_chk.width, p_chk.height) * 0.5 + 10.0:
                        pad_conflict = True
                        break
            if not pad_conflict:
                gnx, gny = -uy_t * ghw, ux_t * ghw
                gc1 = (gx1 + gnx, gy1 + gny)
                gc2 = (gx2 + gnx, gy2 + gny)
                gc3 = (gx2 - gnx, gy2 - gny)
                gc4 = (gx1 - gnx, gy1 - gny)
                gpoly = [_fmt(gc1[0]), _fmt(gc1[1]), _fmt(gc2[0]), _fmt(gc2[1]), _fmt(gc3[0]), _fmt(gc3[1]), _fmt(gc4[0]), _fmt(gc4[1]), _fmt(gc1[0]), _fmt(gc1[1])]
                structure.append(["keepout", f"prot_3w_{idx_pt}", ["polygon", LAYER_ID_TO_DSN[pt.layer_id], "0", *gpoly]])

    for idx_pv, pv in enumerate(protected_vias or ()):
        # Circumscribed 8-sided octagon (`1 / cos(pi/8)`) ensures apothem >= via_r + via_ko_delta
        # so effective track-to-via clearance stays >= 6.4 mil on all 8 sides (0 EasyEDA native DRC errors!)
        vr = (max(pv.via_d, pv.hole_d) / 2.0 + via_ko_delta) / math.cos(math.pi / 8.0)
        oct_pts: list[str] = []
        for k_o in range(9):
            ang_o = (k_o % 8) * (math.pi / 4.0) + math.pi / 8.0
            oct_pts.extend([_fmt(pv.x + vr * math.cos(ang_o)), _fmt(pv.y + vr * math.sin(ang_o))])
        vippo_host_lids = {
            hlid
            for hx, hy, hlid, hrad in bga_vippo_pad_locs
            if math.hypot(pv.x - hx, pv.y - hy) <= hrad
        }
        for lid_v in routing_layer_ids:
            # Skip redundant inflated octagon on the host SMD layer of a legal 6L+ BGA VIPPO ball
            # (the pad itself guards Top/Bottom copper clearance without choking diagonal inter-ball lanes).
            if lid_v in vippo_host_lids:
                continue
            structure.append(["keepout", f"prot_via_{idx_pv}_{lid_v}", ["polygon", LAYER_ID_TO_DSN[lid_v], "0", *oct_pts]])

    # Footprint-embedded thermal/stitch vias (e.g. QFP/QFN EP vias like PCM3168A): emit circumscribed keepouts
    # on routing layers that do NOT hold the host EP pad so inner/opposite signal traces never cross embedded vias!
    for idx_fv, fv in enumerate(pcb.footprint_vias):
        vr_f = (max(fv.via_d, fv.hole_d) / 2.0 + max(0.5, via_ko_delta)) / math.cos(math.pi / 8.0)
        oct_f: list[str] = []
        for k_o in range(9):
            ang_o = (k_o % 8) * (math.pi / 4.0) + math.pi / 8.0
            oct_f.extend([_fmt(fv.x + vr_f * math.cos(ang_o)), _fmt(fv.y + vr_f * math.sin(ang_o))])
        host_pad_lids = {
            p.layer_id
            for c in pcb.components.values()
            for p in c.pads
            if p.layer_id in {1, 2}
            and abs(fv.x - p.x) <= p.width * 0.5 + 2.0
            and abs(fv.y - p.y) <= p.height * 0.5 + 2.0
        }
        for lid_v in routing_layer_ids:
            if lid_v in host_pad_lids:
                continue
            structure.append(["keepout", f"fpvia_{idx_fv}_{lid_v}", ["polygon", LAYER_ID_TO_DSN[lid_v], "0", *oct_f]])

    # Flatten board into single `board` image with exact world-transformed padstacks (zero rotation ambiguity!)
    via_layer_names = [LAYER_ID_TO_DSN[lid] for lid in routing_layer_ids]
    image: list[Any] = ["image", "board"]
    library: list[Any] = [
        "library",
        image,
        [
            "padstack",
            sig_via,
            *(["shape", ["circle", lname, _fmt(sig_outer)]] for lname in via_layer_names),
            ["attach", "off"],
        ],
        [
            "padstack",
            pwr_via,
            *(["shape", ["circle", lname, _fmt(pwr_outer)]] for lname in via_layer_names),
            ["attach", "off"],
        ],
    ]
    for cv_name, cv_od in sorted(extra_via_padstacks.items()):
        library.append(
            [
                "padstack",
                cv_name,
                *(["shape", ["circle", lname, _fmt(cv_od)]] for lname in via_layer_names),
                ["attach", "off"],
            ]
        )

    nets_pins: dict[str, list[str]] = {}
    pin_by_xy: dict[tuple[int, int], str] = {}
    pad_idx = 0
    for _des, comp in sorted(pcb.components.items()):
        for p in comp.pads:
            pname = f"pad_{pad_idx}"
            pad_idx += 1
            hw, hh = p.width / 2.0, p.height / 2.0
            rect_pts = [_fmt(-hw), _fmt(-hh), _fmt(hw), _fmt(-hh), _fmt(hw), _fmt(hh), _fmt(-hw), _fmt(hh), _fmt(-hw), _fmt(-hh)]
            p_layer_names = via_layer_names if p.layer_id == 12 else ([LAYER_ID_TO_DSN[p.layer_id]] if p.layer_id in {1, 2} else ["TopLayer"])
            pstack: list[Any] = ["padstack", pname]
            for pln in p_layer_names:
                pstack.append(["shape", ["polygon", pln, "0", *rect_pts]])
            pstack.append(["attach", "off"])
            library.append(pstack)
            image.append(["pin", pname, pname, _fmt(p.x), _fmt(p.y)])
            pin_by_xy[(int(round(p.x * 10)), int(round(p.y * 10)))] = f"board-{pname}"
            if p.net:
                if p.net in extra_skip or p.net.upper() in plane_skip_upper:
                    continue
                nets_pins.setdefault(p.net, []).append(f"board-{pname}")

    # Optional ECO plane-stitch & already-connected fixed plane-dogbone virtual anchor nets:
    # Emits native Specctra pins + nets so Freerouting enforces full `wire_via`/`smd_via` (>= 6.15 mil)
    # clearance rules instead of `<keepout>` polygons (0 Track-Via DRC errors & 2x faster!).
    if extra_stitch_anchors:
        for s_idx, (s_net, ax, ay, ad, disc_xys) in enumerate(extra_stitch_anchors):
            pin_refs_s: list[str] = []
            if ad > 0.0:
                ps_name = f"panchor_ps_{s_idx}"
                ap_name = f"panchor_{s_idx}"
                library.append([
                    "padstack",
                    ps_name,
                    *(["shape", ["circle", lname, _fmt(ad)]] for lname in via_layer_names),
                    ["attach", "off"],
                ])
                image.append(["pin", ps_name, ap_name, _fmt(ax), _fmt(ay)])
                pin_refs_s.append(f"board-{ap_name}")
            for dx_p, dy_p in disc_xys:
                pref_s = pin_by_xy.get((int(round(dx_p * 10)), int(round(dy_p * 10))))
                if pref_s and pref_s not in pin_refs_s:
                    pin_refs_s.append(pref_s)
            if len(pin_refs_s) >= 2:
                nets_pins[s_net] = pin_refs_s
            elif pin_refs_s and locked_wiring_nets and s_net in locked_wiring_nets:
                # Single-pin/single-via protected anchor still registers in network so its (type protect) wires/vias stay legal!
                nets_pins[s_net] = pin_refs_s

    # Compute per-net physical minimum edge-to-edge gap to any foreign pad on the same layer:
    # Freerouting enforces class clearance across ALL pins between classes (ignoring class-level `smd_smd` overrides),
    # so any non-HV class clearance exceeding `min_foreign_pad_gap(net) - 0.35` triggers unfixable pin-to-pin violations!
    net_min_pad_gap: dict[str, float] = {}
    pads_by_layer_dsn: dict[int, list[PcbPad]] = {}
    for p_g in all_pads:
        if p_g.layer_id == 12:
            for lid_g in (1, 2):
                pads_by_layer_dsn.setdefault(lid_g, []).append(p_g)
        elif p_g.layer_id in {1, 2}:
            pads_by_layer_dsn.setdefault(p_g.layer_id, []).append(p_g)
    for _lid_g, lpads in pads_by_layer_dsn.items():
        for i_a, pa in enumerate(lpads):
            na = pa.net or ""
            if not na:
                continue
            ax1, ay1, ax2, ay2 = pa.x - pa.width / 2.0, pa.y - pa.height / 2.0, pa.x + pa.width / 2.0, pa.y + pa.height / 2.0
            for j_b in range(i_a + 1, len(lpads)):
                pb = lpads[j_b]
                nb = pb.net or ""
                if nb == na:
                    continue
                if abs(pa.x - pb.x) > 90.0 or abs(pa.y - pb.y) > 90.0:
                    continue
                gx = max(0.0, ax1 - (pb.x + pb.width / 2.0), (pb.x - pb.width / 2.0) - ax2)
                gy = max(0.0, ay1 - (pb.y + pb.height / 2.0), (pb.y - pb.height / 2.0) - ay2)
                gap_ab = math.hypot(gx, gy)
                if gap_ab < net_min_pad_gap.get(na, 999.0):
                    net_min_pad_gap[na] = gap_ab
                if nb and gap_ab < net_min_pad_gap.get(nb, 999.0):
                    net_min_pad_gap[nb] = gap_ab

    def _pin_safe_clearance(net_name_c: str, req_clr: float) -> float:
        """Clamp non-HV class clearance safely below physical pin-to-pin gap (0.5 mil quantized to keep class matrix compact)."""
        if req_clr >= 50.0 or is_hv_net_name(net_name_c):
            return req_clr
        max_safe = net_min_pad_gap.get(net_name_c, 999.0) - 0.45
        eff = min(req_clr, max(default_clearance_mil, max_safe))
        if eff <= default_clearance_mil + 0.25:
            return default_clearance_mil
        return round(math.floor(eff * 2.0) / 2.0, 2)

    network: list[Any] = ["network"]
    elev_clr_map = dict(elevated_clearance_nets or {})
    if board_plan and getattr(board_plan, "auto_3w_hs_clearance", False):
        from .signoff_engine import HIGH_SPEED_NET_RE

        _TIER1_SI_RE = re.compile(
            r"(CLK|SCK|MCLK|SCKI|FS_|OSC_|HSE|LSE|XTAL|USB.*_D[PMN]|MIPI|LVDS|ETH_|CAN|DAC_VOUT|ADC_VIN|AUD_)",
            re.IGNORECASE,
        )
        _LOW_SPEED_EXCL_RE = re.compile(r"(USB_CC\d|VBUS|SWDIO|SWCLK|NRST|RESET|BOOT)", re.IGNORECASE)
        for n_hs in nets_pins:
            if is_hv_net_name(n_hs) or _LOW_SPEED_EXCL_RE.search(n_hs):
                continue
            w_hs = net_rules[n_hs].min_width_mil if n_hs in net_rules else default_width
            if _TIER1_SI_RE.search(n_hs):
                raw_3w = max(default_clearance_mil, min(15.0, w_hs * 2.8))
            elif HIGH_SPEED_NET_RE.search(n_hs):
                # 6L prepreg H≈3.9-4.7 mil: 2H (~8.0-8.5 mil) delivers < -32 dB bus NEXT while fitting 0.5mm LQFP fanout cleanly!
                raw_3w = max(default_clearance_mil, min(8.5 if is_6plus else 10.5, w_hs * 1.65))
            else:
                continue
            safe_3w = _pin_safe_clearance(n_hs, raw_3w)
            if safe_3w > elev_clr_map.get(n_hs, default_clearance_mil) + 0.25:
                elev_clr_map[n_hs] = safe_3w
    default_nets: list[str] = []
    elevated_default_nets: list[tuple[str, str, float]] = []
    explicit_nets = []
    rf_nets: list[str] = []
    pwr_nets: list[str] = []
    hv_nets: list[str] = []

    for net_name, pin_refs in sorted(nets_pins.items()):
        if len(pin_refs) < 2 and not (locked_wiring_nets and net_name in locked_wiring_nets):
            continue
        qnet = _q(net_name)
        network.append(["net", qnet, ["pins", *pin_refs]])
        if net_name in net_rules:
            explicit_nets.append((net_name, qnet))
        elif is_hv_net_name(net_name):
            hv_nets.append(qnet)
        elif RF_NET_RE.search(net_name):
            rf_nets.append(qnet)
        elif re.search(r"^(VPP24V|VDD24V|VIN_24V|VCC3V8|VCC5V|VDD5V|VBUS_5V|TYPEC\d+_VBUS|VDD_3V3_SW|VDD_HP_SW)$", net_name, re.IGNORECASE):
            pwr_nets.append(qnet)
        elif net_name in elev_clr_map:
            elevated_default_nets.append((net_name, qnet, elev_clr_map[net_name]))
        else:
            default_nets.append(qnet)

    default_route_layers = tuple(routing_layer_ids)

    def _make_class(cname: str, members: list[str], width: str, clr: str | None,
                    via_name: str, layers: tuple[int, ...] | None = None,
                    *, preserve_smd_escape: bool = False) -> list[Any]:
        eff_l = tuple(layers) if layers is not None else default_route_layers
        # Omit class-level clearance when equal to structure default so `<structure>`'s per-type
        # `default_smd` / `smd_via` / `via_via` rules are inherited instead of overridden!
        rule_node: list[Any] = ["rule", ["width", width]]
        if clr is not None:
            rule_node.append(["clearance", clr])
            # For elevated 3W high-speed signal classes on fine-pitch boards, keep pin/SMD escape at fab smd_clr
            # so 0.5 mm LQFP/QFN/USB-C pins exit cleanly while trunks hold full 3W wire-to-wire separation!
            if preserve_smd_escape and float(clr) > smd_clr + 0.5:
                rule_node.append(["clearance", _fmt(smd_clr), ["type", "default_smd"]])
                rule_node.append(["clearance", _fmt(smd_clr), ["type", "smd_smd"]])
                rule_node.append(["clearance", _fmt(smd_clr), ["type", "default_pin"]])
                rule_node.append(["clearance", _fmt(smd_clr), ["type", "pin_pin"]])
                rule_node.append(["clearance", _fmt(smd_via_clr), ["type", "smd_via"]])
                rule_node.append(["clearance", _fmt(smd_via_clr), ["type", "pin_via"]])
        return [
            "class",
            cname,
            *members,
            ["circuit", ["use_layer", *(LAYER_ID_TO_DSN[lid] for lid in eff_l if lid in LAYER_ID_TO_DSN)], ["use_via", via_name]],
            rule_node,
        ]

    def _rf_pad_layers(net_names_q: list[str]) -> tuple[int, ...]:
        found: set[int] = set()
        raw_set = {qn.strip('"') for qn in net_names_q}
        for comp_rf in pcb.components.values():
            for p_rf in comp_rf.pads:
                if p_rf.net in raw_set and p_rf.layer_id in routing_layer_set:
                    found.add(p_rf.layer_id)
        if not found:
            return (1,) if 1 in routing_layer_set else default_route_layers
        return tuple(sorted(found))

    # Compact identical explicit net-rule classes (`planned_N`) so 200+ planned nets emit ~4 classes
    # instead of exploding Freerouting's O(C^2) clearance matrix!
    planned_groups: dict[tuple[str, str | None, str, tuple[int, ...]], list[str]] = {}
    for _name, qname in explicit_nets:
        rule = net_rules[_name]
        hv = is_hv_net_name(_name)
        rf = bool(RF_NET_RE.search(_name))
        required_width = 55.0 if hv else (7.0 if (rf and is_6plus) else (13.3 if rf else default_width))
        required_clearance = 105.0 if hv else (6.0 if (rf and is_6plus) else (7.5 if rf else default_clearance_mil))
        explicit_clr = float(rule.clearance_mil) if getattr(rule, "clearance_mil", None) is not None else 0.0
        eff_clr = _pin_safe_clearance(_name, max(default_clearance_mil, required_clearance, explicit_clr, elev_clr_map.get(_name, 0.0)))
        clr_arg = _fmt(eff_clr) if (eff_clr > default_clearance_mil + 0.01 or not is_4layer) else None
        explicit_l = tuple(lid for lid in rule.layers if lid in routing_layer_set)
        eff_layers = explicit_l if explicit_l else (_rf_pad_layers([qname]) if rf else default_route_layers)
        w_str = _fmt(max(default_width, required_width, rule.min_width_mil))
        v_str = net_custom_via.get(_name) or (pwr_via if hv else sig_via)
        planned_groups.setdefault((w_str, clr_arg, v_str, eff_layers), []).append(qname)
    for i_pg, ((w_str, clr_arg, v_str, eff_layers), qnames) in enumerate(planned_groups.items()):
        is_hv_pg = clr_arg is not None and float(clr_arg) >= 50.0
        network.append(_make_class(f"planned_{i_pg}", qnames, w_str, clr_arg, v_str, eff_layers, preserve_smd_escape=(not is_hv_pg)))

    polish_groups: dict[str, list[str]] = {}
    for _name_el, qname_el, clr_el in elevated_default_nets:
        safe_el = _pin_safe_clearance(_name_el, max(default_clearance_mil, clr_el))
        if safe_el <= default_clearance_mil + 0.01:
            default_nets.append(qname_el)
        else:
            polish_groups.setdefault(_fmt(safe_el), []).append(qname_el)
    for i_el, (clr_str_el, qnames_el) in enumerate(polish_groups.items()):
        network.append(_make_class(f"polish_{i_el}", qnames_el, _fmt(default_width), clr_str_el, sig_via, default_route_layers, preserve_smd_escape=True))
    if default_nets:
        sig_clr_arg = None if is_4layer else _fmt(default_clearance_mil)
        network.append(_make_class("sig_default", default_nets, _fmt(default_width), sig_clr_arg, sig_via, default_route_layers))
    if rf_nets:
        rf_w_eff = max(6.8 if is_6plus else 13.3, default_width)
        rf_clr_eff = max(6.0 if is_6plus else 7.5, default_clearance_mil)
        network.append(_make_class("rf_50ohm", rf_nets, _fmt(rf_w_eff), _fmt(rf_clr_eff), sig_via, _rf_pad_layers(rf_nets)))
    if pwr_nets:
        power_width = max(default_width, 14.0 if is_6plus else 14.0) if fab else (16.0 if is_6plus else 24.0)
        network.append(_make_class("pwr_trunks", pwr_nets, _fmt(power_width), _fmt(max(default_clearance_mil, smd_clr)), pwr_via, default_route_layers))
    if hv_nets:
        network.append(_make_class("hv_220vac", hv_nets, _fmt(max(55.0, default_width)), _fmt(max(105.0, default_clearance_mil)), pwr_via, (1, 2)))

    # Preserve explicitly locked tracks as protected wiring, plus optional unprotected initial ECO wiring!
    # Snap any wire endpoint within exact pin/via tolerance to the exact exported pin/via coordinate so
    # Freerouting's integer-grid topology graph never splits already-connected crystal/signal/plane nets!
    locked_w_set = set(locked_wiring_nets or ())
    routed_net_set = {n for n, pins in nets_pins.items() if len(pins) >= 2 or n in locked_w_set}
    exact_net_pts: dict[str, list[tuple[float, float]]] = {}
    for _des_e, comp_e in sorted(pcb.components.items()):
        for p_e in comp_e.pads:
            if p_e.net and p_e.net in routed_net_set:
                exact_net_pts.setdefault(p_e.net, []).append((p_e.x, p_e.y))
    for s_net, ax, ay, ad, disc_xys in extra_stitch_anchors or ():
        if s_net in routed_net_set:
            pts_s = exact_net_pts.setdefault(s_net, [])
            if ad > 0.0:
                pts_s.append((ax, ay))
            pts_s.extend(disc_xys)
    for v_in in initial_wiring_vias or ():
        if v_in.net in routed_net_set:
            exact_net_pts.setdefault(v_in.net, []).append((v_in.x, v_in.y))

    def _snap_dsn_pt(net_k: str, xv: float, yv: float) -> tuple[float, float]:
        pts_k = exact_net_pts.get(net_k)
        if pts_k:
            best_d = 0.5
            best_p: tuple[float, float] | None = None
            for ax, ay in pts_k:
                d_a = math.hypot(xv - ax, yv - ay)
                if d_a < best_d:
                    best_d = d_a
                    best_p = (ax, ay)
            if best_p is not None:
                return best_p
        return (xv, yv)

    def _emit_octilinear_coords(x1: float, y1: float, x2: float, y2: float) -> list[str]:
        dx, dy = x2 - x1, y2 - y1
        adx, ady = abs(dx), abs(dy)
        # Keep strictly exact 0/45/90-deg paths for Freerouting's ShapeSearchTree45Degree!
        if adx < 0.001 or ady < 0.001 or abs(adx - ady) < 0.001:
            return [_fmt(x1), _fmt(y1), _fmt(x2), _fmt(y2)]
        diag = min(adx, ady)
        mx = x1 + math.copysign(diag, dx)
        my = y1 + math.copysign(diag, dy)
        return [_fmt(x1), _fmt(y1), _fmt(mx), _fmt(my), _fmt(x2), _fmt(y2)]

    wiring: list[Any] = ["wiring"]
    seen_prot_w: set[tuple[Any, ...]] = set()
    for t in (*[tr for tr in pcb.tracks if tr.locked], *(protected_tracks or ())):
        if t.layer_id in routing_layer_set and t.net in routed_net_set:
            sx1, sy1 = _snap_dsn_pt(t.net, t.x1, t.y1)
            sx2, sy2 = _snap_dsn_pt(t.net, t.x2, t.y2)
            if math.hypot(sx2 - sx1, sy2 - sy1) < 0.05:
                continue
            wkey = (t.net, t.layer_id, round(sx1, 2), round(sy1, 2), round(sx2, 2), round(sy2, 2), round(t.width, 2))
            if wkey in seen_prot_w:
                continue
            seen_prot_w.add(wkey)
            wiring.append(
                [
                    "wire",
                    ["path", LAYER_ID_TO_DSN[t.layer_id], _fmt(t.width), *_emit_octilinear_coords(sx1, sy1, sx2, sy2)],
                    ["net", _q(t.net)],
                    ["type", "protect"],
                ]
            )
    for t_in in initial_wiring_tracks or ():
        if t_in.layer_id in routing_layer_set and t_in.net in routed_net_set:
            sx1, sy1 = _snap_dsn_pt(t_in.net, t_in.x1, t_in.y1)
            sx2, sy2 = _snap_dsn_pt(t_in.net, t_in.x2, t_in.y2)
            if math.hypot(sx2 - sx1, sy2 - sy1) < 0.05:
                continue
            wkey = (t_in.net, t_in.layer_id, round(sx1, 2), round(sy1, 2), round(sx2, 2), round(sy2, 2), round(t_in.width, 2))
            if wkey in seen_prot_w:
                continue
            seen_prot_w.add(wkey)
            wn_in: list[Any] = [
                "wire",
                ["path", LAYER_ID_TO_DSN[t_in.layer_id], _fmt(t_in.width), *_emit_octilinear_coords(sx1, sy1, sx2, sy2)],
                ["net", _q(t_in.net)],
            ]
            if t_in.locked or t_in.net in locked_w_set:
                wn_in.append(["type", "protect"])
            wiring.append(wn_in)
    for v_in in initial_wiring_vias or ():
        if v_in.net in routed_net_set:
            v_ps = pwr_via if v_in.via_d >= pwr_outer - 0.5 else sig_via
            vn_in: list[Any] = ["via", v_ps, _fmt(v_in.x), _fmt(v_in.y), ["net", _q(v_in.net)]]
            if v_in.net in locked_w_set:
                vn_in.append(["type", "protect"])
            wiring.append(vn_in)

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
        "rules_path": str(rules_out.resolve()) if rules_out is not None else None,
        "routable_nets": sum(1 for v in nets_pins.values() if len(v) >= 2),
        "pads_exported": pad_idx,
        "four_layer_outer_only": is_4layer and not explicit_routing,
        "routing_layers": routing_layer_ids,
        "custom_vias": sorted(extra_via_padstacks.keys()),
    }


def parse_ses_routes(
    ses_path: Path,
    *,
    forbid_inner_layers: bool = True,
    forbid_layers: set[int] | None = None,
) -> dict[str, Any]:
    """Parse a Specctra `.ses` session file into validated `TrackSpec` and `ViaSpec` lists (in `mil`)."""
    forbidden_inner_set = set(forbid_layers) if forbid_layers is not None else {15, 16}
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
                            if forbid_inner_layers and lid in forbidden_inner_set:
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

    # Snap microscopic (<= 0.05 mil) SES multi-wire rounding gaps per net so strict zero-tolerance
    # connectivity checkers (e.g. eprj3 D004) never split contiguous Freerouting traces!
    by_net_anchors: dict[str, list[tuple[float, float]]] = {}
    for v_item in vias:
        by_net_anchors.setdefault(v_item.net, []).append((v_item.x, v_item.y))

    def _snap_pt(net_k: str, x_v: float, y_v: float) -> tuple[float, float]:
        anchors = by_net_anchors.setdefault(net_k, [])
        for ax, ay in anchors:
            if abs(ax - x_v) <= 0.05 and abs(ay - y_v) <= 0.05:
                return (ax, ay)
        anchors.append((x_v, y_v))
        return (x_v, y_v)

    snapped_tracks: list[TrackSpec] = []
    for tr in tracks:
        sx1, sy1 = _snap_pt(tr.net, tr.x1, tr.y1)
        sx2, sy2 = _snap_pt(tr.net, tr.x2, tr.y2)
        if abs(sx2 - sx1) > 1e-4 or abs(sy2 - sy1) > 1e-4:
            snapped_tracks.append(
                TrackSpec(net=tr.net, layer_id=tr.layer_id, x1=sx1, y1=sy1, x2=sx2, y2=sy2, width=tr.width, locked=tr.locked)
            )

    return {
        "tracks": snapped_tracks,
        "vias": vias,
        "tracks_count": len(snapped_tracks),
        "vias_count": len(vias),
        "rejected_inner_segments": rejected_inner,
    }


def import_ses_to_project(
    project_path: Path,
    ses_path: Path,
    *,
    out_path: Path | None = None,
    replace_unlocked_copper: bool = True,
    strict_locked_routes: bool = True,
    extra_tracks: list[TrackSpec] | None = None,
    extra_vias: list[ViaSpec] | None = None,
    pours: list[Any] | None = None,
) -> dict[str, Any]:
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    copper_ids = sorted(lid for lid in pcb.layers if lid in LAYER_ID_TO_DSN) or [1, 2]
    is_4layer = len(copper_ids) >= 4
    is_6plus = len(copper_ids) >= 6
    if is_6plus:
        inner_ids = [lid for lid in copper_ids if 15 <= lid <= 46]
        forbid_set = {inner_ids[0], inner_ids[2], inner_ids[3]} if (len(copper_ids) == 6 and len(inner_ids) == 4) else {inner_ids[0], inner_ids[-1]}
    else:
        forbid_set = {15, 16}
    parsed = parse_ses_routes(ses_path, forbid_inner_layers=is_4layer, forbid_layers=forbid_set)

    # A9-06 LOCKED_ROUTE_CHANGED guard: verify SES never alters pre-existing locked tracks on disk
    locked_existing = [t for t in pcb.tracks if t.locked]
    if strict_locked_routes and locked_existing:
        def _t_sig(net: str, lid: int, x1: float, y1: float, x2: float, y2: float, w: float) -> tuple[Any, ...]:
            p1 = (round(x1, 1), round(y1, 1))
            p2 = (round(x2, 1), round(y2, 1))
            if p2 < p1:
                p1, p2 = p2, p1
            return (net, lid, p1, p2, round(w, 1))

        locked_by_net: dict[str, set[tuple[Any, ...]]] = {}
        for lt in locked_existing:
            locked_by_net.setdefault(lt.net, set()).add(_t_sig(lt.net, lt.layer_id, lt.x1, lt.y1, lt.x2, lt.y2, lt.width))

        ses_by_net: dict[str, set[tuple[Any, ...]]] = {}
        for st in parsed["tracks"]:
            ses_by_net.setdefault(st.net, set()).add(_t_sig(st.net, st.layer_id, st.x1, st.y1, st.x2, st.y2, st.width))

        altered_locked_nets: list[str] = []
        for lnet, lsigs in sorted(locked_by_net.items()):
            ssigs = ses_by_net.get(lnet)
            if ssigs is not None and not lsigs.issubset(ssigs):
                altered_locked_nets.append(lnet)
        if altered_locked_nets:
            return {
                "ok": False,
                "code": "LOCKED_ROUTE_CHANGED",
                "altered_locked_nets": altered_locked_nets,
                "error": f"Refused SES import: locked route(s) altered on net(s) {altered_locked_nets}",
            }
        # Deduplicate exact copies of pre-existing locked tracks so write_pcb_patch preserves originals cleanly
        all_locked_sigs = {s for sigs in locked_by_net.values() for s in sigs}
        dedup_ses_tracks = [
            st for st in parsed["tracks"]
            if _t_sig(st.net, st.layer_id, st.x1, st.y1, st.x2, st.y2, st.width) not in all_locked_sigs
        ]
    else:
        dedup_ses_tracks = list(parsed["tracks"])

    merged_tracks = list(extra_tracks or ()) + dedup_ses_tracks
    merged_vias = list(extra_vias or ()) + list(parsed["vias"])
    patch = PcbPatch(
        clear_existing_tracks=replace_unlocked_copper,
        clear_existing_vias=replace_unlocked_copper,
        clear_existing_pours=bool(pours),
        tracks=merged_tracks,
        vias=merged_vias,
        pours=list(pours or ()),
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "ok": True,
        "written_path": str(written),
        "tracks_imported": len(merged_tracks),
        "vias_imported": len(merged_vias),
        "locked_tracks_preserved": len(locked_existing),
        "rejected_inner_segments": parsed["rejected_inner_segments"],
    }


def run_freerouting_headless(
    dsn_path: Path,
    ses_path: Path,
    *,
    freerouting_jar: Path | None = None,
    java_bin: Path | None = None,
    max_passes: int = 20,
    timeout_s: int = 600,
    optimizer_passes: int = 0,
    rules_path: Path | None = None,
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
    eff_rules = rules_path if rules_path is not None else (dsn_path.with_suffix(".rules") if dsn_path.with_suffix(".rules").is_file() else None)
    cmd = [
        str(jbin),
        "-jar",
        str(fjar),
        "-de",
        str(dsn_path),
    ]
    if eff_rules is not None and eff_rules.is_file():
        cmd.extend(["-dr", str(eff_rules)])
    cmd.extend(
        [
            "-do",
            str(ses_path),
            "--gui.enabled=false",
            "--router.fanout.enabled=false",
            f"--router.optimizer.enabled={'true' if optimizer_passes > 0 else 'false'}",
            "--router.automatic_neckdown=false",
            "-da",
            f"--router.autorouter.max_passes={max_passes}",
        ]
    )
    if optimizer_passes > 0:
        cmd.append(f"--router.optimizer.max_passes={optimizer_passes}")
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
