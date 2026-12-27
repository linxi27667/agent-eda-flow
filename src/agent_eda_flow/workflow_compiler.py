"""Cross-Tier Human-AI Co-Design & Dumb-Model-Proof Workflow Compiler (`v0.9.0`).

Distills 446-part 4-layer industrial control board (`STM32F407ZET6 + EG800AK 4G/GNSS + LAN8720A
+ PN532 NFC + 10x Opto DI + 6x 24V PMOS DO + 4x 220VAC Relays`) human-in-the-loop collaboration
into deterministic, zero-IQ-required compilers so even smaller/weaker LLMs produce Principal-
Hardware-Engineer-grade boards:

  1. Graph-Coloring Isomorphic N-Channel Detector (`discover_isomorphic_channels`):
     Automatically discovers repetitive subcircuit slices (`10x Optos`, `6x PMOS drivers`,
     `4x Relays`, multi-channel ADC/LEDs) with 1-to-1 satellite role alignment.
  2. Macro 2D Floorplan & ASCII Diagram Compiler (`compile_board_architecture`):
     Classifies components into functional zones around the MCU's 4 physical sides, detects
     already-hand-placed "Golden Seed" islands, generates a 2D ASCII floorplan table, and
     synthesizes a starter `board-plan` + `channel_arrays` manifest.
  3. Golden-Seed Channel Matrix Cloner & Rigid-Island Transformer (`clone_channel_array_file`):
     Stamps a human-placed or expert-tuned `Channel 0` micro-layout `(dx, dy, d_angle)` — AND
     optionally its hand-routed artisan copper tracks & vias! — across `1xN`, `Nx1`, or `RxC`
     (`2x3`) grids with automatic per-channel net remapping, plus rigid-body `(dx, dy)` shifts
     for hand-crafted modules (`CAN`, `RS485`, `Power`).
  4. Cross-Domain Symmetric Peripheral Port Untangler (`discover_symmetric_port_swaps`):
     Detects crossed PCB ratsnests on electrically symmetric non-MCU pin/net pairs (differential
     RF balun `TX1 <-> TX2`, relay dry-contact `NO <-> COM`, homogeneous driver arrays).
  5. 6-Wave Human-AI Co-Routing Planner (`build_staged_coroute_plan`):
     Decomposes daunting 240-net boards into 6 deterministic, human-verifiable waves with exact
     stackup impedance widths and `Channel 0 -> N` copper cloning.
  6. 9-Stage Dumb-Model-Proof State Machine Gatekeeper (`evaluate_workflow_gates`):
     Inspects live `.eprj3 / .epro2` artifacts, blocks premature stage jumps, and emits exact
     next CLI/MCP commands for weak models.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
    points_bbox,
)
from .pcb_audit import audit_pcb_file, is_hv_net_name
from .pcb_metrics import discover_crystal_clusters
from .pcb_writer import PcbPatch, PlacementUpdate, TrackSpec, ViaSpec, write_pcb_patch
from .sch_engine import parse_schematics_from_docs
from .si_pi_engine import JLCPCB_STACKUPS, build_stackup_design_profile

GLOBAL_RAIL_RE = re.compile(
    r"^(GND|AGND|PGND|DGND|VSSA|VDDA.*|VCC.*|VDD.*|VPP.*|VBAT.*|VBUS.*|VIN.*|3V3|5V|12V|24V|1V8)$",
    re.IGNORECASE,
)
PASSIVE_PREFIX_RE = re.compile(r"^(R|C|L|D|F|LED|TVS|RV|FB)\d+$", re.IGNORECASE)
SEED_ANCHOR_RE = re.compile(r"^(U|Q|RLY|K|OC|ISO)\d+$", re.IGNORECASE)
RF_NET_RE = re.compile(r"(ANT_|^RF_|_RF$|GNSS|NFC_TX|BALUN)", re.IGNORECASE)
DIFF_CLK_NET_RE = re.compile(
    r"(USB_D[PMN]|ETH_T[XD][PN]|ETH_R[XD][PN]|RMII_|REF_CLK|CAN_[HL]|RS485_[AB]|HSE_|OSC_|XTAL)",
    re.IGNORECASE,
)
POWER_TRUNK_NET_RE = re.compile(
    r"(24V_OUT|VPP24V|VDD24V|VCC5V|VCC3V8|RELAY\d|SW\b|\$1N23)",
    re.IGNORECASE,
)


def _ref_prefix(ref: str) -> str:
    m = re.match(r"^([A-Za-z]+)", ref or "")
    return m.group(1).upper() if m else ""


def _ref_num(ref: str) -> int:
    m = re.search(r"(\d+)$", ref or "")
    return int(m.group(1)) if m else 999999


def _segments_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    """Strict 2D proper segment intersection (excluding shared endpoints)."""
    if (
        math.hypot(a1[0] - b1[0], a1[1] - b1[1]) < 1.0
        or math.hypot(a1[0] - b2[0], a1[1] - b2[1]) < 1.0
        or math.hypot(a2[0] - b1[0], a2[1] - b1[1]) < 1.0
        or math.hypot(a2[0] - b2[0], a2[1] - b2[1]) < 1.0
    ):
        return False

    def ccw(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float]) -> float:
        return (p2[0] - p1[0]) * (p3[1] - p1[1]) - (p2[1] - p1[1]) * (p3[0] - p1[0])

    d1 = ccw(a1, a2, b1)
    d2 = ccw(a1, a2, b2)
    d3 = ccw(b1, b2, a1)
    d4 = ccw(b1, b2, a2)
    return (d1 * d2 < -1e-6) and (d3 * d4 < -1e-6)


@dataclass(frozen=True)
class ChannelSlice:
    index: int
    anchor_ref: str
    members: tuple[str, ...]  # ordered identically across all slices by canonical topological role!
    role_map: dict[str, str]  # role_key -> designator


def discover_isomorphic_channels(
    enet: dict[str, Any],
    pcb: ParsedPcb | None = None,
    *,
    min_channels: int = 3,
) -> list[dict[str, Any]]:
    """Discover N-channel isomorphic subcircuits (`10x Opto`, `6x PMOS`, `4x Relay`, etc.) via netlist graph coloring."""
    raw_comps = enet.get("components") or {}
    comps: dict[str, dict[str, Any]] = {}
    if isinstance(raw_comps, list):
        for item in raw_comps:
            d = str(item.get("designator") or "")
            if d:
                comps[d] = item
    elif isinstance(raw_comps, dict):
        for k, item in raw_comps.items():
            d = str(item.get("designator") or k)
            comps[d] = item

    # Build net -> [(ref, pin_num)] adjacency from enet (or fallback to pcb pads)
    net_pins: dict[str, list[tuple[str, str]]] = {}
    comp_pin_nets: dict[str, dict[str, str]] = {}
    raw_nets = enet.get("nets") or {}
    if isinstance(raw_nets, dict) and raw_nets:
        for net_name, pins in raw_nets.items():
            if not net_name:
                continue
            plist = pins.get("pins", []) if isinstance(pins, dict) else (pins if isinstance(pins, list) else [])
            for p in plist:
                if isinstance(p, dict):
                    r = str(p.get("ref") or p.get("designator") or p.get("component") or "")
                    pn = str(p.get("pin") or p.get("number") or "")
                elif isinstance(p, str) and "." in p:
                    r, pn = p.split(".", 1)
                else:
                    continue
                if r in comps:
                    net_pins.setdefault(net_name, []).append((r, pn))
                    comp_pin_nets.setdefault(r, {})[pn] = net_name
    elif pcb is not None:
        for r, pc in pcb.components.items():
            comps.setdefault(r, {"designator": r, "mpn": pc.mpn, "footprint": pc.footprint_name, "value": pc.value})
            for pad in pc.pads:
                if pad.net:
                    net_pins.setdefault(pad.net, []).append((r, pad.num))
                    comp_pin_nets.setdefault(r, {})[pad.num] = pad.net

    def _part_sig(ref: str) -> str:
        c = comps.get(ref) or {}
        p = _ref_prefix(ref)
        mpn = str(c.get("mpn") or c.get("device") or c.get("value") or "").strip().upper()
        fp = str(c.get("footprint") or "").strip().upper()
        if pcb and ref in pcb.components:
            pc = pcb.components[ref]
            mpn = mpn or pc.mpn.upper() or pc.value.upper()
            fp = fp or pc.footprint_name.upper()
            pcount = len(pc.pads)
        else:
            pcount = len(comp_pin_nets.get(ref, {}))
        return f"{p}:{mpn or fp}:{pcount}"

    # Group candidate channel-anchor parts (U/Q/RLY with 3..8 pins, identical signature, count >= min_channels)
    anchor_buckets: dict[str, list[str]] = {}
    for ref in sorted(comps, key=lambda x: (_ref_prefix(x), _ref_num(x))):
        if not SEED_ANCHOR_RE.match(ref):
            continue
        pcount = len(pcb.components[ref].pads) if (pcb and ref in pcb.components) else len(comp_pin_nets.get(ref, {}))
        if pcount < 3 or pcount > 8:
            continue
        anchor_buckets.setdefault(_part_sig(ref), []).append(ref)

    all_anchors = {r for grp in anchor_buckets.values() if len(grp) >= min_channels for r in grp}
    claimed_parts: set[str] = set()
    groups_out: list[dict[str, Any]] = []

    # Sort larger pin-count / larger channel-count anchors first (e.g. Relays & Optos & PMOS before small NPN helpers!)
    sorted_buckets = sorted(
        ((sig, refs) for sig, refs in anchor_buckets.items() if len(refs) >= min_channels),
        key=lambda item: (-len(item[1]), -(int(item[0].split(":")[-1]) if item[0].split(":")[-1].isdigit() else 0), item[0]),
    )

    for sig, anchor_refs in sorted_buckets:
        if any(a in claimed_parts for a in anchor_refs):
            continue

        slices: list[ChannelSlice] = []
        for idx, anc in enumerate(sorted(anchor_refs, key=_ref_num)):
            role_map: dict[str, str] = {"ANCHOR": anc}
            frontier = [(anc, "ANCHOR")]
            visited = {anc}
            # 2-hop private-net BFS to collect channel-dedicated passives & sub-transistors (e.g. PMOS + NPN driver!)
            for hop in range(1, 3):
                next_frontier: list[tuple[str, str]] = []
                for cur_ref, cur_role in frontier:
                    for pnum, nname in sorted(comp_pin_nets.get(cur_ref, {}).items()):
                        if not nname or GLOBAL_RAIL_RE.match(nname):
                            continue
                        peers = net_pins.get(nname, [])
                        # Private channel net: fanout <= 5 and touches no OTHER anchor from the same bucket
                        if len(peers) > 5:
                            continue
                        if any(pr != anc and pr in anchor_refs for pr, _ in peers):
                            continue
                        for peer_ref, peer_pin in sorted(peers, key=lambda x: (_ref_prefix(x[0]), _ref_num(x[0]))):
                            if peer_ref in visited or peer_ref in claimed_parts:
                                continue
                            # Never swallow MCUs, multi-channel ICs (>8 pins), or big multi-channel connectors (>3 pins)
                            peer_pcount = (
                                len(pcb.components[peer_ref].pads)
                                if (pcb and peer_ref in pcb.components)
                                else len(comp_pin_nets.get(peer_ref, {}))
                            )
                            if peer_pcount > 6:
                                continue
                            if _ref_prefix(peer_ref) in {"CN", "J"} and peer_pcount > 2:
                                continue
                            if not (PASSIVE_PREFIX_RE.match(peer_ref) or _ref_prefix(peer_ref) == "Q"):
                                continue
                            base_role = f"H{hop}_{cur_role}.P{pnum}->{_part_sig(peer_ref)}.P{peer_pin}"
                            role_key = base_role
                            dup = 2
                            while role_key in role_map:
                                role_key = f"{base_role}#{dup}"
                                dup += 1
                            role_map[role_key] = peer_ref
                            visited.add(peer_ref)
                            if peer_ref not in all_anchors or _ref_prefix(peer_ref) == "Q":
                                next_frontier.append((peer_ref, role_key))
                frontier = next_frontier

            ordered_roles = sorted(role_map.keys())
            members = tuple(role_map[rk] for rk in ordered_roles)
            slices.append(ChannelSlice(index=idx, anchor_ref=anc, members=members, role_map=role_map))

        # Keep roles common across >= 80% of slices so channel templates are clean
        if len(slices) < min_channels:
            continue
        common_roles = set(slices[0].role_map.keys())
        for sl in slices[1:]:
            common_roles &= set(sl.role_map.keys())
        if len(common_roles) < 2:
            continue

        ordered_common = ["ANCHOR"] + sorted(r for r in common_roles if r != "ANCHOR")
        for sl in slices:
            for rk in ordered_common:
                claimed_parts.add(sl.role_map[rk])

        # Recommend array geometry (`1xN` row for >=8 channels, `2x3` matrix for 6 channels, `Nx1` col for <=4 relays)
        cnt = len(slices)
        pref = _ref_prefix(slices[0].anchor_ref)
        if pref in {"RLY", "K"}:
            rec_grid = {"rows": cnt, "cols": 1, "pattern": f"{cnt}x1_vertical_column"}
        elif cnt == 6 and len(ordered_common) >= 6:
            rec_grid = {"rows": 2, "cols": 3, "pattern": "2x3_compact_matrix"}
        else:
            rec_grid = {"rows": 1, "cols": cnt, "pattern": f"1x{cnt}_horizontal_strip"}

        groups_out.append(
            {
                "group_id": f"ARRAY_{pref}_{slices[0].anchor_ref}_x{cnt}",
                "signature": sig,
                "channel_count": cnt,
                "parts_per_channel": len(ordered_common),
                "total_parts": cnt * len(ordered_common),
                "recommended_grid": rec_grid,
                "roles": ordered_common,
                "channels": [
                    {
                        "channel_index": sl.index,
                        "anchor": sl.anchor_ref,
                        "members": [sl.role_map[rk] for rk in ordered_common],
                        "role_bindings": {rk: sl.role_map[rk] for rk in ordered_common},
                    }
                    for sl in slices
                ],
            }
        )

    return groups_out


def discover_symmetric_port_swaps(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Detect crossed PCB ratsnests on symmetric non-MCU port pairs (`TX1<->TX2` RF balun, Relay `NO<->COM` dry contacts)."""
    net_pads: dict[str, list[tuple[str, str, float, float]]] = {}
    for ref, comp in pcb.components.items():
        for p in comp.pads:
            if p.net and not GLOBAL_RAIL_RE.match(p.net):
                net_pads.setdefault(p.net, []).append((ref, p.num, p.x, p.y))

    recommendations: list[dict[str, Any]] = []

    # 1. Relay dry-contact 2-wire uncrossing (`RLY*` 2 HV contact pins <-> 2P terminal `CN*`)
    for ref, comp in sorted(pcb.components.items()):
        if not _ref_prefix(ref).startswith("RLY"):
            continue
        contact_edges: list[tuple[str, str, tuple[float, float], str, str, tuple[float, float]]] = []
        for p in comp.pads:
            if not p.net or GLOBAL_RAIL_RE.match(p.net) or "COIL" in p.net.upper():
                continue
            peers = [(r, pn, x, y) for r, pn, x, y in net_pads.get(p.net, []) if r != ref and _ref_prefix(r) in {"CN", "J"}]
            if len(peers) == 1:
                cr, cpn, cx, cy = peers[0]
                contact_edges.append((p.num, p.net, (p.x, p.y), cr, cpn, (cx, cy)))
        if len(contact_edges) == 2 and contact_edges[0][3] == contact_edges[1][3]:
            p1, n1, a1, cr, cp1, b1 = contact_edges[0]
            p2, n2, a2, _, cp2, b2 = contact_edges[1]
            if _segments_intersect(a1, b1, a2, b2):
                recommendations.append(
                    {
                        "kind": "SYMMETRIC_DRY_CONTACT_SWAP",
                        "component": ref,
                        "peer_connector": cr,
                        "swap_pins": [f"{ref}.{p1}", f"{ref}.{p2}"],
                        "swap_nets": [n1, n2],
                        "reason": f"Non-polar dry-contact pair {ref} -> {cr} crosses in PCB space; swapping {cr}.{cp1}<->{cr}.{cp2} eliminates 220VAC layer change.",
                    }
                )

    # 2. Differential / Dual-TX Balun symmetric launch pairs (`TX1/TX2`, `OUT_P/OUT_N`)
    for ref, comp in sorted(pcb.components.items()):
        if _ref_prefix(ref) != "U":
            continue
        tx_pads = [
            p
            for p in comp.pads
            if p.net and re.search(r"(TX[12]|RF_[PN]|ANT_[12]|BALUN_[12])", p.net, re.IGNORECASE)
        ]
        if len(tx_pads) == 2:
            e_list = []
            for p in tx_pads:
                peers = [(r, pn, x, y) for r, pn, x, y in net_pads.get(p.net, []) if r != ref]
                if peers:
                    # Pick nearest inductor/cap launch pad
                    peers.sort(key=lambda item: math.hypot(item[2] - p.x, item[3] - p.y))
                    e_list.append((p, peers[0]))
            if len(e_list) == 2:
                (p1, t1), (p2, t2) = e_list
                if _segments_intersect((p1.x, p1.y), (t1[2], t1[3]), (p2.x, p2.y), (t2[2], t2[3])):
                    recommendations.append(
                        {
                            "kind": "SYMMETRIC_DIFF_BALUN_SWAP",
                            "component": ref,
                            "swap_pins": [f"{ref}.{p1.num}", f"{ref}.{p2.num}"],
                            "swap_nets": [p1.net, p2.net],
                            "reason": f"Symmetric differential RF/Balun outputs {p1.net} and {p2.net} cross at {ref} neck; swapping ports enables 100% single-layer zero-via RF symmetry.",
                        }
                    )

    return recommendations


def _classify_zone(ref: str, comp: PcbComponent) -> str:
    u_ref = ref.upper()
    blob = f"{u_ref} {comp.mpn} {comp.value} {comp.footprint_name} {' '.join(p.net for p in comp.pads)}".upper()
    if u_ref.startswith(("TP1", "TP2", "TP3", "TP4", "MARK")) and len(comp.pads) <= 1:
        return "MECHANICAL_FIDUCIAL"
    if any(k in blob for k in ("RLY", "220V", "RELAY")) and not u_ref.startswith("U3"):
        return "HV_RELAY_220V"
    if any(k in blob for k in ("ETH_", "RMII", "LAN8720", "HR911105")):
        return "ETHERNET_LAN"
    if any(k in blob for k in ("NFC_", "PN532", "27.12M")):
        return "NFC_RF"
    if any(k in blob for k in ("EG800", "USIM", "4G_", "ANT_MAIN", "ANT_GNSS", "VCC3V8")):
        return "CELLULAR_4G_GNSS"
    if any(k in blob for k in ("CAN_", "SN65HVD", "RS485", "THVD1410")):
        return "INDUSTRIAL_BUS_CAN_485"
    if any(k in blob for k in ("INPUT_SW", "EL357", "PC817")):
        return "OPTO_DIGITAL_INPUT"
    if any(k in blob for k in ("24V_OUT", "IRFR5305", "MMBT5551", "MCU_OUTPUT")):
        return "HIGHSIDE_24V_OUTPUT"
    if any(k in blob for k in ("LM358", "ADC", "VDDA")):
        return "ANALOG_ADC"
    if any(k in blob for k in ("STM32", "GD32", "ESP32", "MCU_HSE", "SWDIO", "VCAP")):
        return "MCU_CORE"
    if any(k in blob for k in ("TPS54", "ME6217", "AMS1117", "MIC29302", "VPP24V", "24V_EXT")):
        return "POWER_24V_TREE"
    return "AUX_PERIPHERAL"


def render_ascii_floorplan(zones: dict[str, list[str]], mcu_ref: str = "U3") -> str:
    """Render an Image-1 style 2D spatial ASCII floorplan table so humans & dumb LLMs align on macro topology."""
    def _fmt(z: str, label: str) -> str:
        cnt = len(zones.get(z, []))
        sample = ",".join(zones.get(z, [])[:3])
        return f"[{label}: {cnt}p ({sample})]" if cnt else f"[{label}: 0p]"

    lines = [
        "+--------------------------------------------------------------------------------------------------+",
        f"| {_fmt('POWER_24V_TREE', '左上 电源树'):30s} | {_fmt('CELLULAR_4G_GNSS', '上中 4G+GNSS射频'):30s} | {_fmt('ETHERNET_LAN', '右上 百兆LAN网口'):28s} |",
        "+--------------------------------+--------------------------------+--------------------------------+",
        f"| {_fmt('INDUSTRIAL_BUS_CAN_485', '左中 CAN/RS485总线'):30s} | {_fmt('MCU_CORE', f'中央主控 {mcu_ref} 四边零交叉'):30s} | {_fmt('HIGHSIDE_24V_OUTPUT', '右中 24V高边输出阵'):28s} |",
        "+--------------------------------+--------------------------------+--------------------------------+",
        f"| {_fmt('NFC_RF', '左下 NFC巴伦射频'):30s} | {_fmt('ANALOG_ADC', '下左 ADC') + ' ' + _fmt('OPTO_DIGITAL_INPUT', '下中 光耦阵'):30s} | {_fmt('HV_RELAY_220V', '右下 220V铣槽孤岛'):28s} |",
        "+--------------------------------------------------------------------------------------------------+",
    ]
    return "\n".join(lines)


def compile_board_architecture(
    project_path: Path,
    *,
    stackup_code: str = "JLC04161H-7628",
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Analyze a schematic/PCB project and compile a dumb-model-proof macro architecture + starter `board-plan`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    enet = extract_enet_from_project(project_path)
    bx1, by1, bx2, by2 = pcb.board_bbox

    zones: dict[str, list[str]] = {}
    on_board_refs: list[str] = []
    off_board_refs: list[str] = []
    for ref, comp in sorted(pcb.components.items()):
        z = _classify_zone(ref, comp)
        zones.setdefault(z, []).append(ref)
        if bx1 <= comp.x <= bx2 and by1 <= comp.y <= by2:
            on_board_refs.append(ref)
        else:
            off_board_refs.append(ref)

    channels = discover_isomorphic_channels(enet, pcb)
    sym_swaps = discover_symmetric_port_swaps(pcb)
    si_profile = build_stackup_design_profile(stackup_code)

    # Detect human-placed "Golden Seed" zones (zones where >= 80% of components are already placed inside board outline!)
    human_seeded_zones = [
        z
        for z, refs in sorted(zones.items())
        if refs and sum(1 for r in refs if r in on_board_refs) >= max(1, int(math.ceil(0.8 * len(refs))))
    ]

    mcu_candidates = [
        r for r in zones.get("MCU_CORE", []) if r.upper().startswith("U") and len(pcb.components[r].pads) >= 28
    ]
    mcu_ref = mcu_candidates[0] if mcu_candidates else "U1"

    anchor_candidates = [
        r
        for r in on_board_refs
        if r.upper().startswith(("CN", "J", "TP1", "TP2", "TP3", "TP4", "MARK", "RLY"))
        and int(round(pcb.components[r].angle)) % 90 == 0
        and bx1 < pcb.components[r].x < bx2
        and by1 < pcb.components[r].y < by2
    ]

    # Do not freeze synthetic unplaced-grid connectors as locked anchors when they overlap
    # each other or cluster inside the board interior instead of along board edges.
    def _anchor_pair_overlaps(ra: str, rb: str, margin: float = 5.0) -> bool:
        ba = pcb.components[ra].bbox
        bb = pcb.components[rb].bbox
        ox = min(ba[2] + margin, bb[2] + margin) - max(ba[0] - margin, bb[0] - margin)
        oy = min(ba[3] + margin, bb[3] + margin) - max(ba[1] - margin, bb[1] - margin)
        return ox > 0.0 and oy > 0.0

    has_overlapping_anchors = any(
        _anchor_pair_overlaps(anchor_candidates[i], anchor_candidates[j])
        for i in range(len(anchor_candidates))
        for j in range(i + 1, len(anchor_candidates))
    )
    interior_anchor_count = sum(
        1
        for r in anchor_candidates
        if min(
            pcb.components[r].x - bx1,
            bx2 - pcb.components[r].x,
            pcb.components[r].y - by1,
            by2 - pcb.components[r].y,
        )
        > 350.0
    )
    keep_starter_anchors = bool(anchor_candidates) and (not has_overlapping_anchors) and not (
        len(anchor_candidates) >= 2 and interior_anchor_count >= len(anchor_candidates) / 2.0
    )

    starter_board_plan = {
        "schema": "agent-eda-flow/board-plan/v1",
        "stackup": stackup_code,
        "fabrication": {
            "min_track_mil": 6.0,
            "copper_clearance_mil": 6.0,
            "edge_clearance_mil": 16.0,
            "min_drill_mil": 12.0,
            "min_hole_gap_mil": 10.0,
            "min_annular_ring_mil": 6.0,
            "source": {
                "url": "https://www.jlc.com/portal/vtechnology.html",
                "section": "Multilayer PCB free standard process",
                "basis": "JLCPCB 4-layer free standard capability (>=12/24 mil vias, >=6/6 mil trace/space)",
            },
        },
        "anchors": (
            [
                {
                    "ref": r,
                    "x": round(pcb.components[r].x, 2),
                    "y": round(pcb.components[r].y, 2),
                    "angle": int(round(pcb.components[r].angle)) % 360,
                }
                for r in anchor_candidates
            ]
            if keep_starter_anchors
            else []
        ),
        "proximity": [],
        "nets": [],
    }

    return {
        "board_title": pcb.title,
        "stackup": stackup_code,
        "board_size_mil": [round(bx2 - bx1, 2), round(by2 - by1, 2)],
        "component_total": len(pcb.components),
        "placed_on_board": len(on_board_refs),
        "unplaced_off_board": len(off_board_refs),
        "mcu_designator": mcu_ref,
        "controlled_impedance_mil": {
            "rf_50ohm_cpwg_mil": si_profile["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"],
            "rf_50ohm_microstrip_mil": si_profile["rf_50ohm_microstrip"]["solved_width_mil"],
            "usb_90ohm_diff_width_mil": si_profile["usb_90ohm_diff_7mil_space"]["solved_width_mil"],
            "eth_can_100ohm_diff_width_mil": si_profile["eth_can_100ohm_diff_8mil_space"]["solved_width_mil"],
        },
        "zones": {k: {"count": len(v), "designators": v} for k, v in sorted(zones.items())},
        "human_seeded_zones": human_seeded_zones,
        "crystal_clusters": audit_crystal_sandwich_order(pcb),
        "isomorphic_channel_arrays": channels,
        "symmetric_port_swap_candidates": sym_swaps,
        "ascii_floorplan": render_ascii_floorplan(zones, mcu_ref=mcu_ref),
        "starter_board_plan": starter_board_plan,
    }


def audit_crystal_sandwich_order(pcb: ParsedPcb) -> list[dict[str, Any]]:
    """Audit whether every passive crystal cluster obeys ST `AN2867` Inline Back-to-Back Pi-Sandwich geometry:

      - `inline_order_ok`: both load capacitors `C_L1, C_L2` sit BETWEEN the parent IC's `OSC_IN/OUT` pins and `X`
        (preventing the `IC -> X -> C_L` open-stub anti-pattern!);
      - `outward_gnd_ok`: both `C_L1` and `C_L2` have their `GND` pads pointing OUTWARD away from the centerline.
    """
    results: list[dict[str, Any]] = []
    for cl in discover_crystal_clusters(pcb):
        if cl["kind"] != "passive_pi_sandwich":
            results.append({**cl, "inline_order_ok": True, "outward_gnd_ok": True})
            continue
        pic = cl.get("parent_ic")
        xdes = cl["xtal"]
        if not pic or pic not in pcb.components or xdes not in pcb.components:
            results.append({**cl, "inline_order_ok": False, "outward_gnd_ok": False})
            continue
        ic_c = pcb.components[pic]
        x_c = pcb.components[xdes]
        ic_net_a = cl.get("ic_net_a") or cl["net_a"]
        ic_net_b = cl.get("ic_net_b") or cl["net_b"]
        pa = next(((p.x, p.y) for p in ic_c.pads if p.net == ic_net_a), None)
        pb = next(((p.x, p.y) for p in ic_c.pads if p.net == ic_net_b), None)
        if pa is None or pb is None:
            results.append({**cl, "inline_order_ok": False, "outward_gnd_ok": False})
            continue
        mx, my = 0.5 * (pa[0] + pb[0]), 0.5 * (pa[1] + pb[1])
        dist_x = math.hypot(x_c.x - mx, x_c.y - my)

        inline_ok = True
        outward_gnd_ok = True
        for osc_net, cap_ref in ((cl["net_a"], cl.get("cap_a")), (cl["net_b"], cl.get("cap_b"))):
            if not cap_ref or cap_ref not in pcb.components:
                continue
            cc = pcb.components[cap_ref]
            if math.hypot(cc.x - mx, cc.y - my) > dist_x + 5.0:
                inline_ok = False
            psig = next(((p.x, p.y) for p in cc.pads if p.net == osc_net), None)
            pgnd = next(((p.x, p.y) for p in cc.pads if p.net and p.net != osc_net), None)
            if psig and pgnd:
                # Signal pad must sit closer to the IC->X centerline segment than the GND pad!
                vx, vy = x_c.x - mx, x_c.y - my
                vlen = math.hypot(vx, vy) or 1.0
                d_sig = abs((psig[0] - mx) * (-vy) + (psig[1] - my) * vx) / vlen
                d_gnd = abs((pgnd[0] - mx) * (-vy) + (pgnd[1] - my) * vx) / vlen
                if d_sig > d_gnd + 2.0:
                    outward_gnd_ok = False
        results.append(
            {
                **cl,
                "inline_order_ok": inline_ok,
                "outward_gnd_ok": outward_gnd_ok,
            }
        )
    return results


def _rotate_xy(dx: float, dy: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return (dx * ca - dy * sa, dx * sa + dy * ca)


def clone_channel_array_file(
    project_path: Path,
    *,
    out_path: Path | None = None,
    pcb_title: str | None = None,
    group_id: str | None = None,
    anchor_seed: str | None = None,
    rows: int | None = None,
    cols: int | None = None,
    pitch_x_mil: float = 200.0,
    pitch_y_mil: float = -500.0,
    copy_copper: bool = True,
) -> dict[str, Any]:
    """Stamp `Channel 0`'s human/expert micro-layout (and optionally its routed copper tracks & vias!) onto `Channels 1..N-1`."""
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    enet = extract_enet_from_project(project_path)
    groups = discover_isomorphic_channels(enet, pcb, min_channels=2)
    if not groups:
        raise ValueError("No isomorphic multi-channel subcircuits detected in project")

    chosen = None
    for g in groups:
        if group_id and g["group_id"] == group_id:
            chosen = g
            break
        if anchor_seed and any(ch["anchor"] == anchor_seed for ch in g["channels"]):
            chosen = g
            break
    if chosen is None:
        chosen = groups[0]

    channels = chosen["channels"]
    master_ch = channels[0]
    if anchor_seed:
        for ch in channels:
            if ch["anchor"] == anchor_seed:
                master_ch = ch
                break

    n_ch = len(channels)
    r_cnt = rows or int(chosen["recommended_grid"]["rows"])
    c_cnt = cols or int(chosen["recommended_grid"]["cols"])
    if r_cnt * c_cnt < n_ch:
        r_cnt, c_cnt = 1, n_ch

    master_anc = pcb.components[master_ch["anchor"]]
    master_idx = int(master_ch["channel_index"])
    m_row, m_col = divmod(master_idx, c_cnt)

    # Record Channel-0 relative component offsets & net mapping `(role, pin_num) -> net_name`
    rel_geom: dict[str, tuple[float, float, float, int]] = {}
    master_net_to_role_pin: dict[str, tuple[str, str]] = {}
    for role_k, m_ref in master_ch["role_bindings"].items():
        mc = pcb.components[m_ref]
        rel_geom[role_k] = (mc.x - master_anc.x, mc.y - master_anc.y, mc.angle - master_anc.angle, mc.layer_id)
        for p in mc.pads:
            if p.net and not GLOBAL_RAIL_RE.match(p.net):
                master_net_to_role_pin.setdefault(p.net, (role_k, p.num))

    # Collect master internal copper tracks & vias inside master bounding box (+35 mil margin)
    m_xs = [pcb.components[r].bbox[0] for r in master_ch["members"]] + [pcb.components[r].bbox[2] for r in master_ch["members"]]
    m_ys = [pcb.components[r].bbox[1] for r in master_ch["members"]] + [pcb.components[r].bbox[3] for r in master_ch["members"]]
    mbx0, mby0, mbx1, mby1 = min(m_xs) - 35.0, min(m_ys) - 35.0, max(m_xs) + 35.0, max(m_ys) + 35.0
    master_private_nets = set(master_net_to_role_pin.keys())

    master_tracks = [
        t
        for t in pcb.tracks
        if (t.net in master_private_nets or GLOBAL_RAIL_RE.match(t.net))
        and mbx0 <= min(t.x1, t.x2)
        and max(t.x1, t.x2) <= mbx1
        and mby0 <= min(t.y1, t.y2)
        and max(t.y1, t.y2) <= mby1
    ]
    master_vias = [
        v
        for v in pcb.vias
        if (v.net in master_private_nets or GLOBAL_RAIL_RE.match(v.net))
        and mbx0 <= v.x <= mbx1
        and mby0 <= v.y <= mby1
    ]

    placements_patch: dict[str, PlacementUpdate] = {}
    cloned_tracks: list[TrackSpec] = []
    cloned_vias: list[ViaSpec] = []

    for ch in channels:
        c_idx = int(ch["channel_index"])
        if ch["anchor"] == master_ch["anchor"]:
            continue
        r_i, c_i = divmod(c_idx, c_cnt)
        shift_x = (c_i - m_col) * pitch_x_mil
        shift_y = (r_i - m_row) * pitch_y_mil
        target_anc_x = master_anc.x + shift_x
        target_anc_y = master_anc.y + shift_y

        # Build target channel `(role, pin_num) -> target_net` table for copper net remapping
        role_pin_to_target_net: dict[tuple[str, str], str] = {}
        for role_k, t_ref in ch["role_bindings"].items():
            dx, dy, dang, lid = rel_geom[role_k]
            placements_patch[t_ref] = PlacementUpdate(
                x=round(target_anc_x + dx, 3),
                y=round(target_anc_y + dy, 3),
                angle=(master_anc.angle + dang) % 360.0,
                layer_id=lid,
            )
            for p in pcb.components[t_ref].pads:
                if p.net:
                    role_pin_to_target_net[(role_k, p.num)] = p.net

        if copy_copper:
            for tr in master_tracks:
                if GLOBAL_RAIL_RE.match(tr.net):
                    t_net = tr.net
                else:
                    rp = master_net_to_role_pin.get(tr.net)
                    t_net = role_pin_to_target_net.get(rp, "") if rp else ""
                if not t_net:
                    continue
                cloned_tracks.append(
                    TrackSpec(
                        net=t_net,
                        layer_id=tr.layer_id,
                        x1=round(tr.x1 + shift_x, 3),
                        y1=round(tr.y1 + shift_y, 3),
                        x2=round(tr.x2 + shift_x, 3),
                        y2=round(tr.y2 + shift_y, 3),
                        width=tr.width,
                        locked=tr.locked,
                    )
                )
            for v in master_vias:
                if GLOBAL_RAIL_RE.match(v.net):
                    v_net = v.net
                else:
                    rp = master_net_to_role_pin.get(v.net)
                    v_net = role_pin_to_target_net.get(rp, "") if rp else ""
                if not v_net:
                    continue
                cloned_vias.append(
                    ViaSpec(
                        net=v_net,
                        x=round(v.x + shift_x, 3),
                        y=round(v.y + shift_y, 3),
                        via_d=v.via_d,
                        hole_d=v.hole_d,
                    )
                )

    patch = PcbPatch(placements=placements_patch, tracks=cloned_tracks, vias=cloned_vias)
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=pcb.uuid)
    return {
        "group_id": chosen["group_id"],
        "master_anchor": master_ch["anchor"],
        "grid": {"rows": r_cnt, "cols": c_cnt, "pitch_x_mil": pitch_x_mil, "pitch_y_mil": pitch_y_mil},
        "cloned_components": len(placements_patch),
        "cloned_tracks": len(cloned_tracks),
        "cloned_vias": len(cloned_vias),
        "output_path": str(written),
    }


def build_staged_coroute_plan(
    project_path: Path,
    *,
    stackup_code: str = "JLC04161H-7628",
    pcb_title: str | None = None,
) -> dict[str, Any]:
    """Partition all PCB nets into 6 human-AI co-routing waves so complex boards never rely on blind one-shot routing."""
    if stackup_code not in JLCPCB_STACKUPS:
        raise ValueError(f"Unknown stackup: {stackup_code}")
    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    enet = extract_enet_from_project(project_path)
    si = build_stackup_design_profile(stackup_code)

    channels = discover_isomorphic_channels(enet, pcb)
    channel_private_nets: set[str] = set()
    for grp in channels:
        ch_members = {m for ch in grp["channels"] for m in ch["members"]}
        for ref in ch_members:
            if ref in pcb.components:
                for p in pcb.components[ref].pads:
                    if p.net and not GLOBAL_RAIL_RE.match(p.net):
                        peers = {
                            oref
                            for oref, oc in pcb.components.items()
                            for op in oc.pads
                            if op.net == p.net
                        }
                        if peers <= ch_members:
                            channel_private_nets.add(p.net)

    waves: dict[str, list[str]] = {
        "W1_RF_50OHM_ZERO_STUB": [],
        "W2_DIFF_90_100OHM_AND_CLK": [],
        "W3_HV_220VAC_AND_24V_TRUNKS": [],
        "W4_CLONED_CHANNEL_ARRAYS": [],
        "W5_BUS_ESCAPE_RIVERS": [],
        "W6_PLANES_DOGBONES_AND_STITCH": [],
    }

    active_nets = sorted({p.net for c in pcb.components.values() for p in c.pads if p.net})
    for net in active_nets:
        if RF_NET_RE.search(net):
            waves["W1_RF_50OHM_ZERO_STUB"].append(net)
        elif DIFF_CLK_NET_RE.search(net):
            waves["W2_DIFF_90_100OHM_AND_CLK"].append(net)
        elif is_hv_net_name(net) or POWER_TRUNK_NET_RE.search(net):
            waves["W3_HV_220VAC_AND_24V_TRUNKS"].append(net)
        elif GLOBAL_RAIL_RE.match(net):
            waves["W6_PLANES_DOGBONES_AND_STITCH"].append(net)
        elif net in channel_private_nets:
            waves["W4_CLONED_CHANNEL_ARRAYS"].append(net)
        else:
            waves["W5_BUS_ESCAPE_RIVERS"].append(net)

    rf_w = round(float(si["rf_50ohm_cpwg_12mil_gap"]["solved_width_mil"]), 2)
    usb_w = round(float(si["usb_90ohm_diff_7mil_space"]["solved_width_mil"]), 2)
    eth_w = round(float(si["eth_can_100ohm_diff_8mil_space"]["solved_width_mil"]), 2)

    wave_specs = [
        {
            "wave": "W1_RF_50OHM_ZERO_STUB",
            "mode": "Human-reviewed straight collinear L1 microstrip -> LOCK",
            "width_mil": rf_w,
            "allowed_layers": [1],
            "net_count": len(waves["W1_RF_50OHM_ZERO_STUB"]),
            "nets": waves["W1_RF_50OHM_ZERO_STUB"],
            "rule": "0 vias, Stub = 0.0 mil (shunt DNP pads tangent on trace), solid L2_GND underneath.",
        },
        {
            "wave": "W2_DIFF_90_100OHM_AND_CLK",
            "mode": "Inline-TVS straight pass + 135-deg IC-side length tune (<=10 mil) -> LOCK",
            "width_mil": {"usb_90ohm": usb_w, "eth_can_100ohm": eth_w, "clk_guard": 10.0},
            "allowed_layers": [1, 2],
            "net_count": len(waves["W2_DIFF_90_100OHM_AND_CLK"]),
            "nets": waves["W2_DIFF_90_100OHM_AND_CLK"],
            "rule": "Never serpentine between connector and TVS; companion GND return via within 35 mil of any layer transition.",
        },
        {
            "wave": "W3_HV_220VAC_AND_24V_TRUNKS",
            "mode": "Mirrored L1+L4 60 mil 220VAC + 50~72 mil 24V surge entry -> LOCK",
            "width_mil": {"hv_220vac": 60.0, "vpp24v_entry": 72.0, "do_24v_out": 40.0},
            "allowed_layers": [1, 2],
            "net_count": len(waves["W3_HV_220VAC_AND_24V_TRUNKS"]),
            "nets": waves["W3_HV_220VAC_AND_24V_TRUNKS"],
            "rule": "Maintain >=100 mil (2.54 mm) 4-layer clearance to LV copper across milled slots; Kelvin-route 24V surge ground with 3x 28/14 mil vias.",
        },
        {
            "wave": "W4_CLONED_CHANNEL_ARRAYS",
            "mode": "Hand-route ONLY Master Channel 0 -> `agent-eda clone-channels --copy-copper` -> LOCK",
            "width_mil": 10.0,
            "allowed_layers": [1, 2],
            "net_count": len(waves["W4_CLONED_CHANNEL_ARRAYS"]),
            "nets": waves["W4_CLONED_CHANNEL_ARRAYS"],
            "channel_groups": [g["group_id"] for g in channels],
            "rule": "Eliminates 80% of manual routing work while guaranteeing 100% identical artisan trace geometry across all N channels.",
        },
        {
            "wave": "W5_BUS_ESCAPE_RIVERS",
            "mode": "L1-horizontal / L4-vertical octilinear river routing (L2/L3 strictly 0 signal tracks!)",
            "width_mil": 8.0,
            "allowed_layers": [1, 2],
            "net_count": len(waves["W5_BUS_ESCAPE_RIVERS"]),
            "nets": waves["W5_BUS_ESCAPE_RIVERS"],
            "rule": "DO NOT drop decoupling via cages before W5 closes! Run 4-step 45-deg chamfer cleanup immediately after W5.",
        },
        {
            "wave": "W6_PLANES_DOGBONES_AND_STITCH",
            "mode": "Inclusive inner power polygons (20~22 mil gap) + >=8 mil dam >=24/12 mil Dog-Bone vias + solid GND + Faraday stitch",
            "width_mil": 20.0,
            "allowed_layers": [1, *[lid for lid in active_copper_layers(pcb) if 15 <= lid <= 46], 2],
            "net_count": len(waves["W6_PLANES_DOGBONES_AND_STITCH"]),
            "nets": waves["W6_PLANES_DOGBONES_AND_STITCH"],
            "rule": "Every inner power via must satisfy zone.buffer(-18).contains(via); re-nudge silkscreen over new vias, then run `tapeout-signoff`.",
        },
    ]

    return {
        "board_title": pcb.title,
        "stackup": stackup_code,
        "total_nets": len(active_nets),
        "waves": wave_specs,
    }


def _canonical_project_root(project_path: Path) -> Path:
    """Resolve either an `.eprj3` file or project folder to the canonical project root directory."""
    p = project_path.resolve()
    if p.is_dir():
        return p
    if p.suffix.lower() == ".eprj3":
        return p.parent
    for parent in (p.parent, p.parent.parent):
        if any(parent.glob("*.eprj3")):
            return parent
    return p.parent


def _rect_union_area_in_box(
    target: tuple[float, float, float, float],
    rects: list[tuple[float, float, float, float]],
) -> float:
    """Compute exact 2D area of union of axis-aligned `rects` clipped to `target` box."""
    tx1, ty1, tx2, ty2 = target
    if tx2 <= tx1 or ty2 <= ty1:
        return 0.0
    clipped: list[tuple[float, float, float, float]] = []
    xs_set = {tx1, tx2}
    ys_set = {ty1, ty2}
    for rx1, ry1, rx2, ry2 in rects:
        cx1, cy1 = max(tx1, rx1), max(ty1, ry1)
        cx2, cy2 = min(tx2, rx2), min(ty2, ry2)
        if cx2 > cx1 and cy2 > cy1:
            clipped.append((cx1, cy1, cx2, cy2))
            xs_set.add(cx1)
            xs_set.add(cx2)
            ys_set.add(cy1)
            ys_set.add(cy2)
    if not clipped:
        return 0.0
    xs = sorted(xs_set)
    ys = sorted(ys_set)
    area = 0.0
    for i in range(len(xs) - 1):
        dx = xs[i + 1] - xs[i]
        if dx <= 0.0:
            continue
        mx = 0.5 * (xs[i] + xs[i + 1])
        for j in range(len(ys) - 1):
            dy = ys[j + 1] - ys[j]
            if dy <= 0.0:
                continue
            my = 0.5 * (ys[j] + ys[j + 1])
            if any(cx1 <= mx <= cx2 and cy1 <= my <= cy2 for cx1, cy1, cx2, cy2 in clipped):
                area += dx * dy
    return area


def _audit_keepout_region_coverage(
    actual_regions: list[Any],
    expected_regs: list[Any],
    *,
    min_coverage: float = 0.90,
) -> list[dict[str, Any]]:
    """Verify exact 2D keepout obligation coverage (layer, prohibit types, union geometry, and no duplicates)."""
    findings: list[dict[str, Any]] = []

    # 1. Detect duplicate identical keepout regions
    seen_geom: dict[tuple[Any, ...], list[str]] = {}
    for r in actual_regions:
        rb = tuple(round(float(v), 1) for v in r.bbox)
        pt_sig = tuple(sorted(str(t).upper() for t in (r.prohibit_types or [])))
        sig = (int(r.layer_id), rb, pt_sig)
        seen_geom.setdefault(sig, []).append(str(r.region_id))
    for (lid, rb, _pt), rids in sorted(seen_geom.items()):
        if len(rids) >= 2:
            findings.append(
                {
                    "code": "REGION_DUPLICATE",
                    "layer_id": lid,
                    "bbox": list(rb),
                    "count": len(rids),
                    "region_ids": rids,
                    "message": f"Duplicate keepout region on layer {lid} at {rb} repeated {len(rids)} times",
                }
            )

    if not expected_regs:
        return findings

    # 2. Verify every required keepout obligation is covered >= min_coverage on required layer & prohibit types
    used_actual_ids: set[str] = set()
    for exp in expected_regs:
        exp_bbox = points_bbox(exp.polygon)
        ex1, ey1, ex2, ey2 = exp_bbox
        exp_area = max(0.0, (ex2 - ex1) * (ey2 - ey1))
        if exp_area <= 1e-6:
            continue
        exp_layer = int(exp.layer_id)
        exp_pts = {str(t).upper() for t in (exp.prohibit_types or [])}
        exp_name = str(getattr(exp, "name", "") or "")

        same_layer_ok = [
            r for r in actual_regions
            if int(r.layer_id) == exp_layer and exp_pts <= {str(t).upper() for t in (r.prohibit_types or [])}
        ]
        cov = _rect_union_area_in_box(exp_bbox, [r.bbox for r in same_layer_ok]) / exp_area
        if cov >= min_coverage:
            for r in same_layer_ok:
                if _rect_union_area_in_box(exp_bbox, [r.bbox]) > 0.0:
                    used_actual_ids.add(str(r.region_id))
            continue

        # Classify WHY coverage failed: WRONG_LAYER vs SHIFTED vs MISSING
        other_layer_ok = [
            r for r in actual_regions
            if int(r.layer_id) != exp_layer and exp_pts <= {str(t).upper() for t in (r.prohibit_types or [])}
        ]
        other_cov = _rect_union_area_in_box(exp_bbox, [r.bbox for r in other_layer_ok]) / exp_area
        if other_cov >= min_coverage:
            wrong_layers = sorted({int(r.layer_id) for r in other_layer_ok if _rect_union_area_in_box(exp_bbox, [r.bbox]) > 0.0})
            findings.append(
                {
                    "code": "REGION_WRONG_LAYER",
                    "name": exp_name,
                    "expected_layer": exp_layer,
                    "observed_layers": wrong_layers,
                    "coverage": round(cov, 4),
                    "message": f"Required keepout '{exp_name}' on layer {exp_layer} is instead placed on layer(s) {wrong_layers}",
                }
            )
            continue

        ew, eh = ex2 - ex1, ey2 - ey1
        shifted_match = next(
            (
                r for r in same_layer_ok
                if str(r.region_id) not in used_actual_ids
                and _rect_union_area_in_box(exp_bbox, [r.bbox]) / exp_area < min_coverage
                and (
                    (exp_name and getattr(r, "name", "") == exp_name)
                    or (
                        abs((r.bbox[2] - r.bbox[0]) - ew) <= max(15.0, ew * 0.25)
                        and abs((r.bbox[3] - r.bbox[1]) - eh) <= max(15.0, eh * 0.25)
                    )
                )
            ),
            None,
        )
        if shifted_match is not None:
            findings.append(
                {
                    "code": "REGION_SHIFTED",
                    "name": exp_name,
                    "expected_layer": exp_layer,
                    "expected_bbox": [round(v, 1) for v in exp_bbox],
                    "observed_bbox": [round(v, 1) for v in shifted_match.bbox],
                    "coverage": round(cov, 4),
                    "message": f"Keepout '{exp_name}' on layer {exp_layer} is shifted off target zone (coverage={cov:.1%})",
                }
            )
        else:
            findings.append(
                {
                    "code": "REGION_MISSING",
                    "name": exp_name,
                    "expected_layer": exp_layer,
                    "expected_bbox": [round(v, 1) for v in exp_bbox],
                    "coverage": round(cov, 4),
                    "message": f"Required keepout '{exp_name}' on layer {exp_layer} is missing/under-covered (coverage={cov:.1%})",
                }
            )
    return findings


def evaluate_workflow_gates(
    project_path: Path,
    *,
    pcb_title: str | None = None,
    spec_path: Path | None = None,
    fab_dir: Path | None = None,
) -> dict[str, Any]:
    """9-Stage Progress-First State Machine Gatekeeper: checks existing board progress first and directs greenfield / from-schematic / partial-PCB entry."""
    phase_order = [
        "Phase 0: Rules, Progress Check & LCSC Prep (规则装填与先看进度)",
        "Phase 1: Schematic First (先画原理图)",
        "Phase 2: Rule-Driven Layout (再根据规则 Layout)",
        "Phase 3: Rule-Driven Routing (再根据规则布线)",
        "Phase 4: Silkscreen Placement (再摆放丝印)",
        "Phase 5: Final Layout Polish, Pour & Sign-Off (最后再 Layout 终调与签核)",
    ]
    if not project_path.exists():
        spec_ok = bool(spec_path and spec_path.exists())
        stages_empty = [
            {
                "phase": "Phase 0 · Rules & LCSC Prep",
                "stage": "S0_DESIGN_SPEC_FREEZE",
                "passed": spec_ok,
                "detail": "5-table hardware spec frozen" if spec_ok else "Project folder does not exist yet; start from zero",
                "next_cmd": f"uv run agent-eda init --board {project_path.stem or 'board'}",
            },
            {
                "phase": "Phase 1 · Schematic First (先画原理图)",
                "stage": "S1_SCHEMATIC_NETLIST_AND_LAYOUT_PANELS",
                "passed": False,
                "detail": "No schematic project yet; verify real pins, then author a design.json with explicit geometry",
                "next_cmd": "uv run agent-eda draw-sch --design <DESIGN_JSON> --geometry",
            },
        ]
        return {
            "project_path": str(project_path),
            "project_exists": False, "scope": "progress", "eligible_for_release": False,
            "entry_mode": "greenfield_from_zero",
            "skip_phases": [],
            "start_at_phase": 0 if not spec_ok else 1,
            "board_title": None,
            "forbid_easyeda_native_autoplace_and_autoroute": True,
            "recommended_phase_order": phase_order,
            "current_blocking_stage": "S1_SCHEMATIC_NETLIST_AND_LAYOUT_PANELS",
            "current_phase": stages_empty[1]["phase"],
            "recommended_next_command": (stages_empty[0]["next_cmd"] if not spec_ok else stages_empty[1]["next_cmd"]),
            "stages": stages_empty,
        }

    docs = load_project_docs(project_path)
    sch_sheets = parse_schematics_from_docs(docs)
    if sch_sheets and not any(d.doc_type == "PCB" for d in docs):
        return {
            "project_path": str(project_path), "project_exists": True,
            "scope": "progress", "eligible_for_release": False,
            "entry_mode": "from_existing_schematic", "start_at_phase": 1,
            "skip_phases": [], "current_phase": phase_order[1],
            "current_blocking_stage": "S1_SCHEMATIC_NETLIST_AND_LAYOUT_PANELS",
            "recommended_phase_order": phase_order, "stages": [],
            "forbid_easyeda_native_autoplace_and_autoroute": True,
            "recommended_next_command": f'uv run agent-eda sch-audit --path "{project_path}" --strict-opc --strict-visual',
            "note": "Schematic only. Verify electrical and native visual gates and obtain user approval before PCB.",
        }
    has_sch_panels = bool(sch_sheets) and all(
        any(r.x1 >= sh.width + 15.0 for r in sh.rects) for sh in sch_sheets
    )
    pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
    pcb_rep = audit_pcb_file(project_path, pcb_title=pcb_title)
    proj_root = _canonical_project_root(project_path)
    has_eprj3 = (project_path.is_file() and project_path.suffix.lower() == ".eprj3") or (
        proj_root.is_dir() and any(proj_root.glob("*.eprj3"))
    )
    pinmux_err_count = 0
    pinmux_summary_msg = ""
    pinmux_errors: list[dict[str, Any]] = []
    pinmux_exception_finding: dict[str, Any] | None = None
    if has_eprj3:
        try:
            from . import mcu_pinmux_validator as pm_mod

            pm_res = pm_mod.validate_mcu_and_board_pinmux(extract_enet_from_project(project_path))
            pinmux_errors = list(pm_res.get("errors") or [])
            pinmux_err_count = int(pm_res.get("error_count") or len(pinmux_errors))
            if pinmux_err_count > 0:
                first_err = (pinmux_errors or [{}])[0]
                pinmux_summary_msg = f"; PinMux FAIL ({pinmux_err_count} error(s): {first_err.get('item', '')})"
        except Exception as exc:
            pinmux_err_count = 1
            pinmux_summary_msg = f"; PinMux checker exception: {type(exc).__name__}: {exc}"
            pinmux_exception_finding = {
                "code": "PINMUX_CHECK_FAILED",
                "ref": "",
                "checker": "validate_mcu_and_board_pinmux",
                "message": f"{type(exc).__name__}: {exc}",
                "source": "mcu_pinmux_validator",
            }
    bx1, by1, bx2, by2 = pcb.board_bbox

    total_comps = len(pcb.components)
    on_board = sum(1 for c in pcb.components.values() if bx1 <= c.x <= bx2 and by1 <= c.y <= by2)
    from .pcb_metrics import synthesize_emc_keepouts_and_slots

    expected_regs, expected_slots = synthesize_emc_keepouts_and_slots(pcb)
    keepouts_not_required = (len(expected_regs) == 0 and len(expected_slots) == 0)
    has_outline = (bx2 - bx1) >= 200.0 and (by2 - by1) >= 200.0
    has_keepouts = len(pcb.regions) > 0
    region_findings = _audit_keepout_region_coverage(pcb.regions, expected_regs)
    has_routing = len(pcb.tracks) > 0
    has_pours = len(pcb.pours) > 0
    sym_swaps = discover_symmetric_port_swaps(pcb)
    xtal_audits = audit_crystal_sandwich_order(pcb)
    bad_xtals = [
        xa["xtal"]
        for xa in xtal_audits
        if xa.get("kind") == "passive_pi_sandwich" and (not xa["inline_order_ok"] or not xa["outward_gnd_ok"])
    ]

    # Check L2_GND (15) solid integrity under X* crystals & L* power inductors
    l15_regs = [r for r in pcb.regions if r.layer_id == 15]
    l2_cut_under_xtal = False
    for des, c in pcb.components.items():
        if des.upper().startswith("X"):
            cb = c.bbox
            for r in l15_regs:
                rb = r.bbox
                if not (cb[2] <= rb[0] or cb[0] >= rb[2] or cb[3] <= rb[1] or cb[1] >= rb[3]):
                    l2_cut_under_xtal = True

    s5_passed = (keepouts_not_required or (has_keepouts and not region_findings)) and (not region_findings) and (not l2_cut_under_xtal)
    s5_codes = sorted({str(rf["code"]) for rf in region_findings})
    s5_detail = (
        f"{len(pcb.regions)} keepout regions, {len(pcb.cutouts)} milled slots, "
        f"required={len(expected_regs)}/{len(expected_slots)}, L2_GND crystal shield intact={not l2_cut_under_xtal}"
        + (f"; region_issues={','.join(s5_codes)} ({len(region_findings)})" if region_findings else "")
    )

    stages = [
        {
            "phase": "Phase 0 · Rules & LCSC Prep",
            "stage": "S0_DESIGN_SPEC_FREEZE",
            "passed": bool(spec_path and spec_path.exists()),
            "detail": "5-table hardware spec frozen" if (spec_path and spec_path.exists()) else "Optional/unverified design-spec.md",
            "next_cmd": f"uv run agent-eda init --board {pcb.title or 'board'}",
        },
        {
            "phase": "Phase 1 · Schematic First (先画原理图)",
            "stage": "S1_SCHEMATIC_NETLIST_AND_LAYOUT_PANELS",
            "passed": total_comps > 0 and any(p.net for c in pcb.components.values() for p in c.pads) and pinmux_err_count == 0,
            "detail": (
                f"{len(sch_sheets)} sch sheet(s) (off-sheet #D60000 panel={has_sch_panels}), {total_comps} PCB parts synced{pinmux_summary_msg}"
            ),
            "next_cmd": (f'uv run agent-eda pinmux-check --project "{project_path}"' if pinmux_err_count
                         else f'uv run agent-eda sch-audit --path "{project_path}" --strict-opc --strict-visual'),
        },
        {
            "phase": "Phase 2 · Rule-Driven Layout (再根据规则 Layout)",
            "stage": "S2_PINSWAP_AND_SYMMETRY_UNTANGLE",
            "passed": len(sym_swaps) == 0,
            "detail": "0 crossed symmetric RF/relay ports" if not sym_swaps else f"{len(sym_swaps)} symmetric port crossings can be untangled",
            "next_cmd": f'uv run agent-eda pcb-inspect --path "{project_path}"',
        },
        {
            "phase": "Phase 2 · Rule-Driven Layout (再根据规则 Layout)",
            "stage": "S3_MACRO_2D_FLOORPLAN",
            "passed": has_outline,
            "detail": f"Board outline {round(bx2 - bx1, 1)}x{round(by2 - by1, 1)} mil",
            "next_cmd": f'uv run agent-eda pcb-inspect --path "{project_path}"',
        },
        {
            "phase": "Phase 2 · Rule-Driven Layout (再根据规则 Layout)",
            "stage": "S4_MODULAR_PLACEMENT_AND_CLONING",
            "passed": total_comps > 0 and on_board == total_comps and not bad_xtals,
            "detail": (
                f"{on_board}/{total_comps} placed; crystal AN2867 inline sandwich OK"
                if not bad_xtals
                else f"{on_board}/{total_comps} placed; backwards/non-inline crystals={bad_xtals}"
            ),
            "next_cmd": f'uv run agent-eda pcb-inspect --path "{project_path}" --view components',
        },
        {
            "phase": "Phase 2 · Rule-Driven Layout (再根据规则 Layout)",
            "stage": "S5_4LAYER_KEEPOUTS_AND_HV_SLOTS",
            "passed": s5_passed,
            "detail": s5_detail,
            "region_findings": region_findings,
            "next_cmd": f'uv run agent-eda pcb-audit --path "{project_path}"',
        },
        {
            "phase": "Phase 3 · Rule-Driven Routing (再根据规则布线)",
            "stage": "S6_STAGED_6WAVE_COROUTING",
            "passed": has_routing and pcb_rep["summary"].get("unrouted_nets", 0) == 0,
            "detail": f"tracks={len(pcb.tracks)}, vias={len(pcb.vias)}, pours={len(pcb.pours)}, unrouted_nets={pcb_rep['summary'].get('unrouted_nets', 0)}",
            "next_cmd": f'uv run agent-eda pcb-inspect --path "{project_path}" --view nets',
        },
        {
            "phase": "Phase 4 · Silkscreen Placement (再摆放丝印)",
            "stage": "S7_ONBODY_TIGHT_SILKSCREEN",
            "passed": len(pcb.silk_texts) > 0 and pcb_rep["summary"].get("silk_over_pad", 0) == 0,
            "detail": f"silk_texts={len(pcb.silk_texts)}, silk_over_pad={pcb_rep['summary'].get('silk_over_pad', 0)}",
            "next_cmd": f'uv run agent-eda pcb-audit --path "{project_path}"',
        },
        {
            "phase": "Phase 5 · Final Layout Polish, Pour & Sign-Off (最后再 Layout 终调与签核)",
            "stage": "S8_4SOURCE_TAPEOUT_SIGNOFF",
            "passed": has_pours and bool(fab_dir and fab_dir.exists()) and pcb_rep["passed"],
            "detail": (
                f"pours={len(pcb.pours)}, Ready for 4-source Gerber/Drill/BOM/CPL physical signoff"
                if (has_pours and pcb_rep["passed"])
                else "Inspect return paths, copper, stitching and native fabrication evidence before sign-off"
            ),
            "next_cmd": f'uv run agent-eda pcb-audit --path "{project_path}"',
        },
    ]

    # Identify first incomplete mandatory stage (S1..S8)
    next_action = stages[-1]
    for st in stages[1:]:
        if not st["passed"]:
            next_action = st
            break

    s1_done = stages[1]["passed"]
    all_done = all(st["passed"] for st in stages[1:])
    if all_done:
        entry_mode = "completed_ready_for_tapeout"
        start_phase = 5
    elif not s1_done and pinmux_err_count > 0:
        entry_mode = "fix_schematic_before_pcb"
        start_phase = 1
    elif not s1_done:
        entry_mode = "greenfield_from_zero"
        start_phase = 1
    elif not has_routing and not has_keepouts:
        entry_mode = "from_existing_schematic"
        start_phase = 2
    elif next_action["stage"] in {"S2_PINSWAP_AND_SYMMETRY_UNTANGLE", "S3_MACRO_2D_FLOORPLAN", "S4_MODULAR_PLACEMENT_AND_CLONING", "S5_4LAYER_KEEPOUTS_AND_HV_SLOTS"}:
        entry_mode = "resume_pcb_layout"
        start_phase = 2
    elif next_action["stage"] == "S6_STAGED_6WAVE_COROUTING":
        entry_mode = "resume_pcb_routing"
        start_phase = 3
    elif next_action["stage"] == "S7_ONBODY_TIGHT_SILKSCREEN":
        entry_mode = "resume_silkscreen"
        start_phase = 4
    else:
        entry_mode = "resume_final_polish_and_signoff"
        start_phase = 5

    from .provenance import check_artifact_freshness
    from .quality_gate import (
        audit_project_electrical_rules,
        audit_project_quality,
        runtime_identity,
    )

    design_quality = audit_project_quality(project_path)
    has_strict_quality_fail = design_quality is not None and not design_quality["ok"]
    elec_report = audit_project_electrical_rules(project_path)
    extra_findings: list[dict[str, Any]] = []
    if pinmux_exception_finding is not None:
        extra_findings.append(pinmux_exception_finding)
    if not elec_report["ok"]:
        extra_findings.extend(elec_report["findings"])
    for pe in pinmux_errors:
        pcode = str(pe.get("code") or pe.get("gate") or "PINMUX_ERROR")
        pref = str(pe.get("ref") or pe.get("item") or "")
        pmsg = str(pe.get("msg") or pe.get("message") or "")
        row_pe: dict[str, Any] = {
            "code": pcode,
            "ref": pref,
            "message": pmsg,
            "source": str(pe.get("source") or "mcu_pinmux_validator"),
        }
        if pe.get("evidence") is not None:
            row_pe["evidence"] = pe["evidence"]
        extra_findings.append(row_pe)

    if extra_findings:
        if design_quality is None:
            design_quality = {
                "ok": False,
                "status": "FAIL",
                "profile": "electrical-rules",
                "rules_evaluated": int(elec_report.get("rules_evaluated") or 0),
                "findings": [],
            }
        existing_keys = {
            (str(f.get("code") or ""), str(f.get("ref") or ""), str(f.get("message") or ""))
            for f in (design_quality.get("findings") or [])
        }
        for ef in extra_findings:
            ek = (str(ef.get("code") or ""), str(ef.get("ref") or ""), str(ef.get("message") or ""))
            if ek not in existing_keys:
                existing_keys.add(ek)
                design_quality.setdefault("findings", []).append(ef)
        design_quality["ok"] = False
        design_quality["status"] = "FAIL"

    if has_strict_quality_fail:
        next_action = {
            "stage": "S1_DATASHEET_NET_AND_ASSEMBLY",
            "phase": "Phase 1 · Schematic First",
            "passed": False,
            "detail": "Design quality / electrical rules failed against current on-disk artifacts",
            "next_cmd": f'uv run agent-eda quality-check --path "{project_path}"',
        }
        stages.insert(1, next_action)
        entry_mode, start_phase, s1_done = "repair_design_quality", 1, False
    elif design_quality is not None and not design_quality["ok"]:
        stages[1]["passed"] = False
        if not elec_report["ok"] and "Electrical rules FAIL" not in stages[1]["detail"]:
            stages[1]["detail"] += f"; Electrical rules FAIL ({len(elec_report['findings'])} finding(s))"
            stages[1]["next_cmd"] = f'uv run agent-eda quality-check --path "{project_path}"'
        next_action = stages[1]
        entry_mode, start_phase, s1_done = "fix_schematic_before_pcb", 1, False

    provenance = check_artifact_freshness(project_path)
    executed_stages = set(provenance.get("executed_stages") or [])

    # Context-aware conditional gates: automatically recommend high-value specialized commands
    # whenever board physics / stackup / net names indicate they are needed.
    conditional_gates: list[dict[str, Any]] = []
    all_nets_upper = {n.upper() for n in pcb.nets if n}
    has_high_power_or_hv = any(
        any(tok in n for tok in ("24V", "220V", "AC_", "RELAY", "VBUS", "VMOT", "VBAT", "PWR_IN", "LOAD"))
        for n in all_nets_upper
    ) or any(des.upper().startswith(("RLY", "K", "F")) for des in pcb.components)
    if has_high_power_or_hv:
        conditional_gates.append(
            {
                "gate": "pi-audit",
                "trigger": "Detected high-current / 24V / relay power rail",
                "recommended_cmd": f'uv run agent-eda pi-audit --path "{project_path}"',
            }
        )

    is_4layer = len(active_copper_layers(pcb)) >= 4 or len(pcb.pours) >= 2
    gnd_vias = [v for v in pcb.vias if (v.net or "").upper() in {"GND", "PGND", "AGND"}]
    min_recommended_stitch = max(8, int((bx2 - bx1 + by2 - by1) / 350.0))
    if is_4layer and has_pours and ("ground-stitch" not in executed_stages) and len(gnd_vias) < min_recommended_stitch:
        conditional_gates.append(
            {
                "gate": "ground-stitch",
                "trigger": f"Board has {len(pcb.pours)} pours but only {len(gnd_vias)} GND vias (< {min_recommended_stitch} recommended)",
                "recommended_cmd": f'uv run agent-eda pcb-inspect --path "{project_path}" --view power --no-split-preview',
            }
        )

    has_rf_or_hs = any(
        any(tok in n for tok in ("RF", "ANT", "USB_D", "RMII", "ETH", "CANH", "CANL", "RS485", "HSE", "CLK", "SWD", "MII"))
        for n in all_nets_upper
    ) or any(des.upper().startswith("X") for des in pcb.components)
    if has_rf_or_hs:
        conditional_gates.append(
            {
                "gate": "impedance+signoff",
                "trigger": "Detected RF / USB / CAN / RS485 / RMII / crystal high-speed nets",
                "recommended_cmd": f'uv run agent-eda impedance --stackup <VERIFIED_STACKUP> && uv run agent-eda signoff --path "{project_path}"',
            }
        )

    if total_comps >= 10:
        conditional_gates.append(
            {
                "gate": "bom-review",
                "trigger": f"Review {total_comps} components against the BOM, datasheets and assembly variants",
                "recommended_cmd": f'uv run agent-eda quality-check --path "{project_path}"',
            }
        )

    return {
        "project_path": str(project_path),
        "project_exists": True, "scope": "progress", "eligible_for_release": False,
        "runtime": runtime_identity(),
        "target_board_uuid": pcb.uuid,
        "design_quality": design_quality,
        "entry_mode": entry_mode,
        "skip_phases": ([1] if s1_done else []),
        "start_at_phase": start_phase,
        "board_title": pcb.title,
        "forbid_easyeda_native_autoplace_and_autoroute": True,
        "provenance": provenance,
        "stale_warnings": provenance.get("warnings") or [],
        "recommended_phase_order": phase_order,
        "current_blocking_stage": next_action["stage"],
        "current_phase": next_action["phase"],
        "recommended_next_command": next_action["next_cmd"],
        "conditional_gates_recommended": conditional_gates,
        "stages": stages,
    }


def build_agent_roadmap(
    *,
    has_knowledge_base: bool | None = None,
    project_path: Path | None = None,
) -> dict[str, Any]:
    """Return progress-first entry branching, canonical 6-phase path map, compact JSON contracts & codebase ownership."""
    from .quality_gate import QUALITY_PROFILE, runtime_identity

    repo_root = Path(__file__).resolve().parent.parent.parent
    embedded_skill = repo_root / "skills" / "agent-eda-flow" / "SKILL.md"
    kb_detected = embedded_skill.is_file() if has_knowledge_base is None else bool(has_knowledge_base)
    rule_source = (
        {
            "mode": "knowledge_base_plus_project_rules",
            "description": "Read external Knowledge Base / Skills (if mounted) PLUS embedded skills/agent-eda-flow/SKILL.md & references/, check existing board progress FIRST (`workflow-check`), then execute only remaining phases following verified hardware redlines.",
            "primary_docs": [
                "AGENTS.md",
                "docs/AGENT_DRAWING.md",
                "skills/agent-eda-flow/SKILL.md",
            ],
        }
        if kb_detected
        else {
            "mode": "project_rules_only",
            "description": "Use the manual design guide and verified part data. Check existing progress before editing.",
            "primary_docs": [
                "AGENTS.md",
                "docs/AGENT_DRAWING.md",
                "skills/agent-eda-flow/SKILL.md",
            ],
        }
    )

    progress_assessment: dict[str, Any] | None = None
    if project_path is not None:
        try:
            progress_assessment = evaluate_workflow_gates(Path(project_path))
        except (ValueError, FileNotFoundError):
            # A failed read of an existing project must never invite a fresh rebuild.
            if Path(project_path).is_file() or any(Path(project_path).glob("*.eprj3")):
                raise
            progress_assessment = {
                "entry_mode": "greenfield_from_zero",
                "start_at_phase": 0,
                "recommended_next_command": "uv run agent-eda draw-sch --design <DESIGN_JSON> --geometry",
                "note": "empty_workspace",
            }
    entry_branches = {
        "step_0_rule": "ALWAYS check project progress FIRST via `eda_workflow_check` (or `eda_get_roadmap` with `project_path`) before generating schematics or placing components.",
        "branches": [
            {
                "entry_mode": "greenfield_from_zero",
                "when": "No `.eprj3`/`.epro2` project exists yet, or schematic/netlist is empty.",
                "action": "Check constraints and real pin maps. Choose page composition, positions and wires. Use draw-sch --geometry before writing.",
            },
            {
                "entry_mode": "from_existing_schematic",
                "when": "Existing schematic, with or without an unplaced PCB.",
                "action": "Keep the existing drawing. Trace pins and audit electrical, native and visual gates. Require user confirmation before PCB.",
            },
            {
                "entry_mode": "resume_partial_pcb",
                "when": "Board already has layout, keepouts, tracks, or silkscreen partially completed.",
                "action": "Retain the source. Read the local signal and copper, edit explicit geometry on a new copy, reopen and compare.",
            },
        ],
    }

    phases = [
        {
            "phase": 0,
            "id": "PHASE_0_RULES_AND_LCSC_PREP",
            "title": "规则装填、进度诊断与立创真器件查脚（Rules, Progress Check & LCSC Prep）",
            "goal": "Select rule source (KB or project-only), inspect existing project progress (`workflow-check`) to skip already-completed stages, freeze 5-table spec, query real LCSC/SYS_LIB pins & compute JLCPCB stackup impedance.",
            "cli_sequence": [
                "uv run agent-eda roadmap [--path <EXISTING_EPRJ3_OR_EPRO2>]",
                "uv run agent-eda workflow-check --path <EXISTING_EPRJ3_OR_EPRO2>",
                "uv run agent-eda init --board <board_slug>",
                "uv run agent-eda spec-check <WORK_DIR>/design-spec.md",
                "uv run agent-eda parts --query \"<MCU_OR_IC>\" [--live]",
                "uv run agent-eda lcsc-pins <LCSC_CODE> [--live]",
                "uv run agent-eda impedance --stackup <VERIFIED_STACKUP>",
            ],
            "mcp_tools": ["eda_get_roadmap", "eda_workflow_check", "eda_init_workspace", "eda_spec_check", "eda_parts_search", "eda_lcsc_pins", "eda_calc_impedance"],
            "source_modules": ["workflow_compiler.py", "spec_gate.py", "parts_catalog.py", "eda_client_bridge.py", "si_pi_engine.py"],
        },
        {
            "phase": 1,
            "id": "PHASE_1_SCHEMATIC_FIRST",
            "title": "Agent 按实际电路手绘原理图，已有工程先审查",
            "goal": "Trace both ends and branches. Check BOM, every pin, ERC 0/0, pinmux and physics, strict canvas, native sch-drc 0/0/0 and every dense crop. User approval before PCB.",
            "cli_sequence": [
                "uv run agent-eda signal --path <INPUT> --net <NET>",
                "uv run agent-eda draw-sch --design <DESIGN_JSON> --geometry",
                "uv run agent-eda draw-sch --design <DESIGN_JSON> --out <NEW_DIR>",
                "uv run agent-eda pinmux-check --project <OUT_DIR>",
                "uv run agent-eda audit --project <OUT_DIR> --spec <WORK_DIR>/design-spec.md",
                "uv run agent-eda physics --project <OUT_DIR>",
                "uv run agent-eda sch-audit --path <OUT_DIR> --strict-opc --strict-visual",
                "uv run agent-eda client-verify --path <OUT_DIR> --doc sch --no-rebuild-pours --screenshot-dir <SHOTS>",
            ],
            "mcp_tools": ["eda_pinmux_check", "eda_audit_netlist", "eda_solve_physics", "eda_sch_audit", "eda_client_verify"],
            "source_modules": ["manual_design.py", "signal_trace.py", "sch_builder.py", "sch_engine.py", "blocks.py", "mcu_pinmux_validator.py", "audit.py", "physics_solver.py", "live_sch_sdk.py"],
        },
        {
            "phase": 2,
            "id": "PHASE_2_RULE_LAYOUT",
            "title": "Agent 指定位置与转角",
            "goal": "After approval, check outline, stackup, clearances, return paths, actual pads and mechanical constraints. Supply exact placements in mil.",
            "cli_sequence": [
                "uv run agent-eda pcb-inspect --path <SRC> --view components --no-split-preview",
                "uv run agent-eda draw-pcb --path <SRC> --patch <MOVES_JSON> --out <PLACED_COPY>",
            ],
            "source_modules": ["manual_design.py", "pcb_writer.py"],
            "mcp_tools": ["eda_pcb_audit"],
        },
        {
            "phase": 3,
            "id": "PHASE_3_RULE_ROUTING",
            "title": "Agent 指定路径、层、线宽、过孔与分色",
            "goal": "Inspect and measure actual copper. Reopen each copy to check opens, reference planes, timing, clearance and unintended changes.",
            "cli_sequence": [
                "uv run agent-eda draw-pcb --path <PLACED_COPY> --patch <STROKES_JSON> --out <OUT_DIR>",
                "uv run agent-eda signal --path <OUT_DIR> --pin <REF.PIN> --views <NEW_VIEW_DIR>",
                "uv run agent-eda pcb-inspect --path <OUT_DIR> --view aesthetics",
                "uv run agent-eda pcb-inspect --path <OUT_DIR> --view timing",
            ],
            "mcp_tools": ["eda_pcb_audit", "eda_diff_revisions"],
            "source_modules": ["signal_trace.py", "pcb_inspector.py", "board_views.py"],
        },
        {
            "phase": 4,
            "id": "PHASE_4_SILKSCREEN",
            "title": "再摆放丝印（Collision-Free Silkscreen Placement）",
            "goal": "Place designators AFTER routing & vias are locked so silkscreen cleanly avoids pads, routed vias, milled slots, and bodies (enforcing Rule #7 own-span attribution & Rule #8 yellow-arc kiss >=5 mil from copper pads).",
            "cli_sequence": [
                "uv run agent-eda pcb-audit --path <OUT_DIR>",
            ],
            "mcp_tools": ["eda_pcb_audit"],
            "source_modules": ["manual_design.py", "pcb_writer.py", "signoff_engine.py"],
        },
        {
            "phase": 5,
            "id": "PHASE_5_FINAL_LAYOUT_POUR_AND_SIGNOFF",
            "title": "最后再 Layout 终调、铺铜与量产签核（Final Layout Polish, Pour & Tapeout Sign-Off）",
            "goal": "Visually inspect and run 6-gate / PI / 10-gate audits; if silkscreen or return-path issues appear, Agent micro-adjusts layout & silkscreen explicitly with `draw-pcb`, checks copper and ground stitching against the verified stackup and fab limits, runs native EasyEDA PCB-DRC & Gerber/BOM/CPL export, verifies 4-source S2.5+Gerber tapeout signoff, and exports C11 firmware handoff.",
            "cli_sequence": [
                "uv run agent-eda diff --old <SRC> --new <OUT_DIR> --eco-md <WORK_DIR>/ECO.md",
                "uv run agent-eda lens --path <OUT_DIR> --out <WORK_DIR>/lens.svg",
                "uv run agent-eda pcb-audit --path <OUT_DIR> --include-eprj3-drc",
                "uv run agent-eda signoff --path <OUT_DIR> --json",
                "uv run agent-eda client-verify --path <OUT_DIR> --pcb-drc --export-fab <WORK_DIR>/fab --screenshot-dir <WORK_DIR>/shots",
                "uv run agent-eda tapeout-signoff --path <OUT_DIR> --gerber <WORK_DIR>/fab/Gerber.zip --bom <WORK_DIR>/fab/BOM.csv --cpl <WORK_DIR>/fab/CPL.csv --require-full-fab",
                "uv run agent-eda handoff --project-path <OUT_DIR> --out-dir <WORK_DIR>/handoff --project <board_slug>",
            ],
            "mcp_tools": ["eda_review_snapshot", "eda_render_lens", "eda_pcb_audit", "eda_signoff_audit", "eda_client_verify", "eda_tapeout_signoff", "eda_export_handoff"],
            "source_modules": ["review_runner.py", "lens.py", "pcb_metrics.py", "signoff_engine.py", "pcb_audit.py", "tapeout_signoff.py", "ibom.py", "handoff.py", "diff_engine.py"],
        },
    ]

    json_contracts = {
        "sch_spec_v1": {
            "schema": "agent-eda-flow/sch-spec/v1",
            "board_name": "My_Board",
            "preset": "carbon-a4",
            "passive_package": "0402",
            "board": {"width_mil": 3600, "height_mil": 2600, "layers": 6, "stackup": "JLC06161H-3313"},
            "sheets": ["01_Power", "02_MCU"],
            "blocks": [{"sheet": 1, "title": "Custom Block", "keep_intact": True, "parts": ["U1"], "layout": {"U1": [0, 0, 0]}}],
            "block_instances": [{"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1}],
            "parts": [{"id": "U1", "mpn": "STM32H750VBT6", "lcsc": "C404010", "sheet": 2, "pins": {"6": "VBAT", "14": "NRST", "71": "USB_DP"}}],
        },
        "eco_patch_v1": {
            "rewire_pins": [{"part_id": "U1", "pin": "71", "net": "USB_DP"}],
            "update_parts": [{"id": "C1", "value": "1uF", "lcsc": "C52923"}],
            "add_parts": [],
            "remove_parts": [],
        },
        "board_plan_v1": {
            "schema": "agent-eda-flow/board-plan/v1",
            "stackup": "JLC06161H-3313",
            "fabrication": {
                "min_track_mil": 4.0,
                "copper_clearance_mil": 4.0,
                "edge_clearance_mil": 15.0,
                "min_drill_mil": 8.0,
                "min_hole_gap_mil": 10.0,
                "min_annular_ring_mil": 3.0,
            },
            "corner_radius_mm": 3.0,
            "board_outline_mm": [[0, 0], [38, 0], [38, 38], [0, 38]],
            "layer_directions": "free",
            "via_cost_bias": "high",
            "skip_poured_power_nets": True,
            "gloss_tracks": True,
            "anchors": [{"ref": "CN1", "x": 150.0, "y": 800.0, "angle": 0, "side": "top"}],
            "proximity": [{"moving": "C1.1", "reference": "U1.1", "max_distance_mil": 120.0}],
            "bus_rivers": [{"name": "SPI_BUS", "nets": ["SPI_CLK", "SPI_MOSI"], "layer_id": 16, "pitch_mil": 12.0}],
            "pours": [],
        },
    }

    out: dict[str, Any] = {
        "schema": "agent-eda-flow/roadmap/v1",
        "default_workflow": "agent_authored",
        "guide": "docs/AGENT_DRAWING.md",
        "policy": "No automatic placement, routing, path search or optimization. Progress is diagnostic, not approval. CLI examples use fresh outputs. Native actions need authorization.",
        "legacy_reference_only": {
            "note": "Legacy auto-solvers have been physically removed per docs/PLUGIN_AND_BASE_CHARTER.md. Use `signal` + `draw-sch` / `draw-pcb` for all authoring.",
            "inspection": "Use `pcb-inspect --view power --no-split-preview` or `signal --views` for read-only inspection.",
        },
        "runtime": runtime_identity(),
        "design_quality_profile": {
            "name": QUALITY_PROFILE,
            "contract": "docs/DESIGN_QUALITY.md",
            "preflight": "uv run agent-eda quality-check --design <SPEC_JSON>",
            "readback": "uv run agent-eda quality-check --path <CANDIDATE>",
            "existing_board_policy": "Read-only by default for design; build into a separate empty directory",
        },
        "schematic_review": {
            "schematic_only": True,
            "frame": {"paper": "A4", "zoneStroke": "SHORT_DASH"},
            "contract": "docs/DESIGN_QUALITY.md",
            "physical_units": "Use verified symbol units and physical pin maps.",
            "required_wires": "Use explicit sch.wires with endpoints on measured pin tips.",
            "native_verify": "uv run agent-eda client-verify --path <CANDIDATE> --doc sch --no-rebuild-pours --netlist-out <NATIVE_NETLIST>",
        },
        "forbid_easyeda_native_autoplace": True,
        "forbid_easyeda_native_autoroute": True,
        "rule_source": rule_source,
        "entry_branches": entry_branches,
        "json_contracts": json_contracts,
        "phases": phases,
        "codebase_architecture": {
            "Phase 0 (Env/Rules/Catalog)": ["env_paths.py", "spec_gate.py", "parts_catalog.py", "si_pi_engine.py", "eda_client_bridge.py"],
            "Phase 1 (Schematic Synthesis & Audit)": ["manual_design.py", "signal_trace.py", "sch_builder.py", "sch_engine.py", "sch_kit.py", "blocks.py", "module_contracts.py", "mcu_pinmux_validator.py", "audit.py", "physics_solver.py", "spice_gen.py", "spice_verify.py", "live_sch_sdk.py", "lib_builder.py"],
            "Phase 2 (Agent-Authored PCB & Planning)": ["manual_design.py", "signal_trace.py", "board_plan.py", "pcb_macros.py", "pcb_metrics.py", "pcb_inspector.py", "workflow_compiler.py"],
            "Phase 3 (Explicit Copper & Verification)": ["manual_design.py", "pcb_writer.py", "board_views.py", "pcb_metrics.py", "master_rules.py"],
            "Phase 4 (Silkscreen & Sign-Off Audit)": ["manual_design.py", "signoff_engine.py", "pcb_audit.py"],
            "Phase 5 (Final Audit, DRC, LVS & Handoff)": ["review_runner.py", "pcb_audit.py", "signoff_engine.py", "tapeout_signoff.py", "artwork_lvs.py", "native_board.py", "lens.py", "ibom.py", "diff_engine.py", "handoff.py"],
            "Platform & Agent Plumbing": ["cli.py", "mcp_server.py", "mcp_installer.py", "agent_runtime.py", "studio_server.py", "eprj3_parser.py", "pcb_writer.py", "eprj3_bridge.py", "bom_optimizer.py"],
        },
    }
    if progress_assessment is not None:
        out["progress_assessment"] = progress_assessment
        out["entry_mode"] = progress_assessment["entry_mode"]
        out["start_at_phase"] = progress_assessment["start_at_phase"]
        out["recommended_next_command"] = progress_assessment.get("recommended_next_command", "")
    return out


def inspect_orchestration_status(run_dir: Path) -> dict[str, Any]:
    """Read-only status view for optional historical `run_state.json` run directories."""
    rdir = Path(run_dir).resolve()
    state_path = rdir / "run_state.json"
    schema = "agent-eda-flow/run-meta/v1"
    if not state_path.is_file():
        return {
            "schema": schema,
            "exists": False,
            "status": "NOT_INITIALIZED",
            "scope": None,
            "verdict": "UNMEASURED",
            "eligible_for_release": False,
            "next_step": "signal_and_draw",
            "resume_point": "signal_and_draw",
            "blockers": [{"code": "FILE_MISSING", "message": f"Cannot read {state_path}"}],
            "completed_steps": [],
            "run_dir": str(rdir),
        }
    try:
        state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if not isinstance(state, dict):
            raise ValueError("run_state.json must contain a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "schema": schema,
            "exists": False,
            "status": "CORRUPT_STATE",
            "scope": None,
            "verdict": "UNMEASURED",
            "eligible_for_release": False,
            "next_step": "signal_and_draw",
            "resume_point": "signal_and_draw",
            "blockers": [{"code": "STATE_UNREADABLE", "message": f"Cannot read {state_path}: {exc}"}],
            "completed_steps": [],
            "run_dir": str(rdir),
        }
    return {
        "schema": state.get("schema", schema),
        "exists": True,
        "status": state.get("status"),
        "scope": state.get("scope"),
        "plan_version": state.get("plan_version"),
        "plan_hash": state.get("plan_hash"),
        "verdict": state.get("verdict"),
        "eligible_for_release": bool(state.get("eligible_for_release", False)),
        "next_step": state.get("next_step"),
        "resume_point": state.get("resume_point"),
        "blockers": list(state.get("blockers") or []),
        "completed_steps": list(state.get("completed_steps") or []),
        "invalidated_steps": list(state.get("invalidated_steps") or []),
        "budget_used": dict(state.get("budget_used") or {}),
        "ledger_summary": dict(state.get("ledger_summary") or {}),
        "run_dir": str(rdir),
    }
