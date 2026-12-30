"""Pure-Python EasyEDA Pro V4 `.epcb2` & `.epro2` Offline Transaction Writer (`v0.4.0`).

Eliminates browser WebSocket timeouts (`ACTION_BUSY`, background tab freezes, and `via-bond` resets)
by directly reading and writing EasyEDA Pro V4 eventual-consistency records inside `.eprj3` folders
(`pcb/*.epcb2`) or `.epro2` zip archives:
  - Updates `COMPONENT` `(x, y, angle, layerId)` and synced `Designator` `ATTR` silkscreen positions;
  - Appends / replaces `LINE` (copper tracks), `VIA` (through vias), `REGION` (keepouts),
    `POUR` (positive copper pours), and `NET` declarations;
  - Preserves all embedded `SYMBOL`, `FOOTPRINT`, and `DEVICE` sub-documents 100% intact and
    maintains monotonically increasing `ticket` numbers compatible with `easyeda-eprj3` DRC & Desktop V4.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import shutil
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)


def _rand_id() -> str:
    return "e" + uuid.uuid4().hex[:15]


def _fmt_record(rec_type: str, ticket: int, rec_id: str | None, body: dict[str, Any] | None) -> str:
    head: dict[str, Any] = {"type": rec_type, "ticket": ticket}
    if rec_id is not None:
        head["id"] = rec_id
    head_s = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
    if body is None:
        return f"{head_s}|||"
    body_s = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return f"{head_s}||{body_s}|"


@dataclass
class PlacementUpdate:
    x: float
    y: float
    angle: float = 0.0
    layer_id: int = 1
    silk_x: float | None = None
    silk_y: float | None = None
    silk_angle: float = 0.0
    silk_mirror: bool | None = None
    silk_visible: bool | None = None
    silk_font_size: float | None = None
    update_silk: bool = False
    silk_angle_override: float | None = None
    silk_origin: str | None = None


@dataclass
class TrackSpec:
    net: str
    layer_id: int
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    locked: bool = False


@dataclass
class ViaSpec:
    net: str
    x: float
    y: float
    via_d: float = 24.2
    hole_d: float = 12.1
    locked: bool = False
    top_solder_expansion: float | None = None
    bottom_solder_expansion: float | None = None


@dataclass
class FillSpec:
    net: str
    layer_id: int
    polygon: list[tuple[float, float]]
    name: str = ""
    width_mil: float = 0.2
    fill_style: str = "SOLID"
    locked: bool = False
    is_bridging_copper: bool = False
    vertices: list[tuple[float, float, float]] | None = None


@dataclass
class SilkTextSpec:
    layer_id: int
    x: float
    y: float
    text: str
    font_size: float = 40.0
    stroke_width: float = 6.0
    angle: float = 0.0
    bold: bool = True
    origin: str = "LEFT_BOTTOM"
    mirror: bool = False
    font_family: str = "default"
    locked: bool = False


@dataclass
class RegionSpec:
    layer_id: int
    polygon: list[tuple[float, float]]
    prohibit_types: list[str]
    name: str = ""
    locked: bool = True


@dataclass
class CutoutSlotSpec:
    polygon: list[tuple[float, float]]
    name: str = ""
    locked: bool = True
    vertices: list[tuple[float, float, float]] | None = None


@dataclass
class PourSpec:
    net: str
    layer_id: int
    polygon: list[tuple[float, float]]
    name: str
    order: int = 0
    fineness: int = 3
    keep_island: bool = False
    force_rect: bool = False


@dataclass
class PcbPatch:
    placements: dict[str, PlacementUpdate] = field(default_factory=dict)  # keyed by designator (e.g. "U1")
    clear_existing_tracks: bool = False
    clear_existing_vias: bool = False
    clear_locked_tracks: bool = False
    clear_locked_vias: bool = False
    clear_existing_regions: bool = False
    clear_all_regions: bool = False
    clear_existing_cutouts: bool = False
    clear_existing_pours: bool = False
    clear_cleanup_regions: bool = True
    remove_track_ids: list[str] = field(default_factory=list)
    remove_via_ids: list[str] = field(default_factory=list)
    remove_region_ids: list[str] = field(default_factory=list)
    remove_pour_ids: list[str] = field(default_factory=list)
    remove_fill_ids: list[str] = field(default_factory=list)
    remove_silk_text_ids: list[str] = field(default_factory=list)
    tracks: list[TrackSpec] = field(default_factory=list)
    vias: list[ViaSpec] = field(default_factory=list)
    regions: list[RegionSpec] = field(default_factory=list)
    cutouts: list[CutoutSlotSpec] = field(default_factory=list)
    pours: list[PourSpec] = field(default_factory=list)
    fills: list[FillSpec] = field(default_factory=list)
    silk_texts: list[SilkTextSpec] = field(default_factory=list)
    designator_visibility: dict[str, bool] = field(default_factory=dict)
    board_size_mil: tuple[float, float] | None = None
    board_corner_radius_mil: float = 0.0
    board_outline_polygon: list[tuple[float, float]] | list[tuple[float, float, float]] | None = None
    board_outline_vertices: list[tuple[float, float, float]] | None = None
    component_metadata_parents: dict[str, str] = field(default_factory=dict)
    fab_rules: dict[str, Any] | None = None
    stackup_copper_layers: list[int] | None = None
    stackup_layer_names: dict[int, str] = field(default_factory=dict)
    stackup_layer_roles: dict[int, str] = field(default_factory=dict)
    net_attributes: dict[str, dict[str, Any]] = field(default_factory=dict)
    preserve_manual_net_attrs: bool = True
    authored_only: bool = False  # Manual edits leave silkscreen, layer activation and fab rules alone unless explicitly specified.


_HEX_COLOR_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")

NATIVE_NET_ATTR_FIELDS: tuple[str, ...] = (
    "netType",
    "specialColor",
    "retLine",
    "differentialName",
    "isPositiveNet",
    "equalLengthGroupName",
)

# High-contrast functional palette aligned with commercial high-speed boards (dark & neutral canvas legible)
DEFAULT_INTERFACE_NET_PALETTE: dict[str, str] = {
    "DDR_DATA": "#009900",
    "DDR_STROBE": "#0000ff",
    "DDR_CLK": "#0000ff",
    "DDR_CA": "#009900",
    "EMMC": "#ffff00",
    "GMAC": "#ffff00",
    "RGMII": "#ffff00",
    "ETH": "#ffff00",
    "SDMMC": "#ffff00",
    "SDIO": "#ffff00",
    "PCIE": "#00ff00",
    "SATA": "#00ff00",
    "MIPI": "#ff00ff",
    "CSI": "#ff00ff",
    "DSI": "#ff00ff",
    "LVDS": "#ff00ff",
    "USB": "#00d4ff",
    "TYPEC": "#cccccc",
    "HDMI": "#ff6600",
    "DP": "#00d4ff",
    "CLOCK": "#ffaa00",
    "PWR": "#ff3333",
    "POWER": "#ff3333",
    "SPI": "#66ff00",
    "I2C": "#66ccff",
    "UART": "#99ccff",
    "CAN": "#ff9900",
}

_DIFF_POS_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("_DP", "_DM"),
    ("_P", "_N"),
    ("+", "-"),
    ("_T", "_C"),
    ("P", "N"),
)


def _normalize_hex_color(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if not _HEX_COLOR_RE.match(s):
        raise ValueError(f"Invalid hex specialColor {raw!r}; expected '#RRGGBB'")
    return ("#" + s.lstrip("#")).lower()


def _derive_diff_pair_name(pos_net: str, neg_net: str) -> str:
    """Derive a clean, collision-free differential pair name from `(pos_net, neg_net)` (preserving channel suffixes)."""
    p_len = 0
    max_p = min(len(pos_net), len(neg_net))
    while p_len < max_p and pos_net[p_len].upper() == neg_net[p_len].upper():
        p_len += 1
    s_len = 0
    max_s = min(len(pos_net) - p_len, len(neg_net) - p_len)
    while s_len < max_s and pos_net[len(pos_net) - 1 - s_len].upper() == neg_net[len(neg_net) - 1 - s_len].upper():
        s_len += 1
    pref = pos_net[:p_len].rstrip("_")
    suff = pos_net[len(pos_net) - s_len :] if s_len > 0 else ""
    if pref:
        if suff:
            return f"{pref}{suff}" if suff.startswith("_") else f"{pref}_{suff}"
        return pref
    pu = pos_net.upper()
    for sp, _sn in _DIFF_POS_SUFFIXES:
        if pu.endswith(sp) and len(pos_net) > len(sp):
            return pos_net[: len(pos_net) - len(sp)].rstrip("_")
    return pos_net


def _normalize_native_net_attr_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize canonical EasyEDA Pro V4 `NET` attribute keys (accepting snake_case & camelCase aliases)."""
    out: dict[str, Any] = {}
    if "specialColor" in raw or "special_color" in raw or "color" in raw:
        val = raw.get("specialColor", raw.get("special_color", raw.get("color")))
        out["specialColor"] = _normalize_hex_color(val)
    if "netType" in raw or "net_type" in raw:
        val = raw.get("netType", raw.get("net_type"))
        s = str(val).strip() if val is not None else ""
        out["netType"] = s or None
    if "differentialName" in raw or "differential_name" in raw or "diff_pair" in raw:
        val = raw.get("differentialName", raw.get("differential_name", raw.get("diff_pair")))
        s = str(val).strip() if val is not None else ""
        out["differentialName"] = s or None
    if "isPositiveNet" in raw or "is_positive_net" in raw or "is_positive" in raw:
        val = raw.get("isPositiveNet", raw.get("is_positive_net", raw.get("is_positive")))
        if val is not None:
            out["isPositiveNet"] = bool(val)
    if "equalLengthGroupName" in raw or "equal_length_group_name" in raw or "equal_length_group" in raw:
        val = raw.get("equalLengthGroupName", raw.get("equal_length_group_name", raw.get("equal_length_group")))
        s = str(val).strip() if val is not None else ""
        out["equalLengthGroupName"] = s or None
    if "retLine" in raw or "ret_line" in raw:
        val = raw.get("retLine", raw.get("ret_line"))
        if val is not None:
            out["retLine"] = bool(val)
    return out


def _infer_palette_color(
    *,
    interface_name: str = "",
    net_type: str = "",
    role: str = "",
    net_name: str = "",
) -> str | None:
    """Resolve a deterministic high-contrast functional color from interface/role/net semantics."""
    comb = f"{interface_name} {net_type} {role}".upper()
    nu = net_name.upper()
    if any(tok in comb for tok in ("DDR", "LPDDR")):
        if any(tok in nu or tok in role.upper() for tok in ("DQS", "WCK", "STROBE", "_CK", "CLK")):
            return DEFAULT_INTERFACE_NET_PALETTE["DDR_STROBE"]
        return DEFAULT_INTERFACE_NET_PALETTE["DDR_DATA"]
    for key in (
        "EMMC",
        "GMAC",
        "RGMII",
        "ETH",
        "SDMMC",
        "SDIO",
        "PCIE",
        "SATA",
        "MIPI",
        "CSI",
        "DSI",
        "LVDS",
        "TYPEC",
        "USB",
        "HDMI",
        "DP",
        "CLOCK",
        "POWER",
        "PWR",
        "SPI",
        "I2C",
        "UART",
        "CAN",
    ):
        if key in comb:
            return DEFAULT_INTERFACE_NET_PALETTE[key]
    if any(tok in nu for tok in ("DQS", "WCK")):
        return DEFAULT_INTERFACE_NET_PALETTE["DDR_STROBE"]
    if any(tok in nu for tok in ("DDR", "LPDDR")):
        return DEFAULT_INTERFACE_NET_PALETTE["DDR_DATA"]
    if any(tok in nu for tok in ("EMMC", "RGMII", "GMAC", "SDMMC", "SDIO")):
        return DEFAULT_INTERFACE_NET_PALETTE["EMMC"]
    if "PCIE" in nu:
        return DEFAULT_INTERFACE_NET_PALETTE["PCIE"]
    if any(tok in nu for tok in ("MIPI", "CSI", "DSI")):
        return DEFAULT_INTERFACE_NET_PALETTE["MIPI"]
    if "TYPEC" in nu:
        return DEFAULT_INTERFACE_NET_PALETTE["TYPEC"]
    if "USB" in nu:
        return DEFAULT_INTERFACE_NET_PALETTE["USB"]
    if "HDMI" in nu:
        return DEFAULT_INTERFACE_NET_PALETTE["HDMI"]
    return None


def _merge_net_attr_body(
    existing_body: Mapping[str, Any] | None,
    incoming: Mapping[str, Any],
    *,
    preserve_manual: bool = True,
) -> dict[str, Any]:
    """Non-destructively merge normalized `NET` attributes while preserving manual user definitions."""
    base: dict[str, Any] = {
        "netType": None,
        "specialColor": None,
        "retLine": True,
        "differentialName": None,
        "isPositiveNet": False,
        "equalLengthGroupName": None,
    }
    if existing_body:
        for k, v in existing_body.items():
            base[k] = v

    norm = _normalize_native_net_attr_dict(incoming)
    had_manual_diff = bool(str(base.get("differentialName") or "").strip())

    for fld in ("specialColor", "netType", "differentialName", "equalLengthGroupName"):
        if fld not in norm:
            continue
        cur_val = base.get(fld)
        has_manual = cur_val is not None and str(cur_val).strip() != ""
        if preserve_manual and has_manual:
            continue
        if norm[fld] is not None or not preserve_manual:
            base[fld] = norm[fld]

    if "isPositiveNet" in norm:
        if not (preserve_manual and had_manual_diff):
            base["isPositiveNet"] = bool(norm["isPositiveNet"])

    if "retLine" in norm:
        if preserve_manual and existing_body and existing_body.get("retLine") is False and norm["retLine"] is True:
            base["retLine"] = False
        else:
            base["retLine"] = bool(norm["retLine"])

    return base


def build_native_net_attributes_from_manifest(
    interface_manifest: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    existing_net_attrs: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    preserve_manual: bool = True,
) -> dict[str, dict[str, Any]]:
    """Generate native EasyEDA Pro V4 `NET` attributes from a single unified interface manifest.

    Accepts either:
      - a list of per-signal or per-group manifest dicts (supporting `net`, `nets`, `aliases`,
        `series_nets`, `diff_pairs`, `interface`, `net_type`, `role`, `color`/`specialColor`,
        `differential_name`/`differentialName`, `is_positive`/`isPositiveNet`,
        `equal_length_group`/`equalLengthGroupName`, `timing_group`, `ret_line`), OR
      - a wrapper dict with `interfaces` / `entries` / `signals` / `groups`.

    Always preserves existing manual user attributes when `preserve_manual=True`.
    """
    if isinstance(interface_manifest, Mapping):
        entries: list[Mapping[str, Any]] = []
        for k in ("interfaces", "entries", "signals", "groups"):
            val = interface_manifest.get(k)
            if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                entries.extend(item for item in val if isinstance(item, Mapping))
        if not entries and any(k in interface_manifest for k in ("net", "nets", "diff_pairs")):
            entries = [interface_manifest]
    else:
        entries = [item for item in interface_manifest if isinstance(item, Mapping)]

    existing_exact: dict[str, Mapping[str, Any]] = {}
    existing_upper: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for k, v in (existing_net_attrs or {}).items():
        if isinstance(v, Mapping):
            ks = str(k)
            existing_exact[ks] = v
            existing_upper[ks.upper()] = (ks, v)

    generated: dict[str, dict[str, Any]] = {}
    canonical_name_by_upper: dict[str, str] = {u: orig for u, (orig, _v) in existing_upper.items()}

    def _upsert(net_name: str, attrs: dict[str, Any]) -> None:
        raw_n = str(net_name or "").strip()
        if not raw_n:
            return
        canon = canonical_name_by_upper.setdefault(raw_n.upper(), raw_n)
        prior = generated.get(canon)
        if prior is None:
            ex = existing_exact.get(canon) or (existing_upper.get(canon.upper()) or (None, None))[1]
            generated[canon] = _merge_net_attr_body(ex, attrs, preserve_manual=preserve_manual)
        else:
            # Earlier manifest entries take precedence unless filling missing fields
            generated[canon] = _merge_net_attr_body(prior, attrs, preserve_manual=True)

    for item in entries:
        iface = str(item.get("interface") or item.get("functional_group") or item.get("group") or "").strip()
        net_type = str(item.get("net_type") or item.get("netType") or iface).strip() or None
        role = str(item.get("role") or item.get("signal_role") or "").strip()
        explicit_color = _normalize_hex_color(
            item.get("specialColor", item.get("special_color", item.get("color")))
        )
        eq_grp = (
            str(
                item.get("equalLengthGroupName")
                or item.get("equal_length_group_name")
                or item.get("equal_length_group")
                or item.get("timing_group")
                or ""
            ).strip()
            or None
        )
        ret_line = item.get("retLine", item.get("ret_line"))

        # 1. Explicit differential pairs in group entry: `diff_pairs: [(pos, neg), ...]` or dicts
        raw_dps = item.get("diff_pairs") or ()
        dp_handled: set[str] = set()
        for dp_item in raw_dps:
            if isinstance(dp_item, Mapping):
                p_net = str(dp_item.get("pos") or dp_item.get("pos_net") or dp_item.get("p") or "").strip()
                n_net = str(dp_item.get("neg") or dp_item.get("neg_net") or dp_item.get("n") or "").strip()
                dp_name = str(dp_item.get("name") or dp_item.get("differentialName") or "").strip()
                dp_color = _normalize_hex_color(dp_item.get("color", dp_item.get("specialColor"))) or explicit_color
                dp_eq = str(dp_item.get("equal_length_group") or dp_item.get("equalLengthGroupName") or eq_grp or "").strip() or None
            elif isinstance(dp_item, (list, tuple)) and len(dp_item) >= 2:
                p_net, n_net = str(dp_item[0]).strip(), str(dp_item[1]).strip()
                dp_name = str(dp_item[2]).strip() if len(dp_item) >= 3 and dp_item[2] else ""
                dp_color = explicit_color
                dp_eq = eq_grp
            else:
                continue
            if not p_net or not n_net:
                continue
            if not dp_name:
                dp_name = _derive_diff_pair_name(p_net, n_net)
            for leg, is_pos in ((p_net, True), (n_net, False)):
                col = dp_color or _infer_palette_color(
                    interface_name=iface, net_type=net_type or "", role=role or "DIFF", net_name=leg
                )
                payload: dict[str, Any] = {
                    "netType": net_type,
                    "specialColor": col,
                    "differentialName": dp_name,
                    "isPositiveNet": is_pos,
                    "equalLengthGroupName": dp_eq,
                }
                if ret_line is not None:
                    payload["retLine"] = bool(ret_line)
                _upsert(leg, payload)
                dp_handled.add(leg.upper())

        # 2. Single-net or net-list entries (+ aliases / series_nets)
        net_list: list[str] = []
        if item.get("net"):
            net_list.append(str(item["net"]).strip())
        for seq_k in ("nets", "aliases", "series_nets"):
            seq_v = item.get(seq_k)
            if isinstance(seq_v, Sequence) and not isinstance(seq_v, (str, bytes)):
                net_list.extend(str(x).strip() for x in seq_v if str(x).strip())

        explicit_diff_name = str(
            item.get("differentialName") or item.get("differential_name") or item.get("diff_pair") or ""
        ).strip() or None
        explicit_is_pos = item.get("isPositiveNet", item.get("is_positive_net", item.get("is_positive")))

        for net_n in net_list:
            if not net_n or net_n.upper() in dp_handled:
                continue
            col = explicit_color or _infer_palette_color(
                interface_name=iface, net_type=net_type or "", role=role, net_name=net_n
            )
            payload = {
                "netType": net_type,
                "specialColor": col,
                "equalLengthGroupName": eq_grp,
            }
            if explicit_diff_name is not None:
                payload["differentialName"] = explicit_diff_name
            if explicit_is_pos is not None:
                payload["isPositiveNet"] = bool(explicit_is_pos)
            if ret_line is not None:
                payload["retLine"] = bool(ret_line)
            _upsert(net_n, payload)

    return generated


def _polygon_to_v4_path(pts: list[tuple[float, float]]) -> list[Any]:
    if not pts:
        return []
    closed = list(pts)
    if closed[0] != closed[-1]:
        closed.append(closed[0])
    out: list[Any] = [round(closed[0][0], 3), round(closed[0][1], 3), "L"]
    for px, py in closed[1:]:
        out.extend([round(px, 3), round(py, 3)])
    return out


def _sanitize_pour_polygon(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Remove consecutive duplicate/micro-step (< 0.5 mil) and collinear vertices so EasyEDA Pro V4 accepts arbitrary N-vertex split polygons cleanly."""
    if not pts:
        return []
    raw = list(pts[:-1]) if (len(pts) >= 2 and pts[0] == pts[-1]) else list(pts)
    dedup: list[tuple[float, float]] = []
    for px, py in raw:
        rp = (round(float(px), 3), round(float(py), 3))
        if not dedup or abs(rp[0] - dedup[-1][0]) + abs(rp[1] - dedup[-1][1]) >= 0.5:
            dedup.append(rp)
    if len(dedup) >= 2 and abs(dedup[0][0] - dedup[-1][0]) + abs(dedup[0][1] - dedup[-1][1]) < 0.5:
        dedup.pop()
    if len(dedup) < 3:
        return dedup
    # Drop collinear interior points to keep V4 POUR paths crisp
    cleaned: list[tuple[float, float]] = []
    n = len(dedup)
    for i in range(n):
        ax, ay = dedup[(i - 1) % n]
        bx, by = dedup[i]
        cx, cy = dedup[(i + 1) % n]
        cross = abs((bx - ax) * (cy - by) - (by - ay) * (cx - bx))
        if cross > 1e-2:
            cleaned.append((bx, by))
    return cleaned if len(cleaned) >= 3 else dedup


def _pour_polygon_to_v4_path(pts: list[tuple[float, float]], *, force_rect: bool = False) -> list[Any]:
    """Serialize `POUR` outline for EasyEDA Pro V4:
      - Preserves arbitrary custom N-vertex polygons (L-shapes, chamfered split power/AGND islands) verbatim after vertex sanitization;
      - Uses a clean 4-corner bounding rectangle only when `force_rect=True` (for full-board background pours clipped natively to rounded `BOARD_OUTLINE`).
    """
    clean = _sanitize_pour_polygon(pts)
    if not clean:
        return []
    if force_rect and len(clean) > 4:
        xs = [p[0] for p in clean]
        ys = [p[1] for p in clean]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
        return _polygon_to_v4_path([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
    return _polygon_to_v4_path(clean)


def build_default_inner_layer_body(
    layer_id: int,
    *,
    layer_name: str | None = None,
    layer_role: str | None = None,
) -> dict[str, Any]:
    """Build a canonical EasyEDA Pro V4 inner copper `LAYER` record body."""
    palette = (
        ("#999966", "#4c4c33"),
        ("#008000", "#004000"),
        ("#00ff00", "#007f00"),
        ("#bc8e00", "#5e4700"),
        ("#70dbfa", "#386d7d"),
        ("#00cc66", "#006633"),
        ("#9966ff", "#4c337f"),
        ("#800080", "#400040"),
        ("#008080", "#004040"),
        ("#15935f", "#15492f"),
    )
    idx = max(0, int(layer_id) - 15)
    act_c, inact_c = palette[idx % len(palette)]
    body: dict[str, Any] = {
        "layerId": int(layer_id),
        "layerType": "SIGNAL",
        "layerName": layer_name or f"Inner{idx + 1}",
        "use": True,
        "show": True,
        "locked": False,
        "activeColor": act_c,
        "activateTransparency": 1,
        "inactiveColor": inact_c,
        "inactiveTransparency": 1,
    }
    if layer_role:
        body["layerRole"] = str(layer_role)
    return body


def _apply_diff_rule_fields(body: dict[str, Any], dr: Mapping[str, Any]) -> dict[str, Any]:
    """Apply differential-pair width/gap/skew/impedance fields onto a copied EasyEDA Pro DIFFER_ENTAIL RULE body."""
    import copy

    out = copy.deepcopy(body)
    rctx = out.get("ruleContext")
    if not isinstance(rctx, dict):
        rctx = {
            "unit": "mm",
            "stroWidth": {"isOpen": True, "content": [{"layerId": 1, "stroMin": 4.0, "stroMax": 12.0, "stroDef": 4.5}]},
            "spacing": {"isOpen": True, "content": [{"layerId": 1, "spacMin": 4.0, "spacDef": 4.5}]},
            "differPairLenTolerMax": 10.0,
            "toleranceUnit": "mm",
        }
        out["ruleContext"] = rctx
    sw_obj = rctx.get("stroWidth")
    if isinstance(sw_obj, dict) and isinstance(sw_obj.get("content"), list):
        for item in sw_obj["content"]:
            if not isinstance(item, dict):
                continue
            if "min_width_mil" in dr:
                item["stroMin"] = round(float(dr["min_width_mil"]), 4)
            if "default_width_mil" in dr:
                item["stroDef"] = round(float(dr["default_width_mil"]), 4)
            if "max_width_mil" in dr:
                item["stroMax"] = round(float(dr["max_width_mil"]), 4)
    sp_obj = rctx.get("spacing")
    if isinstance(sp_obj, dict) and isinstance(sp_obj.get("content"), list):
        for item in sp_obj["content"]:
            if not isinstance(item, dict):
                continue
            if "min_gap_mil" in dr:
                item["spacMin"] = round(float(dr["min_gap_mil"]), 4)
            if "default_gap_mil" in dr:
                item["spacDef"] = round(float(dr["default_gap_mil"]), 4)
    if "max_skew_mil" in dr:
        rctx["differPairLenTolerMax"] = round(float(dr["max_skew_mil"]), 4)
    if "impedance_ohm" in dr and dr["impedance_ohm"] is not None:
        rctx["impedanceOhm"] = round(float(dr["impedance_ohm"]), 2)
    if "nets" in dr and isinstance(dr["nets"], (list, tuple)):
        rctx["targetNets"] = [str(n) for n in dr["nets"]]
    if "pairs" in dr and isinstance(dr["pairs"], (list, tuple)):
        rctx["targetPairs"] = [[str(p[0]), str(p[1])] for p in dr["pairs"] if isinstance(p, (list, tuple)) and len(p) == 2]
    return out


def build_named_diff_rule_body(
    dr: Mapping[str, Any],
    template_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical EasyEDA Pro V4 named `DIFFER_ENTAIL` RULE record body."""
    import copy

    base: dict[str, Any] = (
        copy.deepcopy(dict(template_body))
        if isinstance(template_body, Mapping)
        else {
            "ruleState": "NORMAL",
            "ruleContext": {
                "unit": "mm",
                "stroWidth": {"isOpen": True, "content": [{"layerId": 1, "stroMin": 4.0, "stroMax": 12.0, "stroDef": 4.5}]},
                "spacing": {"isOpen": True, "content": [{"layerId": 1, "spacMin": 4.0, "spacDef": 4.5}]},
                "differPairLenTolerMax": 10.0,
                "toleranceUnit": "mm",
            },
        }
    )
    is_default = bool(dr.get("is_default", False)) or str(dr.get("name") or "").strip() == "differentialPair"
    base["ruleState"] = "DEFAULT" if is_default else "NORMAL"
    return _apply_diff_rule_fields(base, dr)


def named_diff_rule_key(name: str) -> str:
    """Return the canonical EasyEDA Pro V4 `RULE` key for a named differential pair rule."""
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("Named differential pair rule requires a non-empty 'name'")
    return json.dumps(["RULE", "DIFFER_ENTAIL", clean], ensure_ascii=False, separators=(",", ":"))


def apply_authored_fab_rules_to_record(
    rule_key: str,
    body: dict[str, Any],
    fab_rules: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a deep-copied EasyEDA Pro `RULE` body with explicit authored `fab_rules` applied."""
    import copy

    out = copy.deepcopy(body)
    rctx = out.get("ruleContext")
    if not isinstance(rctx, dict):
        return out

    if rule_key == '["RULE","SAFE","copperThickness1oz"]' and "copper_clearance_mil" in fab_rules:
        clr = round(float(fab_rules["copper_clearance_mil"]), 4)
        for ss in rctx.get("safeSpacing") or []:
            mat = ss.get("content") if isinstance(ss, dict) else None
            if not isinstance(mat, list):
                continue
            for row_i in range(len(mat)):
                if not isinstance(mat[row_i], list):
                    continue
                for col_i in range(len(mat[row_i])):
                    val = mat[row_i][col_i]
                    if isinstance(val, (int, float)) and val <= 10.5:
                        mat[row_i][col_i] = clr
    elif rule_key == '["RULE","TRACK","copperThickness1oz"]' and "min_track_mil" in fab_rules:
        trk_min = round(float(fab_rules["min_track_mil"]), 4)
        trk_obj = rctx.get("track")
        if isinstance(trk_obj, dict) and isinstance(trk_obj.get("content"), list):
            for item in trk_obj["content"]:
                if isinstance(item, dict) and "stroMin" in item:
                    item["stroMin"] = trk_min
                    if isinstance(item.get("stroDef"), (int, float)) and float(item["stroDef"]) < trk_min:
                        item["stroDef"] = trk_min
    elif rule_key == '["RULE","RADIUS","viaSize"]' and (
        "min_drill_mil" in fab_rules or "min_annular_ring_mil" in fab_rules
    ):
        cur_inner = float(rctx.get("minInner", 6.0))
        if "min_drill_mil" in fab_rules:
            min_inner_r = round(float(fab_rules["min_drill_mil"]) * 0.5, 4)
            rctx["minInner"] = min_inner_r
            if isinstance(rctx.get("defInner"), (int, float)) and float(rctx["defInner"]) < min_inner_r:
                rctx["defInner"] = min_inner_r
            cur_inner = min_inner_r
        if "min_annular_ring_mil" in fab_rules:
            ring_mil = float(fab_rules["min_annular_ring_mil"])
            min_outer_r = round(cur_inner + ring_mil, 4)
            rctx["minRadius"] = min_outer_r
            if isinstance(rctx.get("defRadius"), (int, float)) and float(rctx["defRadius"]) < min_outer_r:
                rctx["defRadius"] = min_outer_r
        elif "min_drill_mil" in fab_rules:
            # Ensure minRadius remains > minInner when only min_drill_mil is tightened
            cur_outer = float(rctx.get("minRadius", cur_inner + 3.0))
            if cur_outer > cur_inner + 3.0:
                rctx["minRadius"] = round(cur_inner + 3.0, 4)
    elif rule_key == '["RULE","OTHER","otherClearance"]' and "min_hole_gap_mil" in fab_rules:
        rctx["holeClearance"] = round(float(fab_rules["min_hole_gap_mil"]), 4)
    elif rule_key == '["RULE","SOLDER","solderMaskExpansion"]' and any(
        k in fab_rules for k in ("via_tented", "via_top_expan_mil", "via_bot_expan_mil")
    ):
        if "via_tented" in fab_rules:
            exp_val = -1000 if bool(fab_rules["via_tented"]) else 0
            rctx["viaTopExpan"] = exp_val
            rctx["viaBotExpan"] = exp_val
        if "via_top_expan_mil" in fab_rules:
            rctx["viaTopExpan"] = round(float(fab_rules["via_top_expan_mil"]), 4)
        if "via_bot_expan_mil" in fab_rules:
            rctx["viaBotExpan"] = round(float(fab_rules["via_bot_expan_mil"]), 4)
    elif rule_key == '["RULE","DIFFER_ENTAIL","differentialPair"]' and isinstance(
        fab_rules.get("diff_rules"), Mapping
    ):
        out = _apply_diff_rule_fields(out, fab_rules["diff_rules"])
    elif isinstance(fab_rules.get("diff_rules"), (list, tuple)):
        for dr in fab_rules["diff_rules"]:
            if not isinstance(dr, Mapping):
                continue
            rname = str(dr.get("name") or "").strip()
            if rname and rule_key == named_diff_rule_key(rname):
                out = _apply_diff_rule_fields(out, dr)
                break
    return out


def apply_patch_to_container_text(text: str, patch: PcbPatch, target_pcb_uuid: str | None = None) -> str:
    """Apply `PcbPatch` to a V4 `.epcb2` or `.epru` container text while keeping all other docs untouched."""
    raw_lines = text.splitlines()

    # Split container into document blocks starting at each DOCHEAD
    doc_blocks: list[dict[str, Any]] = []
    cur_block: dict[str, Any] | None = None

    for ln in raw_lines:
        if "||" in ln:
            h_str, rest = ln.split("||", 1)
            b_str = rest[:-1] if rest.endswith("|") else rest
            try:
                head = json.loads(h_str)
            except json.JSONDecodeError:
                head = {}
            if head.get("type") == "DOCHEAD":
                body = json.loads(b_str) if b_str.strip() else {}
                cur_block = {
                    "doc_type": str(body.get("docType") or ""),
                    "uuid": str(body.get("uuid") or ""),
                    "lines": [ln],
                }
                doc_blocks.append(cur_block)
                continue
        if cur_block is None:
            cur_block = {"doc_type": "_PREAMBLE", "uuid": "", "lines": [ln]}
            doc_blocks.append(cur_block)
        else:
            cur_block["lines"].append(ln)

    # Locate the active PCB block to patch
    pcb_blocks = [b for b in doc_blocks if b["doc_type"] == "PCB"]
    if not pcb_blocks:
        raise ValueError("No PCB document section found in V4 container")

    chosen = None
    if target_pcb_uuid:
        chosen = next((b for b in pcb_blocks if b["uuid"] == target_pcb_uuid), None)
    if chosen is None:
        chosen = max(pcb_blocks, key=lambda b: len(b["lines"]))

    # First pass on chosen PCB block: resolve final active state per record ID (respecting tombstones & ticket order)
    dochead_line = chosen["lines"][0]
    ordered_ids: list[str] = []
    rec_by_id: dict[str, tuple[int, str, str | None, dict[str, Any] | None]] = {}

    for idx, ln in enumerate(chosen["lines"][1:], start=1):
        if "||" not in ln:
            continue
        h_str, rest = ln.split("||", 1)
        b_str = rest[:-1] if rest.endswith("|") else rest
        try:
            head = json.loads(h_str)
        except json.JSONDecodeError:
            continue
        rtype = str(head.get("type") or "")
        raw_id = head.get("id")
        key = str(raw_id) if raw_id is not None else f"__NOID_{rtype}_{idx}"
        ticket = int(head.get("ticket") or 0)

        prev = rec_by_id.get(key)
        if prev is not None and prev[0] > ticket:
            continue
        if not b_str.strip():
            if rtype == "NET" and raw_id == '["NET",""]':
                if key not in ordered_ids:
                    ordered_ids.append(key)
                rec_by_id[key] = (ticket, rtype, str(raw_id), None)
                continue
            rec_by_id.pop(key, None)
            continue
        try:
            body = json.loads(b_str)
        except json.JSONDecodeError:
            continue
        if key not in ordered_ids:
            ordered_ids.append(key)
        rec_by_id[key] = (ticket, rtype, str(raw_id) if raw_id is not None else None, body)

    # Map designator -> (comp_key, des_attr_key) and existing NET records
    comp_to_des: dict[str, str] = {}
    des_to_attr_key: dict[str, str] = {}
    existing_nets: set[str] = set()
    existing_net_keys: dict[str, str] = {}
    existing_net_keys_upper: dict[str, str] = {}

    for key in ordered_ids:
        item = rec_by_id.get(key)
        if not item:
            continue
        _t, rtype, raw_id, body = item
        if rtype == "ATTR" and body and body.get("key") == "Designator":
            pid = str(body.get("parentId") or "")
            des = str(body.get("value") or "").strip()
            if pid and des:
                comp_to_des[pid] = des
                des_to_attr_key[des] = key
        elif rtype == "NET" and raw_id:
            try:
                arr = json.loads(raw_id)
                if isinstance(arr, list) and len(arr) >= 2:
                    nname = str(arr[1])
                    existing_nets.add(nname)
                    if nname:
                        existing_net_keys[nname] = key
                        existing_net_keys_upper.setdefault(nname.upper(), key)
            except json.JSONDecodeError:
                pass

    des_to_comp_key = {des: cid for cid, des in comp_to_des.items()}

    if patch.component_metadata_parents:
        metadata_keys = {"Supplier Part", "Manufacturer Part", "Value"}
        attrs = {
            (str(body.get("parentId")), body.get("key")): body
            for _ticket, kind, _id, body in rec_by_id.values()
            if kind == "ATTR" and body is not None and body.get("key") in metadata_keys
        }
        for key in ordered_ids:
            item = rec_by_id.get(key)
            if not item:
                continue
            _ticket, kind, _id, body = item
            if kind != "ATTR" or body is None or body.get("key") not in metadata_keys:
                continue
            if parent := patch.component_metadata_parents.get(str(body.get("parentId"))):
                existing = attrs.get((parent, body["key"]))
                if existing is not None and existing.get("value") not in (None, "", body.get("value")):
                    raise ValueError(f"Native synchronization changed {body['key']} for {comp_to_des.get(parent, parent)}")
                if existing is None:
                    body["parentId"] = parent
                    attrs[parent, body["key"]] = body
                else:
                    existing["value"] = body.get("value")
                    rec_by_id.pop(key)

    # Optional custom polygon outline (`board_outline_vertices` / `board_outline_polygon`),
    # board resize (`board_size_mil`), and/or rounded corner radius (`board_corner_radius_mil`)
    has_outline_verts = bool(patch.board_outline_vertices and len(patch.board_outline_vertices) >= 3)
    has_outline_poly = bool(patch.board_outline_polygon and len(patch.board_outline_polygon) >= 3)
    if has_outline_verts or has_outline_poly or patch.board_size_mil is not None or patch.board_corner_radius_mil > 0.0:
        from .eprj3_parser import filleted_polygon_to_v4_path, parse_path_points, points_bbox

        cr = round(max(0.0, float(patch.board_corner_radius_mil)), 3)

        def _axis_aligned_rect_bbox(pts: list[Any]) -> tuple[float, float, float, float] | None:
            ring = list(pts[:-1]) if (len(pts) >= 2 and (pts[0][0], pts[0][1]) == (pts[-1][0], pts[-1][1])) else list(pts)
            if len(ring) != 4:
                return None
            if any(len(p) >= 3 and float(p[2]) > 1e-3 for p in ring):
                return None
            xs = sorted({round(float(p[0]), 2) for p in ring})
            ys = sorted({round(float(p[1]), 2) for p in ring})
            if len(xs) != 2 or len(ys) != 2:
                return None
            corners = {(xs[0], ys[0]), (xs[1], ys[0]), (xs[1], ys[1]), (xs[0], ys[1])}
            if {(round(float(p[0]), 2), round(float(p[1]), 2)) for p in ring} != corners:
                return None
            return (xs[0], ys[0], xs[1], ys[1])

        raw_custom_verts: list[Any] | None = (
            list(patch.board_outline_vertices)
            if has_outline_verts
            else (list(patch.board_outline_polygon) if has_outline_poly else None)
        )
        has_per_vertex_fillet = bool(
            raw_custom_verts and any(len(v) >= 3 and float(v[2]) > 1e-3 for v in raw_custom_verts)
        )
        rect_outline_bb = _axis_aligned_rect_bbox(raw_custom_verts) if raw_custom_verts else None
        custom_poly_path: list[Any] | None = None
        if raw_custom_verts is not None:
            if has_per_vertex_fillet or (cr > 0.0 and rect_outline_bb is None):
                custom_poly_path = filleted_polygon_to_v4_path(raw_custom_verts, default_radius_mil=cr)
            elif not (cr > 0.0 and rect_outline_bb is not None):
                custom_poly_path = _polygon_to_v4_path([(float(v[0]), float(v[1])) for v in raw_custom_verts])

        def _make_outline_path(rx0_i: float, ry0_i: float, bw_i: float, bh_i: float, cr_i: float) -> list[Any]:
            if custom_poly_path is not None:
                return custom_poly_path
            if cr_i > 0.0:
                x0_i, y0_i = round(rx0_i, 3), round(ry0_i - bh_i, 3)
                x1_i, y1_i = round(rx0_i + bw_i, 3), round(ry0_i, 3)
                r_i = round(min(cr_i, bw_i * 0.45, bh_i * 0.45), 3)
                return [
                    round(x0_i + r_i, 3), y0_i, "L", round(x1_i - r_i, 3), y0_i,
                    "ARC", 90, x1_i, round(y0_i + r_i, 3), "L", x1_i, round(y1_i - r_i, 3),
                    "ARC", 90, round(x1_i - r_i, 3), y1_i, "L", round(x0_i + r_i, 3), y1_i,
                    "ARC", 90, x0_i, round(y1_i - r_i, 3), "L", x0_i, round(y0_i + r_i, 3),
                    "ARC", 90, round(x0_i + r_i, 3), y0_i,
                ]
            return ["R", round(rx0_i, 3), round(ry0_i, 3), round(bw_i, 3), round(bh_i, 3), 0, 0]

        updated_outline = False
        for key in ordered_ids:
            item = rec_by_id.get(key)
            if (
                item
                and item[1] == "POLY"
                and item[3]
                and str(item[3].get("polyType") or "").upper() != "BOARD_CUTOUT"
                and (int(item[3].get("layerId") or 0) == 11 or item[3].get("polyType") == "BOARD_OUTLINE")
            ):
                new_b = dict(item[3])
                new_b["layerId"] = 11
                new_b["polyType"] = "BOARD_OUTLINE"
                if custom_poly_path is not None:
                    new_b["path"] = custom_poly_path
                else:
                    if rect_outline_bb is not None and cr > 0.0:
                        ox1, oy1, ox2, oy2 = rect_outline_bb
                        rx0, ry0, bw, bh = ox1, oy2, ox2 - ox1, oy2 - oy1
                    elif patch.board_size_mil is not None:
                        bw, bh = patch.board_size_mil
                        rx0, ry0 = 0.0, round(bh, 3)
                    else:
                        old_p = new_b.get("path")
                        if isinstance(old_p, list) and len(old_p) >= 5 and old_p[0] == "R":
                            rx0, ry0, bw, bh = float(old_p[1]), float(old_p[2]), float(old_p[3]), float(old_p[4])
                        else:
                            old_pts = parse_path_points(old_p)
                            if not old_pts:
                                break
                            ox1, oy1, ox2, oy2 = points_bbox(old_pts)
                            rx0, ry0, bw, bh = ox1, oy2, ox2 - ox1, oy2 - oy1
                    new_b["path"] = _make_outline_path(rx0, ry0, bw, bh, cr)
                rec_by_id[key] = (item[0], item[1], item[2], new_b)
                updated_outline = True
                break
        if not updated_outline and (custom_poly_path is not None or patch.board_size_mil is not None or rect_outline_bb is not None):
            if custom_poly_path is not None:
                rect_path = custom_poly_path
            elif rect_outline_bb is not None:
                ox1, oy1, ox2, oy2 = rect_outline_bb
                rect_path = _make_outline_path(ox1, oy2, ox2 - ox1, oy2 - oy1, cr)
            else:
                assert patch.board_size_mil is not None
                bw, bh = patch.board_size_mil
                rect_path = _make_outline_path(0.0, round(bh, 3), bw, bh, cr)
            nid = _rand_id()
            ordered_ids.append(nid)
            rec_by_id[nid] = (
                0,
                "POLY",
                nid,
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": "",
                    "layerId": 11,
                    "width": 10,
                    "path": rect_path,
                    "locked": False,
                    "zIndex": -1,
                    "polyType": "BOARD_OUTLINE",
                },
            )

    # Apply component placement & silkscreen updates
    for des, pupd in patch.placements.items():
        ckey = des_to_comp_key.get(des)
        if ckey and ckey in rec_by_id:
            t0, rt0, rid0, cbody = rec_by_id[ckey]
            nb = dict(cbody)
            # Authored edits already quantized the requested fields. Preserve
            # the full source precision for a rotation-only or move-only edit.
            nb["x"] = pupd.x if patch.authored_only else round(pupd.x, 3)
            nb["y"] = pupd.y if patch.authored_only else round(pupd.y, 3)
            nb["angle"] = pupd.angle if patch.authored_only else round(pupd.angle % 360.0, 2)
            nb["layerId"] = int(pupd.layer_id)
            rec_by_id[ckey] = (t0, rt0, rid0, nb)

        akey = des_to_attr_key.get(des)
        if akey and akey in rec_by_id:
            if not patch.authored_only:
                t1, rt1, rid1, abody = rec_by_id[akey]
                nab = dict(abody)
                nab["x"] = round(pupd.silk_x if pupd.silk_x is not None else pupd.x, 3)
                nab["y"] = round(pupd.silk_y if pupd.silk_y is not None else pupd.y + 35.0, 3)
                nab["angle"] = round(pupd.silk_angle % 360.0, 2)
                nab["layerId"] = 4 if int(pupd.layer_id) == 2 else 3
                nab["mirror"] = bool(pupd.silk_mirror) if pupd.silk_mirror is not None else (int(pupd.layer_id) == 2)
                nab["origin"] = "CENTER_MIDDLE"
                if pupd.silk_visible is not None:
                    nab["valueVisible"] = bool(pupd.silk_visible)
                    if "showValue" in nab:
                        nab["showValue"] = bool(pupd.silk_visible)
                if pupd.silk_font_size is not None and pupd.silk_font_size > 0.0:
                    fs = round(float(pupd.silk_font_size), 1)
                    nab["fontSize"] = fs
                    nab["strokeWidth"] = round(max(4.0, min(8.0, fs * 0.14)), 1)
                rec_by_id[akey] = (t1, rt1, rid1, nab)
            elif pupd.update_silk:
                t1, rt1, rid1, abody = rec_by_id[akey]
                nab = dict(abody)
                if pupd.silk_x is not None:
                    nab["x"] = round(pupd.silk_x, 3)
                if pupd.silk_y is not None:
                    nab["y"] = round(pupd.silk_y, 3)
                if pupd.silk_angle_override is not None:
                    nab["angle"] = round(pupd.silk_angle_override % 360.0, 2)
                nab["layerId"] = 4 if int(pupd.layer_id) == 2 else 3
                nab["origin"] = pupd.silk_origin or "CENTER_MIDDLE"
                if pupd.silk_mirror is not None:
                    nab["mirror"] = bool(pupd.silk_mirror)
                else:
                    nab["mirror"] = int(pupd.layer_id) == 2
                if pupd.silk_visible is not None:
                    nab["valueVisible"] = bool(pupd.silk_visible)
                    if "showValue" in nab:
                        nab["showValue"] = bool(pupd.silk_visible)
                if pupd.silk_font_size is not None and pupd.silk_font_size > 0.0:
                    fs = round(float(pupd.silk_font_size), 1)
                    nab["fontSize"] = fs
                    nab["strokeWidth"] = round(max(4.0, min(8.0, fs * 0.14)), 1)
                rec_by_id[akey] = (t1, rt1, rid1, nab)
            elif ckey and ckey in rec_by_id and int(pupd.layer_id) != int(cbody.get("layerId") or 1):
                # Flipping a component top<->bottom without explicit silk coords must still keep
                # its Designator silkscreen on the matching board side with correct bottom mirroring.
                t1, rt1, rid1, abody = rec_by_id[akey]
                nab = dict(abody)
                nab["layerId"] = 4 if int(pupd.layer_id) == 2 else 3
                nab["mirror"] = int(pupd.layer_id) == 2
                rec_by_id[akey] = (t1, rt1, rid1, nab)

    # Explicit batch Designator visibility updates (e.g. hiding dense 0201/0402 silk labels)
    for des_v, vis_flag in (patch.designator_visibility or {}).items():
        akey_v = des_to_attr_key.get(des_v)
        if akey_v and akey_v in rec_by_id:
            tv, rtv, ridv, abv = rec_by_id[akey_v]
            nabv = dict(abv)
            nabv["valueVisible"] = bool(vis_flag)
            if "showValue" in nabv:
                nabv["showValue"] = bool(vis_flag)
            rec_by_id[akey_v] = (tv, rtv, ridv, nabv)

    # Clear existing unlocked copper/regions/pours (plus idempotent auto-generated EMC keepouts/slots) when requested
    auto_region_prefixes = (
        "XTAL_AN2867_",
        "BUCK_SLVA477_",
        "ETH_RJ45_ISO_",
        "KEEP_HV_",
        "HV_BARRIER_",
        "HV_RELAY_BARRIER_",
        "M3_BODY_KEEPOUT_",
        "M3_ANTIBURR_",
        "CLEAN_ISLAND_",
        "PRUNED_NO_POUR_",
    )
    pour_cleanup_region_prefixes = (
        "CLEAN_ISLAND_",
        "PRUNED_NO_POUR_",
    )
    rm_tracks = set(patch.remove_track_ids or ())
    rm_vias = set(patch.remove_via_ids or ())
    rm_regions = set(patch.remove_region_ids or ())
    rm_pours = set(patch.remove_pour_ids or ())
    rm_fills = set(patch.remove_fill_ids or ())
    rm_silk_texts = set(patch.remove_silk_text_ids or ())
    filtered_ids: list[str] = []
    for key in ordered_ids:
        item = rec_by_id.get(key)
        if not item:
            continue
        _t, rtype, _rid, body = item
        is_locked = bool(body.get("locked", False)) if body else False
        rec_name = str(body.get("name") or "") if body else ""
        if rtype == "LINE" and (key in rm_tracks or (_rid in rm_tracks)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "VIA" and (key in rm_vias or (_rid in rm_vias)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "FILL" and (key in rm_fills or (_rid in rm_fills)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "STRING" and (key in rm_silk_texts or (_rid in rm_silk_texts)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "REGION" and (key in rm_regions or (_rid in rm_regions) or (not patch.authored_only and rec_name in rm_regions)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "POUR" and (key in rm_pours or (_rid in rm_pours) or (not patch.authored_only and rec_name in rm_pours)):
            rec_by_id.pop(key, None)
            continue
        if rtype == "POURED" and rm_pours:
            if any(pid in str(_rid) for pid in rm_pours):
                rec_by_id.pop(key, None)
                continue
        if patch.clear_existing_tracks and rtype == "LINE" and (patch.clear_locked_tracks or not is_locked):
            rec_by_id.pop(key, None)
            continue
        if patch.clear_existing_vias and rtype == "VIA" and (patch.clear_locked_vias or not is_locked):
            rec_by_id.pop(key, None)
            continue
        is_owned_region = rec_name.startswith(auto_region_prefixes) or bool(body.get("agentEdaOwned")) if body else False
        if (patch.clear_all_regions or (patch.clear_existing_regions and is_owned_region)) and rtype == "REGION":
            rec_by_id.pop(key, None)
            continue
        if patch.clear_existing_cutouts and body is not None:
            lid_c = int(body.get("layerId") or 0)
            ptype_c = str(body.get("polyType") or "").upper()
            rtype_c = str(body.get("regionType") or "").upper()
            is_cutout_rec = (
                (rtype == "FILL" and lid_c in {12, 47})
                or (rtype == "POLY" and (ptype_c in {"BOARD_CUTOUT", "SLOT", "SLOTREGION", "SLOT_REGION"} or lid_c in {12, 47}))
                or (rtype in {"SLOT", "SLOTREGION", "SLOT_REGION"})
                or (rtype == "REGION" and (lid_c in {12, 47} or rtype_c in {"SLOT", "SLOTREGION", "SLOT_REGION", "BOARD_CUTOUT", "CUTOUT"}))
            )
            if is_cutout_rec:
                rec_by_id.pop(key, None)
                continue
        if patch.clear_existing_pours and rtype in {"POUR", "POURED"} and not is_locked:
            rec_by_id.pop(key, None)
            continue
        if (
            patch.clear_existing_pours
            and patch.clear_cleanup_regions
            and rtype == "REGION"
            and rec_name.startswith(pour_cleanup_region_prefixes)
        ):
            rec_by_id.pop(key, None)
            continue
        filtered_ids.append(key)

    # Ensure NET declarations exist for any newly added tracks/vias/pours or requested net_attributes
    attr_nets_by_upper: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for net_k, attr_spec in (patch.net_attributes or {}).items():
        ns = str(net_k or "").strip()
        if ns and isinstance(attr_spec, Mapping):
            attr_nets_by_upper[ns.upper()] = (ns, attr_spec)

    needed_nets = (
        {tr.net for tr in patch.tracks if tr.net}
        | {v.net for v in patch.vias if v.net}
        | {pr.net for pr in patch.pours if pr.net}
        | {fl.net for fl in patch.fills if fl.net}
        | {
            ns
            for nu, (ns, _spec) in attr_nets_by_upper.items()
            if ns not in existing_net_keys and nu not in existing_net_keys_upper
        }
    ) - existing_nets

    net_insert_idx = 0
    for idx, k in enumerate(filtered_ids):
        if rec_by_id[k][1] in {"NET", "LAYER", "PREFERENCE", "META"}:
            net_insert_idx = idx + 1

    for net_name in sorted(needed_nets):
        net_id = json.dumps(["NET", net_name], ensure_ascii=False, separators=(",", ":"))
        init_body: dict[str, Any] = {
            "netType": None,
            "specialColor": None,
            "retLine": True,
            "differentialName": None,
            "isPositiveNet": False,
            "equalLengthGroupName": None,
        }
        if net_name.upper() in attr_nets_by_upper:
            init_body = _merge_net_attr_body(
                init_body,
                attr_nets_by_upper[net_name.upper()][1],
                preserve_manual=False,
            )
        rec_by_id[net_id] = (0, "NET", net_id, init_body)
        existing_net_keys[net_name] = net_id
        existing_net_keys_upper.setdefault(net_name.upper(), net_id)
        filtered_ids.insert(net_insert_idx, net_id)
        net_insert_idx += 1

    # Non-destructively update existing NET records with `patch.net_attributes`
    for net_k, attr_spec in (patch.net_attributes or {}).items():
        ns = str(net_k or "").strip()
        if not ns or not isinstance(attr_spec, Mapping):
            continue
        target_key = existing_net_keys.get(ns) or existing_net_keys_upper.get(ns.upper())
        if not target_key or target_key not in rec_by_id:
            continue
        t_old, rt_old, rid_old, body_old = rec_by_id[target_key]
        if rt_old != "NET":
            continue
        merged_body = _merge_net_attr_body(
            body_old if isinstance(body_old, Mapping) else None,
            attr_spec,
            preserve_manual=bool(patch.preserve_manual_net_attrs),
        )
        if patch.authored_only:
            merged_body = {**(body_old or {}), "specialColor": merged_body["specialColor"]}
        rec_by_id[target_key] = (t_old, rt_old, rid_old, merged_body)

    # Append new REGION, TRACK (`LINE`), VIA, and POUR records
    for reg in patch.regions:
        rid = _rand_id()
        rbody: dict[str, Any] = {
            "partitionId": "",
            "groupId": 0,
            "layerId": int(reg.layer_id),
            "width": 1,
            "prohibitType": list(reg.prohibit_types),
            "path": [_polygon_to_v4_path(reg.polygon)],
            "locked": bool(reg.locked),
            "zIndex": -1,
            "regionType": "PROHIBIT",
        }
        if reg.name:
            rbody["name"] = reg.name
        rec_by_id[rid] = (0, "REGION", rid, rbody)
        filtered_ids.append(rid)

    if patch.cutouts:
        from .eprj3_parser import filleted_polygon_to_v4_path as _filleted_cut_path

        for cut in patch.cutouts:
            cid_s = _rand_id()
            if cut.vertices and len(cut.vertices) >= 3:
                cut_path = _filleted_cut_path(cut.vertices)
            else:
                cut_path = _polygon_to_v4_path(cut.polygon)
            if not cut_path:
                continue
            fbody: dict[str, Any] = {
                "partitionId": "",
                "groupId": 0,
                "netName": "",
                "layerId": 12,
                "width": 0.2,
                "path": [cut_path],
                "fillStyle": "SOLID",
                "locked": bool(cut.locked),
                "zIndex": -1,
                "agentEdaOwned": True,
            }
            if cut.name:
                fbody["name"] = cut.name
            rec_by_id[cid_s] = (0, "FILL", cid_s, fbody)
            filtered_ids.append(cid_s)

    if patch.fills:
        from .eprj3_parser import filleted_polygon_to_v4_path as _filleted_fill_path

        for fl in patch.fills:
            fid_s = _rand_id()
            if fl.vertices and len(fl.vertices) >= 3:
                fl_path = _filleted_fill_path(fl.vertices)
            else:
                fl_path = _polygon_to_v4_path(fl.polygon)
            if not fl_path:
                continue
            fl_body: dict[str, Any] = {
                "partitionId": "",
                "groupId": 0,
                "netName": fl.net,
                "layerId": int(fl.layer_id),
                "width": round(float(fl.width_mil), 3),
                "fillStyle": str(fl.fill_style or "SOLID").upper(),
                "path": [fl_path],
                "locked": bool(fl.locked),
                "zIndex": -1,
                "isBridgingCopper": bool(fl.is_bridging_copper),
                "networkList": [],
                "refs": None,
            }
            if fl.name:
                fl_body["name"] = fl.name
            rec_by_id[fid_s] = (0, "FILL", fid_s, fl_body)
            filtered_ids.append(fid_s)

    for st in patch.silk_texts:
        sid_s = _rand_id()
        st_body: dict[str, Any] = {
            "partitionId": "",
            "groupId": 0,
            "layerId": int(st.layer_id),
            "x": round(float(st.x), 3),
            "y": round(float(st.y), 3),
            "text": str(st.text),
            "fontFamily": str(st.font_family or "default"),
            "fontSize": round(float(st.font_size), 2),
            "strokeWidth": round(float(st.stroke_width), 2),
            "bold": 1 if st.bold else 0,
            "italic": 0,
            "origin": str(st.origin or "LEFT_BOTTOM"),
            "angle": round(float(st.angle) % 360.0, 2),
            "reverse": False,
            "expansion": 0,
            "mirror": bool(st.mirror),
            "locked": bool(st.locked),
            "zIndex": -1,
            "specialColor": "#000000",
        }
        rec_by_id[sid_s] = (0, "STRING", sid_s, st_body)
        filtered_ids.append(sid_s)

    def _via_cell(vx: float, vy: float) -> tuple[int, int]:
        return (int(math.floor(vx)), int(math.floor(vy)))

    def _canon_track_key(
        net: str, layer_id: int, x1: float, y1: float, x2: float, y2: float, width: float
    ) -> tuple[str, int, float, float, float, float, float]:
        p1 = (round(float(x1), 2), round(float(y1), 2))
        p2 = (round(float(x2), 2), round(float(y2), 2))
        if p2 < p1:
            p1, p2 = p2, p1
        return (str(net or ""), int(layer_id), p1[0], p1[1], p2[0], p2[1], round(float(width), 2))

    # Index surviving vias & tracks (e.g. preserved locked BGA vias/tracks when
    # `clear_existing_vias=True, clear_locked_vias=False`) so re-emitting cloned
    # lists never creates 0.000 mil duplicate-via / duplicate-track shorts (`PP15`).
    via_grid: dict[tuple[int, int], list[tuple[float, float, float, str, bool]]] = {}
    seen_tracks: dict[tuple[str, int, float, float, float, float, float], bool] = {}

    def _register_via(vx: float, vy: float, hole_d: float, net: str, locked: bool) -> None:
        via_grid.setdefault(_via_cell(vx, vy), []).append((vx, vy, hole_d, net, locked))

    def _find_overlapping_via(
        vx: float, vy: float, hole_d: float, net: str, *, pos_tol: float = 0.25, drill_tol: float = 0.25
    ) -> tuple[float, float, float, str, bool] | None:
        cx, cy = _via_cell(vx, vy)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ex, ey, eh, enet, elocked in via_grid.get((cx + dx, cy + dy), ()):
                    if enet != net:
                        continue
                    dist = math.hypot(vx - ex, vy - ey)
                    if dist <= pos_tol or (dist <= 0.05 and abs(hole_d - eh) <= drill_tol):
                        return (ex, ey, eh, enet, elocked)
        return None

    for key_surv in filtered_ids:
        _ts, rtype_s, _rids, body_s = rec_by_id[key_surv]
        if not body_s:
            continue
        is_locked_s = bool(body_s.get("locked", False))
        if rtype_s == "VIA":
            try:
                _register_via(
                    float(body_s.get("centerX") or 0.0),
                    float(body_s.get("centerY") or 0.0),
                    float(body_s.get("holeDiameter") or 0.0),
                    str(body_s.get("netName") or ""),
                    is_locked_s,
                )
            except (TypeError, ValueError):
                pass
        elif rtype_s == "LINE":
            try:
                tk_s = _canon_track_key(
                    str(body_s.get("netName") or ""),
                    int(body_s.get("layerId") or 0),
                    float(body_s.get("startX") or 0.0),
                    float(body_s.get("startY") or 0.0),
                    float(body_s.get("endX") or 0.0),
                    float(body_s.get("endY") or 0.0),
                    float(body_s.get("width") or 0.0),
                )
                seen_tracks[tk_s] = is_locked_s
            except (TypeError, ValueError):
                pass

    skipped_dup_tracks = 0
    skipped_dup_locked_tracks = 0
    for tr in patch.tracks:
        tk = _canon_track_key(tr.net, tr.layer_id, tr.x1, tr.y1, tr.x2, tr.y2, tr.width)
        if tk in seen_tracks:
            skipped_dup_tracks += 1
            if seen_tracks[tk]:
                skipped_dup_locked_tracks += 1
            continue
        seen_tracks[tk] = bool(tr.locked)
        tid = _rand_id()
        rec_by_id[tid] = (
            0,
            "LINE",
            tid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": tr.net,
                "layerId": int(tr.layer_id),
                "startX": round(tr.x1, 3),
                "startY": round(tr.y1, 3),
                "endX": round(tr.x2, 3),
                "endY": round(tr.y2, 3),
                "width": round(tr.width, 3),
                "locked": bool(tr.locked),
                "zIndex": -1,
            },
        )
        filtered_ids.append(tid)

    skipped_dup_vias = 0
    skipped_dup_locked_vias = 0
    for v in patch.vias:
        vx_r, vy_r, vh_r = round(float(v.x), 3), round(float(v.y), 3), round(float(v.hole_d), 3)
        vnet = str(v.net or "")
        dup_hit = _find_overlapping_via(vx_r, vy_r, vh_r, vnet)
        if dup_hit is not None:
            skipped_dup_vias += 1
            if dup_hit[4]:
                skipped_dup_locked_vias += 1
            continue
        _register_via(vx_r, vy_r, vh_r, vnet, bool(v.locked))
        vid = _rand_id()
        rec_by_id[vid] = (
            0,
            "VIA",
            vid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": v.net,
                "ruleName": "viaSize",
                "centerX": vx_r,
                "centerY": vy_r,
                "holeDiameter": vh_r,
                "viaDiameter": round(v.via_d, 3),
                "viaType": "NORMAL",
                "topSolderExpansion": v.top_solder_expansion,
                "bottomSolderExpansion": v.bottom_solder_expansion,
                "unusedInnerLayers": [],
                "locked": bool(v.locked),
                "zIndex": -1,
            },
        )
        filtered_ids.append(vid)

    if skipped_dup_vias or skipped_dup_tracks:
        _LOG.warning(
            "pcb_writer deduplicated %d via(s) (%d overlapping preserved locked) and %d track(s) (%d matching preserved locked)",
            skipped_dup_vias,
            skipped_dup_locked_vias,
            skipped_dup_tracks,
            skipped_dup_locked_tracks,
        )

    for pr in patch.pours:
        pid = _rand_id()
        rec_by_id[pid] = (
            0,
            "POUR",
            pid,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": pr.net,
                "layerId": int(pr.layer_id),
                "width": 0.2,
                "name": pr.name,
                "order": int(pr.order),
                "path": [_pour_polygon_to_v4_path(pr.polygon, force_rect=bool(getattr(pr, "force_rect", False)))],
                "pourType": {"pourType": "SOLID", "fineness": int(getattr(pr, "fineness", 3))},
                "keepIsland": bool(getattr(pr, "keep_island", False)),
                "locked": False,
                "zIndex": -1,
            },
        )
        filtered_ids.append(pid)

    # Explicit authored stackup activation & layer naming/roles (supports 2/4/6/8/10/12L)
    if patch.stackup_copper_layers is not None:
        target_cu = {int(lid) for lid in patch.stackup_copper_layers}
        seen_cu_lids: set[int] = set()
        last_layer_idx = 0
        for idx_k, k_lay in enumerate(filtered_ids):
            _rt_l, rtype_l, _rid_l, body_l = rec_by_id[k_lay]
            if rtype_l == "LAYER" and isinstance(body_l, dict):
                last_layer_idx = idx_k + 1
                lid_l = int(body_l.get("layerId") or 0)
                if lid_l in {1, 2} or 15 <= lid_l <= 46:
                    seen_cu_lids.add(lid_l)
                    active = lid_l in target_cu
                    body_l["use"] = active
                    body_l["show"] = active
                    if lid_l in patch.stackup_layer_names:
                        body_l["layerName"] = str(patch.stackup_layer_names[lid_l])
                    if lid_l in patch.stackup_layer_roles:
                        body_l["layerRole"] = str(patch.stackup_layer_roles[lid_l])
        missing_cu = sorted(lid for lid in target_cu if lid not in seen_cu_lids and 15 <= lid <= 46)
        for lid_m in missing_cu:
            rec_key = json.dumps(["LAYER", lid_m], separators=(",", ":"))
            body_m = build_default_inner_layer_body(
                lid_m,
                layer_name=patch.stackup_layer_names.get(lid_m),
                layer_role=patch.stackup_layer_roles.get(lid_m),
            )
            rec_by_id[rec_key] = (0, "LAYER", rec_key, body_m)
            filtered_ids.insert(last_layer_idx, rec_key)
            last_layer_idx += 1

    # Auto-activate any inner copper LAYER records (15..46) referenced by newly written tracks or pours
    used_inner_lids = {
        int(x.layer_id)
        for x in (*patch.tracks, *patch.pours)
        if 15 <= int(x.layer_id) <= 46
    }
    if used_inner_lids and not patch.authored_only:
        for k_lay in filtered_ids:
            _rt_l, rtype_l, _rid_l, body_l = rec_by_id[k_lay]
            if rtype_l == "LAYER" and isinstance(body_l, dict):
                lid_l = int(body_l.get("layerId") or 0)
                if lid_l in used_inner_lids and not body_l.get("use", False):
                    body_l["use"] = True
                    body_l["show"] = True

    # For multi-layer solid inner planes (L15..L46) or explicit `fab_rules` (`v3.17.2` / Wave 7), sync EasyEDA Pro V4's
    # native `RULE` table (copper clearance, min track width, min via outer/drill radius, hole-to-hole clearance,
    # differential pair rules, and solid direct via thermal relief) so native `pcb-drc` validates against true stackup fabrication rules!
    has_inner_pours = any(15 <= int(pr.layer_id) <= 46 for pr in patch.pours)
    has_6plus_copper = (
        len(used_inner_lids) >= 3
        or any(lid >= 17 for lid in used_inner_lids)
        or (patch.stackup_copper_layers is not None and len(patch.stackup_copper_layers) >= 6)
    )
    fr_sync = dict(patch.fab_rules or {})
    if patch.authored_only:
        if fr_sync:
            default_diff_tpl: dict[str, Any] | None = None
            last_rule_idx = 0
            for idx_r, k_rule in enumerate(filtered_ids):
                t_old, rtype_r, rid_r, body_r = rec_by_id[k_rule]
                if rtype_r != "RULE" or not isinstance(body_r, dict):
                    continue
                last_rule_idx = idx_r + 1
                if k_rule == '["RULE","DIFFER_ENTAIL","differentialPair"]':
                    default_diff_tpl = body_r
                new_body = apply_authored_fab_rules_to_record(k_rule, body_r, fr_sync)
                if new_body != body_r:
                    rec_by_id[k_rule] = (t_old, rtype_r, rid_r, new_body)
            # Synthesize newly declared named DIFFER_ENTAIL impedance rule classes (e.g. 80/85/90/100 ohm)
            if isinstance(fr_sync.get("diff_rules"), (list, tuple)):
                ins_pos = last_rule_idx if last_rule_idx > 0 else len(filtered_ids)
                for dr in fr_sync["diff_rules"]:
                    if not isinstance(dr, Mapping):
                        continue
                    rname = str(dr.get("name") or "").strip()
                    if not rname:
                        continue
                    rkey = named_diff_rule_key(rname)
                    if rkey in rec_by_id:
                        continue
                    rbody = build_named_diff_rule_body(dr, default_diff_tpl)
                    rec_by_id[rkey] = (0, "RULE", rkey, rbody)
                    filtered_ids.insert(ins_pos, rkey)
                    ins_pos += 1
            # Synthesize solderMaskExpansion rule when via_tented / via_*_expan_mil is requested on a board lacking it
            solder_rkey = '["RULE","SOLDER","solderMaskExpansion"]'
            if solder_rkey not in rec_by_id and any(
                k in fr_sync for k in ("via_tented", "via_top_expan_mil", "via_bot_expan_mil")
            ):
                base_solder = {
                    "ruleState": "DEFAULT",
                    "ruleContext": {
                        "unit": "mil",
                        "padTopExpan": 2,
                        "padBotExpan": 2,
                        "viaTopExpan": 0,
                        "viaBotExpan": 0,
                        "testPointTopExpan": 2,
                        "testPointBotExpan": 2,
                    },
                }
                solder_body = apply_authored_fab_rules_to_record(solder_rkey, base_solder, fr_sync)
                rec_by_id[solder_rkey] = (0, "RULE", solder_rkey, solder_body)
                ins_s = last_rule_idx if last_rule_idx > 0 else len(filtered_ids)
                filtered_ids.insert(ins_s, solder_rkey)
    else:
        if has_6plus_copper and not fr_sync:
            fr_sync = {
                "copper_clearance_mil": 4.5,
                "min_track_mil": 4.5,
                "min_drill_mil": 8.0,
                "min_annular_ring_mil": 3.0,
                "min_hole_gap_mil": 8.0,
            }
        if has_inner_pours or fr_sync:
            clr_lim = max(3.5, round(float(fr_sync["copper_clearance_mil"]) - 0.2, 3)) if "copper_clearance_mil" in fr_sync else None
            trk_lim = max(3.5, round(float(fr_sync["min_track_mil"]) - 0.2, 3)) if "min_track_mil" in fr_sync else None
            drill_lim = float(fr_sync["min_drill_mil"]) if "min_drill_mil" in fr_sync else None
            ring_lim = float(fr_sync.get("min_annular_ring_mil", 3.0)) if drill_lim is not None else None
            hole_gap_lim = float(fr_sync["min_hole_gap_mil"]) if "min_hole_gap_mil" in fr_sync else None

            for k_rule in filtered_ids:
                _rt_old, rtype_r, _rid_r, body_r = rec_by_id[k_rule]
                if rtype_r != "RULE" or not isinstance(body_r, dict):
                    continue
                rctx = body_r.get("ruleContext")
                if not isinstance(rctx, dict):
                    continue
                if k_rule == '["RULE","SAFE","copperThickness1oz"]':
                    for ss in rctx.get("safeSpacing") or []:
                        mat = ss.get("content") if isinstance(ss, dict) else None
                        if not isinstance(mat, list):
                            continue
                        if clr_lim is not None:
                            for row_i in range(len(mat)):
                                if not isinstance(mat[row_i], list):
                                    continue
                                for col_i in range(len(mat[row_i])):
                                    val = mat[row_i][col_i]
                                    # Cap copper-to-copper cells (<= 10.5 mil) while keeping >= 11.8 mil board-outline/slot cells intact
                                    if isinstance(val, (int, float)) and val <= 10.5:
                                        mat[row_i][col_i] = min(float(val), clr_lim)
                        elif has_inner_pours and len(mat) > 7 and isinstance(mat[7], list):
                            mat[7] = [min(float(v), 6.0) if isinstance(v, (int, float)) else v for v in mat[7]]
                            for row_i in range(8, len(mat)):
                                if isinstance(mat[row_i], list) and len(mat[row_i]) > 7 and isinstance(mat[row_i][7], (int, float)):
                                    mat[row_i][7] = min(float(mat[row_i][7]), 6.0)
                elif k_rule == '["RULE","TRACK","copperThickness1oz"]' and trk_lim is not None:
                    trk_obj = rctx.get("track")
                    if isinstance(trk_obj, dict) and isinstance(trk_obj.get("content"), list):
                        for item in trk_obj["content"]:
                            if isinstance(item, dict) and "stroMin" in item:
                                item["stroMin"] = min(float(item["stroMin"]), trk_lim)
                elif k_rule == '["RULE","RADIUS","viaSize"]' and drill_lim is not None and ring_lim is not None:
                    min_inner_r = round(max(2.0, (drill_lim - 0.4) * 0.5), 3)
                    min_outer_r = round(max(min_inner_r + 1.5, (drill_lim + 2.0 * ring_lim - 0.6) * 0.5), 3)
                    if isinstance(rctx.get("minRadius"), (int, float)):
                        rctx["minRadius"] = min(float(rctx["minRadius"]), min_outer_r)
                    if isinstance(rctx.get("minInner"), (int, float)):
                        rctx["minInner"] = min(float(rctx["minInner"]), min_inner_r)
                elif k_rule == '["RULE","OTHER","otherClearance"]' and hole_gap_lim is not None:
                    if isinstance(rctx.get("holeClearance"), (int, float)):
                        rctx["holeClearance"] = min(float(rctx["holeClearance"]), round(min(hole_gap_lim, 7.87) if has_6plus_copper else hole_gap_lim, 3))
                elif k_rule == '["RULE","COPPER","copperRegion"]' and has_inner_pours:
                    sgl = rctx.get("sglPad")
                    if isinstance(sgl, dict):
                        sgl["content"] = [{"layerId": 1, "connType": "DIVERGENCE", "spoSpac": 6, "spoWidth": 6, "spoAng": 45}]
                    mul = rctx.get("mulPad")
                    if isinstance(mul, dict):
                        all_cu_lids = sorted({1, 2} | used_inner_lids)
                        mul["content"] = [{"layerId": lid_m, "connType": "DIRECT"} for lid_m in all_cu_lids]

    # Renumber tickets strictly 1..N in file order so V4 eventual-consistency & `validate.js` pass 100%
    rebuilt_pcb_lines = [dochead_line]
    for ticket_no, key in enumerate(filtered_ids, start=1):
        _old_t, rtype, raw_id, body = rec_by_id[key]
        rebuilt_pcb_lines.append(_fmt_record(rtype, ticket_no, raw_id, body))
    chosen["lines"] = rebuilt_pcb_lines

    out_lines = [ln for blk in doc_blocks for ln in blk["lines"]]
    return "\n".join(out_lines) + "\n"


def write_pcb_patch(project_path: Path, patch: PcbPatch, out_path: Path | None = None, target_pcb_uuid: str | None = None) -> Path:
    """Apply `PcbPatch` to an `.eprj3` folder, `.epcb2` file, or `.epro2` zip archive."""
    src = project_path.resolve()
    if src.is_file() and src.suffix.lower() == ".eprj3":
        src = src.parent

    if src.is_dir():
        epcb_files = sorted(p for p in src.glob("pcb/*.epcb2") if p.is_file())
        if not epcb_files:
            epcb_files = sorted(p for p in src.rglob("*.epcb2") if ".tmp" not in p.parts)
        if not epcb_files:
            raise FileNotFoundError(f"No .epcb2 file found inside {src}")
        target_file = epcb_files[0]
        patched = apply_patch_to_container_text(target_file.read_text(encoding="utf-8", errors="replace"), patch, target_pcb_uuid)
        if out_path is not None:
            resolved_out = out_path.resolve()
            if resolved_out.suffix.lower() in {".epcb2", ".epru"}:
                dest_file = resolved_out
                dest_file.parent.mkdir(parents=True, exist_ok=True)
            else:
                if resolved_out != src:
                    shutil.copytree(src, resolved_out, dirs_exist_ok=True)
                dest_file = resolved_out / target_file.relative_to(src)
                dest_file.parent.mkdir(parents=True, exist_ok=True)
        else:
            dest_file = target_file
        dest_file.write_text(patched, encoding="utf-8")
        return dest_file

    if src.is_file() and src.suffix.lower() in {".epcb2", ".epru"}:
        patched = apply_patch_to_container_text(src.read_text(encoding="utf-8", errors="replace"), patch, target_pcb_uuid)
        dest_file = out_path.resolve() if out_path else src
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(patched, encoding="utf-8")
        return dest_file

    if src.is_file() and src.suffix.lower() == ".epro2":
        dest_zip = out_path.resolve() if out_path else src
        dest_zip.parent.mkdir(parents=True, exist_ok=True)
        entries: list[tuple[zipfile.ZipInfo, bytes]] = []
        patched_any = False
        with zipfile.ZipFile(src, "r") as zf:
            for info in zf.infolist():
                raw_bytes = zf.read(info.filename)
                if not patched_any and info.filename.lower().endswith((".epcb2", ".epru")):
                    txt = raw_bytes.decode("utf-8", errors="replace")
                    if '"docType":"PCB"' in txt or '"docType": "PCB"' in txt:
                        new_txt = apply_patch_to_container_text(txt, patch, target_pcb_uuid)
                        raw_bytes = new_txt.encode("utf-8")
                        patched_any = True
                entries.append((info, raw_bytes))
        if not patched_any:
            raise ValueError(f"No PCB container found inside archive {src}")
        with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info, data in entries:
                zout.writestr(info.filename, data)
        return dest_zip

    raise FileNotFoundError(f"Unsupported PCB target path: {project_path}")


def _parse_xy_pair(item: dict[str, Any], k_mil: str, k_mm: str) -> tuple[float, float] | None:
    if k_mil in item and item[k_mil] is not None:
        v = item[k_mil]
        return (float(v[0]), float(v[1]))
    if k_mm in item and item[k_mm] is not None:
        v = item[k_mm]
        return (round(float(v[0]) / 0.0254, 3), round(float(v[1]) / 0.0254, 3))
    return None


def _parse_poly_from_dict(item: dict[str, Any]) -> list[tuple[float, float]]:
    if "polygon_mil" in item and item["polygon_mil"]:
        return [(float(pt[0]), float(pt[1])) for pt in item["polygon_mil"]]
    if "polygon_mm" in item and item["polygon_mm"]:
        return [(round(float(pt[0]) / 0.0254, 3), round(float(pt[1]) / 0.0254, 3)) for pt in item["polygon_mm"]]
    if "rect_mil" in item and item["rect_mil"]:
        x1, y1, x2, y2 = (float(v) for v in item["rect_mil"])
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if "rect_mm" in item and item["rect_mm"]:
        x1, y1, x2, y2 = (round(float(v) / 0.0254, 3) for v in item["rect_mm"])
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if "polygon" in item and item["polygon"]:
        return [(float(pt[0]), float(pt[1])) for pt in item["polygon"]]
    return []


def apply_pcb_patch_dict(
    project_path: Path,
    patch_dict: dict[str, Any],
    *,
    out_path: Path | None = None,
    target_pcb_uuid: str | None = None,
) -> dict[str, Any]:
    """Apply an Agent-authored surgical JSON patch directly to an `.eprj3`/`.epcb2`/`.epro2` PCB."""
    from .eprj3_parser import active_copper_layers, load_project_docs, parse_pcb_from_docs

    docs = load_project_docs(project_path)
    pcb = parse_pcb_from_docs(docs)
    cu_layers = active_copper_layers(pcb)

    placements: dict[str, PlacementUpdate] = {}
    for ref, spec in (patch_dict.get("placements") or {}).items():
        if not isinstance(spec, dict):
            continue
        xy = _parse_xy_pair(spec, "pos_mil", "pos_mm")
        if xy is None:
            if "x_mm" in spec and "y_mm" in spec:
                xy = (round(float(spec["x_mm"]) / 0.0254, 3), round(float(spec["y_mm"]) / 0.0254, 3))
            elif "x" in spec and "y" in spec:
                xy = (float(spec["x"]), float(spec["y"]))
            else:
                comp = pcb.components.get(ref)
                if comp is None:
                    raise ValueError(f"placements['{ref}'] missing x/y coordinates and component not found")
                xy = (comp.x, comp.y)
        side_raw = str(spec.get("side") or "").strip().lower()
        lid = int(spec["layer_id"]) if "layer_id" in spec else (2 if side_raw in {"bottom", "bot", "back", "b"} else (1 if side_raw else (pcb.components[ref].layer_id if ref in pcb.components else 1)))
        ang = float(spec.get("angle", pcb.components[ref].angle if ref in pcb.components else 0.0))
        placements[ref] = PlacementUpdate(
            x=xy[0],
            y=xy[1],
            angle=ang,
            layer_id=lid,
            silk_x=float(spec["silk_x"]) if spec.get("silk_x") is not None else None,
            silk_y=float(spec["silk_y"]) if spec.get("silk_y") is not None else None,
            silk_angle=float(spec.get("silk_angle", 0.0)),
            silk_visible=bool(spec["silk_visible"]) if "silk_visible" in spec else None,
            silk_font_size=float(spec["silk_font_size"]) if spec.get("silk_font_size") is not None else None,
        )

    tracks: list[TrackSpec] = []
    for item in (patch_dict.get("add_tracks") or patch_dict.get("tracks") or ()):
        scale = (1.0 / 0.0254) if str(item.get("unit") or "mil").lower() == "mm" else 1.0
        w_mil = float(item["width_mm"]) / 0.0254 if "width_mm" in item else float(item.get("width", item.get("width_mil", 6.0))) * scale
        if "points_mm" in item or "points_mil" in item or "points" in item:
            pts = (
                [(round(float(p[0]) / 0.0254, 3), round(float(p[1]) / 0.0254, 3)) for p in item["points_mm"]]
                if "points_mm" in item
                else [(float(p[0]) * scale, float(p[1]) * scale) for p in (item.get("points_mil") or item["points"])]
            )
            for (x1, y1), (x2, y2) in zip(pts, pts[1:], strict=False):
                tracks.append(TrackSpec(str(item["net"]), int(item.get("layer_id", item.get("layer", 1))), x1, y1, x2, y2, w_mil, bool(item.get("locked", False))))
        else:
            x1 = float(item["x1_mm"]) / 0.0254 if "x1_mm" in item else float(item["x1"]) * scale
            y1 = float(item["y1_mm"]) / 0.0254 if "y1_mm" in item else float(item["y1"]) * scale
            x2 = float(item["x2_mm"]) / 0.0254 if "x2_mm" in item else float(item["x2"]) * scale
            y2 = float(item["y2_mm"]) / 0.0254 if "y2_mm" in item else float(item["y2"]) * scale
            tracks.append(TrackSpec(str(item["net"]), int(item.get("layer_id", item.get("layer", 1))), x1, y1, x2, y2, w_mil, bool(item.get("locked", False))))

    vias: list[ViaSpec] = []
    default_vd, default_hd = (14.0, 8.0) if len(cu_layers) >= 6 else (24.2, 12.1)
    for item in (patch_dict.get("add_vias") or patch_dict.get("vias") or ()):
        scale = (1.0 / 0.0254) if str(item.get("unit") or "mil").lower() == "mm" else 1.0
        vx = float(item["x_mm"]) / 0.0254 if "x_mm" in item else float(item["x"]) * scale
        vy = float(item["y_mm"]) / 0.0254 if "y_mm" in item else float(item["y"]) * scale
        vd = float(item["via_d_mm"]) / 0.0254 if "via_d_mm" in item else float(item.get("via_d", item.get("via_od_mil", default_vd)))
        hd = float(item["hole_d_mm"]) / 0.0254 if "hole_d_mm" in item else float(item.get("hole_d", item.get("via_drill_mil", default_hd)))
        vias.append(ViaSpec(str(item["net"]), vx, vy, vd, hd, bool(item.get("locked", False))))

    regions: list[RegionSpec] = []
    for idx_r, item in enumerate(patch_dict.get("add_regions") or patch_dict.get("add_keepouts") or patch_dict.get("keepouts") or ()):
        poly = _parse_poly_from_dict(item)
        if len(poly) < 3:
            raise ValueError(f"keepout[{idx_r}] requires rect_mm/rect_mil/polygon_mm/polygon_mil")
        raw_layers = item.get("layers", item.get("layer_id", item.get("layer", [1])))
        if raw_layers == "all" or raw_layers == ["all"]:
            target_lids = list(cu_layers)
        elif isinstance(raw_layers, int):
            target_lids = [raw_layers]
        else:
            target_lids = [int(x) for x in raw_layers]
        prohibit = list(item.get("prohibit", item.get("prohibit_types", ["POUR", "TRACK", "VIA"])))
        base_name = str(item.get("name") or f"AGENT_KEEPOUT_{idx_r}")
        for lid_r in target_lids:
            regions.append(RegionSpec(lid_r, poly, prohibit, name=f"{base_name}_L{lid_r}" if len(target_lids) > 1 else base_name, locked=bool(item.get("locked", True))))

    cutouts: list[CutoutSlotSpec] = []
    mm2mil = 1.0 / 0.0254
    from .eprj3_parser import circle_vertices, expand_filleted_polygon, stadium_slot_vertices

    def _parse_patch_cutout(item_c: Any, idx_c: int, default_scale: float) -> CutoutSlotSpec:
        if isinstance(item_c, list):
            if len(item_c) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item_c):
                x1c, y1c, x2c, y2c = (round(float(v) * default_scale, 3) for v in item_c)
                poly_c = [(x1c, y1c), (x2c, y1c), (x2c, y2c), (x1c, y2c)]
                return CutoutSlotSpec(polygon=poly_c, name=f"AGENT_CUTOUT_{idx_c}", locked=True)
            verts_c = [
                (
                    round(float(pt[0]) * default_scale, 3),
                    round(float(pt[1]) * default_scale, 3),
                    round(float(pt[2]) * default_scale, 3) if len(pt) >= 3 else 0.0,
                )
                for pt in item_c
            ]
            poly_c = expand_filleted_polygon(verts_c) if any(v[2] > 1e-3 for v in verts_c) else [(v[0], v[1]) for v in verts_c]
            return CutoutSlotSpec(polygon=poly_c, name=f"AGENT_CUTOUT_{idx_c}", locked=True, vertices=verts_c if any(v[2] > 1e-3 for v in verts_c) else None)
        if not isinstance(item_c, dict):
            raise ValueError(f"cutout[{idx_c}] must be an object or coordinate list")
        cname = str(item_c.get("name") or f"AGENT_CUTOUT_{idx_c}")
        locked_c = bool(item_c.get("locked", True))
        ctype = str(item_c.get("type") or item_c.get("shape") or "").strip().lower()
        raw_circ = item_c.get("circle_mil") or item_c.get("circle_mm") or item_c.get("circle")
        if raw_circ is not None or ctype == "circle" or ("cx" in item_c and "cy" in item_c and any(k in item_c for k in ("r", "radius", "d", "diameter"))):
            sc_c = mm2mil if ("circle_mm" in item_c or (default_scale != 1.0 and "circle_mil" not in item_c)) else 1.0
            src_c = raw_circ if raw_circ is not None else item_c
            if isinstance(src_c, (list, tuple)) and len(src_c) == 3:
                cx_c, cy_c, r_c = (float(src_c[0]) * sc_c, float(src_c[1]) * sc_c, float(src_c[2]) * sc_c)
            else:
                cx_c = float(src_c["cx"]) * sc_c
                cy_c = float(src_c["cy"]) * sc_c
                r_c = (float(src_c["r"]) if "r" in src_c else (float(src_c["radius"]) if "radius" in src_c else float(src_c.get("d", src_c["diameter"])) * 0.5)) * sc_c
            verts_c = circle_vertices(cx_c, cy_c, r_c)
            return CutoutSlotSpec(polygon=expand_filleted_polygon(verts_c), name=cname, locked=locked_c, vertices=verts_c)
        raw_slot = item_c.get("slot_mil") or item_c.get("slot_mm") or item_c.get("slot")
        if raw_slot is not None or ctype == "slot" or ({"x1", "y1", "x2", "y2", "width"} <= item_c.keys()):
            sc_s = mm2mil if ("slot_mm" in item_c or (default_scale != 1.0 and "slot_mil" not in item_c)) else 1.0
            src_s = raw_slot if raw_slot is not None else item_c
            if isinstance(src_s, (list, tuple)) and len(src_s) == 5:
                sx1, sy1, sx2, sy2, sw = (float(v) * sc_s for v in src_s)
            else:
                sx1, sy1, sx2, sy2 = (float(src_s["x1"]) * sc_s, float(src_s["y1"]) * sc_s, float(src_s["x2"]) * sc_s, float(src_s["y2"]) * sc_s)
                sw = float(src_s.get("width", src_s.get("w"))) * sc_s
            verts_c = stadium_slot_vertices(sx1, sy1, sx2, sy2, sw)
            return CutoutSlotSpec(polygon=expand_filleted_polygon(verts_c), name=cname, locked=locked_c, vertices=verts_c)
        for pk, psc in (
            ("vertices_mil", 1.0),
            ("vertices_mm", mm2mil),
            ("polygon_mil", 1.0),
            ("polygon_mm", mm2mil),
            ("polygon", default_scale),
        ):
            if item_c.get(pk):
                cr_p = round(float(item_c.get("corner_radius", 0.0)) * psc, 3)
                verts_c = [
                    (
                        round(float(pt[0]) * psc, 3),
                        round(float(pt[1]) * psc, 3),
                        round(float(pt[2]) * psc, 3) if len(pt) >= 3 else cr_p,
                    )
                    for pt in item_c[pk]
                ]
                has_r = any(v[2] > 1e-3 for v in verts_c)
                poly_c = expand_filleted_polygon(verts_c) if has_r else [(v[0], v[1]) for v in verts_c]
                return CutoutSlotSpec(polygon=poly_c, name=cname, locked=locked_c, vertices=verts_c if has_r else None)
        poly_c = _parse_poly_from_dict(item_c)
        if not poly_c and ({"x1", "y1", "x2", "y2"} <= item_c.keys() or "rect" in item_c):
            raw_r = item_c.get("rect")
            if isinstance(raw_r, (list, tuple)) and len(raw_r) == 4:
                x1r, y1r, x2r, y2r = (round(float(v) * default_scale, 3) for v in raw_r)
            else:
                x1r, y1r, x2r, y2r = (
                    round(float(item_c["x1"]) * default_scale, 3),
                    round(float(item_c["y1"]) * default_scale, 3),
                    round(float(item_c["x2"]) * default_scale, 3),
                    round(float(item_c["y2"]) * default_scale, 3),
                )
            poly_c = [(x1r, y1r), (x2r, y1r), (x2r, y2r), (x1r, y2r)]
        if len(poly_c) < 3:
            raise ValueError(f"cutout[{idx_c}] requires rect/slot/circle/polygon geometry")
        return CutoutSlotSpec(polygon=poly_c, name=cname, locked=locked_c)

    for c_key, c_sc in (
        ("add_cutouts", 1.0),
        ("cutouts", 1.0),
        ("cutouts_mil", 1.0),
        ("cutouts_mm", mm2mil),
    ):
        for raw_cut in (patch_dict.get(c_key) or ()):
            cutouts.append(_parse_patch_cutout(raw_cut, len(cutouts), c_sc))

    pours: list[PourSpec] = []
    bx1, by1, bx2, by2 = pcb.board_bbox
    default_pour_poly = [(bx1 + 20.0, by1 + 20.0), (bx2 - 20.0, by1 + 20.0), (bx2 - 20.0, by2 - 20.0), (bx1 + 20.0, by2 - 20.0)]
    for idx_p, item in enumerate(patch_dict.get("add_pours") or patch_dict.get("pours") or ()):
        poly = _parse_poly_from_dict(item) or default_pour_poly
        lid_p = int(item.get("layer_id", item.get("layer", 1)))
        net_p = str(item["net"])
        pours.append(
            PourSpec(
                net=net_p,
                layer_id=lid_p,
                polygon=poly,
                name=str(item.get("name") or f"POUR_L{lid_p}_{net_p}_{idx_p}"),
                order=int(item.get("order", 0)),
                fineness=int(item.get("fineness", 3)),
                keep_island=bool(item.get("keep_island", False)),
                force_rect=bool(item.get("force_rect", False)),
            )
        )

    b_size = _parse_xy_pair(patch_dict, "board_size_mil", "board_size_mm")
    cr_mil = float(patch_dict["corner_radius_mm"]) * mm2mil if patch_dict.get("corner_radius_mm") is not None else float(patch_dict.get("corner_radius_mil", 0.0))
    outline_verts: list[tuple[float, float, float]] | None = None
    outline_poly: list[tuple[float, float]] | None = None
    for o_key, o_sc in (
        ("outline_polygon_mil", 1.0),
        ("outline_polygon_mm", mm2mil),
        ("board_outline_mil", 1.0),
        ("board_outline_mm", mm2mil),
    ):
        if patch_dict.get(o_key):
            raw_ov = patch_dict[o_key]
            outline_verts = [
                (
                    round(float(pt[0]) * o_sc, 3),
                    round(float(pt[1]) * o_sc, 3),
                    round(float(pt[2]) * o_sc, 3) if len(pt) >= 3 else cr_mil,
                )
                for pt in raw_ov
            ]
            outline_poly = [(v[0], v[1]) for v in outline_verts]
            break
    if outline_verts is None and patch_dict.get("outline_preset"):
        from .board_plan import get_outline_preset_vertices_mil

        outline_verts = list(get_outline_preset_vertices_mil(str(patch_dict["outline_preset"])))
        outline_poly = [(v[0], v[1]) for v in outline_verts]

    patch = PcbPatch(
        placements=placements,
        clear_existing_tracks=bool(patch_dict.get("clear_tracks", patch_dict.get("clear_existing_tracks", False))),
        clear_existing_vias=bool(patch_dict.get("clear_vias", patch_dict.get("clear_existing_vias", False))),
        clear_locked_tracks=bool(patch_dict.get("clear_locked_tracks", False)),
        clear_locked_vias=bool(patch_dict.get("clear_locked_vias", False)),
        clear_existing_regions=bool(patch_dict.get("clear_regions", patch_dict.get("clear_existing_regions", False))),
        clear_all_regions=bool(patch_dict.get("clear_all_regions", False)),
        clear_existing_cutouts=bool(patch_dict.get("clear_cutouts", patch_dict.get("clear_existing_cutouts", False))),
        clear_existing_pours=bool(patch_dict.get("clear_pours", patch_dict.get("clear_existing_pours", False))),
        clear_cleanup_regions=bool(patch_dict.get("clear_cleanup_regions", True)),
        remove_track_ids=list(patch_dict.get("remove_track_ids") or ()),
        remove_via_ids=list(patch_dict.get("remove_via_ids") or ()),
        remove_region_ids=list(patch_dict.get("remove_region_ids") or ()),
        remove_pour_ids=list(patch_dict.get("remove_pour_ids") or ()),
        tracks=tracks,
        vias=vias,
        regions=regions,
        cutouts=cutouts,
        pours=pours,
        board_size_mil=b_size,
        board_corner_radius_mil=cr_mil,
        board_outline_polygon=outline_poly,
        board_outline_vertices=outline_verts,
        fab_rules=patch_dict.get("fab_rules"),
        net_attributes=dict(patch_dict.get("net_attributes") or {}),
        preserve_manual_net_attrs=bool(patch_dict.get("preserve_manual_net_attrs", True)),
    )
    written = write_pcb_patch(project_path, patch, out_path=out_path, target_pcb_uuid=target_pcb_uuid or pcb.uuid)
    return {
        "ok": True,
        "written_path": str(written),
        "applied": {
            "placements": len(placements),
            "added_tracks": len(tracks),
            "added_vias": len(vias),
            "added_regions": len(regions),
            "added_cutouts": len(cutouts),
            "added_pours": len(pours),
            "removed_tracks": len(patch.remove_track_ids),
            "removed_vias": len(patch.remove_via_ids),
            "removed_regions": len(patch.remove_region_ids),
            "removed_pours": len(patch.remove_pour_ids),
            "net_attributes": len(patch.net_attributes),
        },
    }


def read_native_net_attributes(
    project_or_docs: Path | str | Sequence[Any],
    *,
    target_pcb_uuid: str | None = None,
    include_empty: bool = False,
) -> dict[str, dict[str, Any]]:
    """Read back every active native `NET` record (`specialColor`, `netType`, `differentialName`,
    `isPositiveNet`, `equalLengthGroupName`, `retLine`) from an `.eprj3`/`.epcb2`/`.epro2` project or `RawDoc` list.
    """
    from .eprj3_parser import RawDoc, load_project_docs, parse_container_text

    docs: list[RawDoc]
    if isinstance(project_or_docs, (Path, str)):
        p_str = str(project_or_docs)
        if "||" in p_str and '"DOCHEAD"' in p_str:
            docs_map: dict[tuple[str, str], RawDoc] = {}
            parse_container_text(p_str, docs_map)
            docs = [d for d in docs_map.values() if not d.deleted]
        else:
            docs = load_project_docs(Path(project_or_docs))
    else:
        docs = [d for d in project_or_docs if not getattr(d, "deleted", False)]

    pcb_docs = [d for d in docs if getattr(d, "doc_type", "") == "PCB"]
    if not pcb_docs:
        raise ValueError("No PCB document found while reading native NET attributes")

    chosen = None
    if target_pcb_uuid:
        chosen = next((d for d in pcb_docs if d.uuid == target_pcb_uuid), None)
    if chosen is None:
        chosen = max(pcb_docs, key=lambda d: len(d.records))

    out: dict[str, dict[str, Any]] = {}
    for rec_id, (_ticket, rtype, body) in chosen.records.items():
        if rtype != "NET":
            continue
        net_name = ""
        try:
            arr = json.loads(rec_id)
            if isinstance(arr, list) and len(arr) >= 2:
                net_name = str(arr[1])
        except (TypeError, json.JSONDecodeError):
            continue
        if not net_name and not include_empty:
            continue
        b = body if isinstance(body, Mapping) else {}
        out[net_name] = {
            "netType": b.get("netType"),
            "specialColor": b.get("specialColor"),
            "retLine": bool(b.get("retLine", True)),
            "differentialName": b.get("differentialName"),
            "isPositiveNet": bool(b.get("isPositiveNet", False)),
            "equalLengthGroupName": b.get("equalLengthGroupName"),
        }
    return out


def _hash_non_net_pcb_records(docs: Sequence[Any], target_pcb_uuid: str | None = None) -> tuple[str, dict[str, int]]:
    """Compute a deterministic SHA-256 over all non-`NET` records in the target PCB document."""
    pcb_docs = [d for d in docs if getattr(d, "doc_type", "") == "PCB" and not getattr(d, "deleted", False)]
    if not pcb_docs:
        raise ValueError("No PCB document found")
    chosen = next((d for d in pcb_docs if target_pcb_uuid and d.uuid == target_pcb_uuid), None)
    if chosen is None:
        chosen = max(pcb_docs, key=lambda d: len(d.records))

    counts: dict[str, int] = {}
    items: list[tuple[str, str, Any]] = []
    for rec_id, (_t, rtype, body) in sorted(chosen.records.items(), key=lambda kv: kv[0]):
        if rtype == "NET":
            continue
        counts[rtype] = counts.get(rtype, 0) + 1
        items.append((rec_id, rtype, body))
    payload = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest(), counts


def apply_net_attributes_only(
    project_path: Path,
    net_attrs: Mapping[str, Mapping[str, Any]],
    *,
    out_path: Path | None = None,
    preserve_manual: bool = True,
    target_pcb_uuid: str | None = None,
    verify_zero_geometry_change: bool = True,
) -> dict[str, Any]:
    """Pure non-destructive `NET` color/class/diff/equal-length writer with strict zero-copper-mutation proof.

    Re-parses the written project from disk and verifies:
      1. `describe_pcb_geometry(before_pcb)["sha256"] == describe_pcb_geometry(after_pcb)["sha256"]`
         and identical canonical geometry payloads;
      2. 100% identical non-`NET` V4 PCB record hash (tracks, vias, pads, pours, components, regions,
         cutouts, rules, silkscreen untouched byte-for-object);
      3. 100% identical electrical pad-to-net assignment set;
      4. Per-net readback match for every requested attribute (respecting `preserve_manual`).
    """
    from .eprj3_parser import load_project_docs, parse_pcb_from_docs
    from .pcb_metrics import describe_pcb_geometry

    src = Path(project_path).resolve()
    before_docs = load_project_docs(src)
    before_pcb = parse_pcb_from_docs(before_docs)
    eff_uuid = target_pcb_uuid or before_pcb.uuid
    before_geom = describe_pcb_geometry(before_pcb)
    before_non_net_hash, before_rec_counts = _hash_non_net_pcb_records(before_docs, eff_uuid)
    before_pad_nets = sorted(
        (ref, str(p.num), (p.net or "").strip())
        for ref, comp in before_pcb.components.items()
        for p in comp.pads
    )
    before_attrs = read_native_net_attributes(before_docs, target_pcb_uuid=eff_uuid)
    before_attrs_upper = {k.upper(): (k, v) for k, v in before_attrs.items()}

    # Compute expected post-write attributes per requested net
    expected_by_net: dict[str, dict[str, Any]] = {}
    preserved_manual_nets: list[str] = []
    for raw_net, req in net_attrs.items():
        ns = str(raw_net or "").strip()
        if not ns or not isinstance(req, Mapping):
            continue
        prev_entry = before_attrs_upper.get(ns.upper())
        canon_name = prev_entry[0] if prev_entry else ns
        prev_body = prev_entry[1] if prev_entry else None
        exp_body = _merge_net_attr_body(prev_body, req, preserve_manual=preserve_manual)
        expected_by_net[canon_name] = exp_body
        if preserve_manual and prev_body:
            norm_req = _normalize_native_net_attr_dict(req)
            if any(
                prev_body.get(f) not in (None, "")
                and f in norm_req
                and norm_req[f] not in (None, "", prev_body.get(f))
                for f in ("specialColor", "netType", "differentialName", "equalLengthGroupName")
            ):
                preserved_manual_nets.append(canon_name)

    patch = PcbPatch(
        net_attributes={str(k): dict(v) for k, v in net_attrs.items() if isinstance(v, Mapping)},
        preserve_manual_net_attrs=bool(preserve_manual),
    )
    written = write_pcb_patch(src, patch, out_path=out_path, target_pcb_uuid=eff_uuid)

    # Re-open project from disk to verify persisted state
    if out_path is not None and Path(out_path).resolve().is_dir():
        reload_target = Path(out_path).resolve()
    elif out_path is None and src.is_dir():
        reload_target = src
    else:
        reload_target = written

    after_docs = load_project_docs(reload_target)
    after_pcb = parse_pcb_from_docs(after_docs)
    after_geom = describe_pcb_geometry(after_pcb)
    after_non_net_hash, after_rec_counts = _hash_non_net_pcb_records(after_docs, eff_uuid)
    after_pad_nets = sorted(
        (ref, str(p.num), (p.net or "").strip())
        for ref, comp in after_pcb.components.items()
        for p in comp.pads
    )
    after_attrs = read_native_net_attributes(after_docs, target_pcb_uuid=eff_uuid)
    after_attrs_upper = {k.upper(): (k, v) for k, v in after_attrs.items()}

    geom_unchanged = (
        before_geom["sha256"] == after_geom["sha256"]
        and before_geom["payload"] == after_geom["payload"]
    )
    non_net_unchanged = before_non_net_hash == after_non_net_hash
    pad_nets_unchanged = before_pad_nets == after_pad_nets

    if verify_zero_geometry_change and not (geom_unchanged and non_net_unchanged and pad_nets_unchanged):
        raise RuntimeError(
            "apply_net_attributes_only detected unintended geometry or electrical mutation: "
            f"geom_unchanged={geom_unchanged}, non_net_unchanged={non_net_unchanged}, "
            f"pad_nets_unchanged={pad_nets_unchanged}"
        )

    mismatches: list[dict[str, Any]] = []
    per_net_verification: dict[str, dict[str, Any]] = {}
    updated_count = 0
    for canon_name, exp_body in expected_by_net.items():
        got_pair = after_attrs_upper.get(canon_name.upper())
        got_body = got_pair[1] if got_pair else None
        prev_pair = before_attrs_upper.get(canon_name.upper())
        prev_body = prev_pair[1] if prev_pair else None
        if prev_body != got_body:
            updated_count += 1
        ok_net = got_body is not None and all(got_body.get(f) == exp_body.get(f) for f in NATIVE_NET_ATTR_FIELDS)
        per_net_verification[canon_name] = {
            "ok": ok_net,
            "expected": {f: exp_body.get(f) for f in NATIVE_NET_ATTR_FIELDS},
            "actual": {f: got_body.get(f) for f in NATIVE_NET_ATTR_FIELDS} if got_body else None,
        }
        if not ok_net:
            mismatches.append({"net": canon_name, "expected": exp_body, "actual": got_body})

    counts_before = {
        "tracks": len(before_pcb.tracks),
        "vias": len(before_pcb.vias),
        "pours": len(before_pcb.pours),
        "components": len(before_pcb.components),
        "pads": len(before_pad_nets),
        "regions": len(before_pcb.regions),
        "non_net_records": sum(before_rec_counts.values()),
    }
    counts_after = {
        "tracks": len(after_pcb.tracks),
        "vias": len(after_pcb.vias),
        "pours": len(after_pcb.pours),
        "components": len(after_pcb.components),
        "pads": len(after_pad_nets),
        "regions": len(after_pcb.regions),
        "non_net_records": sum(after_rec_counts.values()),
    }

    return {
        "ok": geom_unchanged and non_net_unchanged and pad_nets_unchanged and not mismatches,
        "written_path": str(written),
        "reload_target": str(reload_target),
        "geometry_fingerprint_before": before_geom["sha256"],
        "geometry_fingerprint_after": after_geom["sha256"],
        "geometry_unchanged": geom_unchanged,
        "non_net_record_hash_before": before_non_net_hash,
        "non_net_record_hash_after": after_non_net_hash,
        "non_net_records_unchanged": non_net_unchanged,
        "electrical_pad_nets_unchanged": pad_nets_unchanged,
        "counts_before": counts_before,
        "counts_after": counts_after,
        "nets_requested": len(expected_by_net),
        "nets_updated": updated_count,
        "nets_preserved_manual": sorted(set(preserved_manual_nets)),
        "per_net_verification": per_net_verification,
        "mismatches": mismatches,
    }


_GUARDED_INHERIT_NAME_RE = re.compile(
    r"(?:ANT|RF|WIFI|BLE|RJ45|MAG|ETH_SEC|ISO|HV|KEEP|NOPOUR|SLOT)",
    re.IGNORECASE,
)
_GUARDED_NON_HS_DIFF_RE = re.compile(
    r"(?:^|_)(?:XTAL|OSC|XIN|XOUT|CLK32K|MIC\d*|SPK\d*|LOUT|ROUT|AOUT)(?:$|_|[PN\d])",
    re.IGNORECASE,
)


def _octagonal_capsule(
    x1: float, y1: float, x2: float, y2: float, radius: float
) -> list[tuple[float, float]]:
    """Pure-Python 8-vertex capsule polygon around segment `(x1,y1)-(x2,y2)` expanded by `radius`."""
    r = max(1.0, float(radius))
    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-4:
        pts: list[tuple[float, float]] = []
        for k in range(8):
            ang = math.radians(k * 45.0 + 22.5)
            pts.append((round(x1 + r * math.cos(ang), 3), round(y1 + r * math.sin(ang), 3)))
        return pts
    ux, uy = dx / seg_len, dy / seg_len
    nx, ny = -uy, ux
    d = r * 0.41421356237  # tan(22.5 deg) for clean octagonal endcaps
    return [
        (round(x1 - ux * r + nx * d, 3), round(y1 - uy * r + ny * d, 3)),
        (round(x1 - ux * d + nx * r, 3), round(y1 - uy * d + ny * r, 3)),
        (round(x2 + ux * d + nx * r, 3), round(y2 + uy * d + ny * r, 3)),
        (round(x2 + ux * r + nx * d, 3), round(y2 + uy * r + ny * d, 3)),
        (round(x2 + ux * r - nx * d, 3), round(y2 + uy * r - ny * d, 3)),
        (round(x2 + ux * d - nx * r, 3), round(y2 + uy * d - ny * r, 3)),
        (round(x1 - ux * d - nx * r, 3), round(y1 - uy * d - ny * r, 3)),
        (round(x1 - ux * r - nx * d, 3), round(y1 - uy * r - ny * d, 3)),
    ]


def _expand_rect_poly(
    x1: float, y1: float, x2: float, y2: float, margin: float
) -> list[tuple[float, float]]:
    m = max(0.0, float(margin))
    return [
        (round(x1 - m, 3), round(y1 - m, 3)),
        (round(x2 + m, 3), round(y1 - m, 3)),
        (round(x2 + m, 3), round(y2 + m, 3)),
        (round(x1 - m, 3), round(y2 + m, 3)),
    ]


def _inset_board_pour_polygon(
    outline_poly: Sequence[tuple[float, float]] | None,
    board_bbox: tuple[float, float, float, float],
    edge_inset_mil: float,
) -> list[tuple[float, float]]:
    """Inset board outline cleanly by `edge_inset_mil` (Shapely exact miter/round inset, pure-Python fallback)."""
    inset = max(4.0, float(edge_inset_mil))
    if outline_poly and len(outline_poly) >= 3:
        try:
            from shapely.geometry import Polygon

            poly_s = Polygon([(float(p[0]), float(p[1])) for p in outline_poly])
            if not poly_s.is_valid:
                poly_s = poly_s.buffer(0)
            shrunk = poly_s.buffer(-inset, join_style=2, quad_segs=4)
            if shrunk.geom_type == "MultiPolygon":
                shrunk = max(shrunk.geoms, key=lambda g: g.area)
            if shrunk.geom_type == "Polygon" and not shrunk.is_empty and shrunk.area > 100.0:
                simp = shrunk.simplify(0.25, preserve_topology=True)
                coords = list(simp.exterior.coords)[:-1]
                if len(coords) >= 3:
                    return [(round(float(x), 3), round(float(y), 3)) for x, y in coords]
        except Exception:
            pass
    bx1, by1, bx2, by2 = board_bbox
    if (bx2 - bx1) <= 2.0 * inset + 10.0 or (by2 - by1) <= 2.0 * inset + 10.0:
        inset = min(inset, 0.2 * min(bx2 - bx1, by2 - by1))
    return [
        (round(bx1 + inset, 3), round(by1 + inset, 3)),
        (round(bx2 - inset, 3), round(by1 + inset, 3)),
        (round(bx2 - inset, 3), round(by2 - inset, 3)),
        (round(bx1 + inset, 3), round(by2 - inset, 3)),
    ]


def _merge_guard_polygons(
    polys: Sequence[Sequence[tuple[float, float]]],
    *,
    simplify_tol: float = 0.5,
) -> list[list[tuple[float, float]]]:
    """Merge overlapping guard polygons into clean disjoint `PROHIBIT POUR` outlines (Shapely union or passthrough)."""
    if not polys:
        return []
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        valid_geoms = []
        for pts in polys:
            if len(pts) < 3:
                continue
            pg = Polygon([(float(x), float(y)) for x, y in pts])
            if not pg.is_valid:
                pg = pg.buffer(0)
            if not pg.is_empty and pg.area > 1.0:
                valid_geoms.append(pg)
        if not valid_geoms:
            return []
        merged = unary_union(valid_geoms)
        geoms = list(merged.geoms) if merged.geom_type == "MultiPolygon" else ([merged] if merged.geom_type == "Polygon" else [])
        out: list[list[tuple[float, float]]] = []
        for g in geoms:
            if g.is_empty or g.area < 1.0:
                continue
            simp = g.simplify(simplify_tol, preserve_topology=True)
            coords = list(simp.exterior.coords)[:-1]
            if len(coords) >= 3:
                out.append([(round(float(x), 3), round(float(y), 3)) for x, y in coords])
        if out:
            return out
    except Exception:
        pass
    return [[(round(float(x), 3), round(float(y), 3)) for x, y in pts] for pts in polys if len(pts) >= 3]


def synthesize_guarded_outer_gnd_pour(
    pcb: Any,
    cfg: Mapping[str, Any] | str,
    *,
    extra_tracks: Sequence[TrackSpec] = (),
    remove_track_ids: Sequence[str] = (),
    extra_regions: Sequence[RegionSpec] = (),
    extra_cutouts: Sequence[CutoutSlotSpec] = (),
    outline_override: Sequence[tuple[float, float]] | None = None,
    board_bbox_override: tuple[float, float, float, float] | None = None,
    extra_net_attrs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Synthesize big-factory guarded outer-layer (`L1`/`L2`) GND pours + `PROHIBIT POUR` guard channels.

    100% deterministic (ZERO black-box routing/placement):
      - Emits outer-layer GND `POUR` polygons inset cleanly from the (rounded) board outline with
        `keep_island=False` (dead-copper pruning enabled natively in EasyEDA Pro);
      - Emits `PROHIBIT ["POUR"]` channels (`hs_clearance_mil`, default `18.0 mil`) around every
        outer-layer high-speed differential pair trace so 90Ω/100Ω microstrip impedance is preserved
        without triggering EasyEDA Pro `Region` DRC errors;
      - Emits `PROHIBIT ["POUR"]` keepouts (`crystal_clearance_mil`, default `20.0 mil`) around
        passive crystals & oscillation traces on the poured outer layer;
      - Automatically inherits RF/antenna/RJ45/isolation keepouts and board cutout/slot pullback
        (`slot_pullback_mil`, default `16.0 mil >= 11.8 mil`).
    """
    from .pcb_metrics import discover_crystal_clusters

    if isinstance(cfg, str):
        mode = cfg.strip().lower()
        opt: dict[str, Any] = {"mode": mode}
    elif isinstance(cfg, Mapping):
        opt = dict(cfg)
        mode = str(opt.get("mode", "guarded") or "guarded").strip().lower()
    else:
        raise ValueError("outer_layer_gnd_pour must be 'guarded', 'none', or a config object")

    if mode == "none":
        return {"mode": "none", "pours": [], "regions": [], "summary": {"mode": "none", "layers": []}}
    if mode != "guarded":
        raise ValueError(f"Unsupported outer_layer_gnd_pour mode {mode!r}; expected 'guarded' or 'none'")

    net = str(opt.get("net") or "GND").strip()
    if not net:
        raise ValueError("outer_layer_gnd_pour.net must be a non-empty net name")

    raw_layers = opt.get("layers", [1, 2])
    if not isinstance(raw_layers, (list, tuple)) or not raw_layers:
        raise ValueError("outer_layer_gnd_pour.layers must be a non-empty subset of [1, 2]")
    target_layers: list[int] = []
    for lid_raw in raw_layers:
        if type(lid_raw) is not int or lid_raw not in (1, 2):
            raise ValueError(f"outer_layer_gnd_pour.layers only supports outer layers 1 and 2, got {lid_raw!r}")
        if lid_raw not in target_layers:
            target_layers.append(lid_raw)

    edge_inset = float(opt.get("edge_inset_mil", 16.0))
    if edge_inset < 8.0:
        raise ValueError(f"outer_layer_gnd_pour.edge_inset_mil ({edge_inset}) must be >= 8.0 mil")
    hs_clr = float(opt.get("hs_clearance_mil", 18.0))
    if not (10.0 <= hs_clr <= 60.0):
        raise ValueError(f"outer_layer_gnd_pour.hs_clearance_mil ({hs_clr}) must be in [10.0, 60.0] mil")
    xtal_clr = float(opt.get("crystal_clearance_mil", 20.0))
    if not (10.0 <= xtal_clr <= 60.0):
        raise ValueError(f"outer_layer_gnd_pour.crystal_clearance_mil ({xtal_clr}) must be in [10.0, 60.0] mil")
    slot_pullback = float(opt.get("slot_pullback_mil", 16.0))
    if slot_pullback < 11.8:
        raise ValueError(f"outer_layer_gnd_pour.slot_pullback_mil ({slot_pullback}) must be >= 11.8 mil")

    if "keep_island" in opt:
        keep_island = bool(opt["keep_island"])
    elif "remove_dead_copper" in opt:
        keep_island = not bool(opt["remove_dead_copper"])
    else:
        keep_island = False

    inherit_keepouts = bool(opt.get("inherit_keepouts", True))
    order = int(opt.get("order", 10))
    fineness = max(1, int(opt.get("fineness", 3)))

    # 1. Identify HS differential pair nets (explicit + native NET.differentialName + naming suffix)
    diff_nets: set[str] = {str(n).strip() for n in (opt.get("diff_nets") or ()) if str(n).strip()}
    for src_attrs in (getattr(pcb, "net_attrs", None) or {}, extra_net_attrs or {}):
        for n_k, a_v in src_attrs.items():
            if isinstance(a_v, Mapping) and str(a_v.get("differentialName") or "").strip():
                diff_nets.add(str(n_k))
    rm_tids = set(remove_track_ids)
    all_outer_tracks: list[tuple[str, int, float, float, float, float, float]] = [
        (t.net, int(t.layer_id), float(t.x1), float(t.y1), float(t.x2), float(t.y2), float(t.width))
        for t in getattr(pcb, "tracks", ())
        if t.track_id not in rm_tids and int(t.layer_id) in target_layers and t.net
    ]
    for et in extra_tracks:
        if int(et.layer_id) in target_layers and et.net:
            all_outer_tracks.append(
                (et.net, int(et.layer_id), float(et.x1), float(et.y1), float(et.x2), float(et.y2), float(et.width))
            )
    all_net_names = {p.net for c in pcb.components.values() for p in c.pads if p.net} | {
        t[0] for t in all_outer_tracks
    }
    by_upper = {n.upper(): n for n in all_net_names}
    for n in all_net_names:
        if _GUARDED_NON_HS_DIFF_RE.search(n):
            continue
        nu = n.upper()
        for sp, sn in (("_P", "_N"), ("_DP", "_DN"), ("_DP", "_DM"), ("P", "N"), ("+", "-")):
            if nu.endswith(sp) and len(n) > len(sp):
                mate = by_upper.get(nu[: len(nu) - len(sp)] + sn)
                if mate and mate != n and not _GUARDED_NON_HS_DIFF_RE.search(mate):
                    diff_nets.add(n)
                    diff_nets.add(mate)
    diff_nets_u = {n.upper() for n in diff_nets}

    # 2. Identify passive crystals & oscillation nets
    xtal_refs: set[str] = {str(r).strip() for r in (opt.get("crystal_refs") or ()) if str(r).strip()}
    xtal_nets: set[str] = {str(n).strip() for n in (opt.get("crystal_nets") or ()) if str(n).strip()}
    for cl in discover_crystal_clusters(pcb):
        xr = str(cl.get("xtal") or "").strip()
        if xr:
            xtal_refs.add(xr)
        for nk in ("net_a", "net_b", "ic_net_a", "ic_net_b"):
            nv = str(cl.get(nk) or "").strip()
            if nv:
                xtal_nets.add(nv)
    xtal_nets_u = {n.upper() for n in xtal_nets}

    # 3. Synthesize inset board pour polygon
    outline_poly = (
        outline_override
        if outline_override is not None
        else (getattr(pcb, "board_outline", None) or getattr(pcb, "board_outline_polygon", None))
    )
    board_bbox = board_bbox_override if board_bbox_override is not None else tuple(pcb.board_bbox)
    pour_poly = _inset_board_pour_polygon(outline_poly, board_bbox, edge_inset)

    pours_out: list[PourSpec] = []
    regions_out: list[RegionSpec] = []
    hs_guard_count = 0
    xtal_guard_count = 0
    inherited_count = 0
    slot_guard_count = 0

    # Collect existing + incoming copper/pour keepout regions per layer for deduplication & inheritance
    all_existing_regions: list[tuple[int, str, tuple[float, float, float, float], list[tuple[float, float]], set[str]]] = []
    for r in getattr(pcb, "regions", ()):
        pts_r = [(float(p[0]), float(p[1])) for p in getattr(r, "polygon", ()) or ()]
        if len(pts_r) < 3:
            rx1, ry1, rx2, ry2 = r.bbox
            pts_r = [(rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)]
        all_existing_regions.append(
            (int(r.layer_id), str(r.name or r.region_id or ""), tuple(r.bbox), pts_r, {pt.upper() for pt in r.prohibit_types})
        )
    for er in extra_regions:
        xs = [p[0] for p in er.polygon]
        ys = [p[1] for p in er.polygon]
        all_existing_regions.append(
            (
                int(er.layer_id),
                str(er.name or ""),
                (min(xs), min(ys), max(xs), max(ys)),
                list(er.polygon),
                {pt.upper() for pt in er.prohibit_types},
            )
        )

    def _already_covered(lid: int, bb: tuple[float, float, float, float]) -> bool:
        for r_lid, _rn, r_bb, _rpts, r_pt in all_existing_regions:
            if r_lid == lid and (r_pt & {"POUR", "COPPER", "ALL"}):
                if (
                    r_bb[0] <= bb[0] + 2.0
                    and r_bb[1] <= bb[1] + 2.0
                    and r_bb[2] >= bb[2] - 2.0
                    and r_bb[3] >= bb[3] - 2.0
                ):
                    return True
        return False

    for lid in target_layers:
        pours_out.append(
            PourSpec(
                net=net,
                layer_id=lid,
                polygon=pour_poly,
                name=f"POUR_L{lid}_{net}_GUARDED",
                order=order,
                fineness=fineness,
                keep_island=keep_island,
                force_rect=False,
            )
        )

        # 3a. HS differential pair guard channels (`PROHIBIT ["COPPER", "POUR"]`, `hs_clr` pullback)
        # EasyEDA Pro V4.1.128 requires "COPPER" (not "POUR" alone) to carve outer-layer pours
        # while allowing tracks/vias inside the guard corridor (no "TRACK"/"VIA" prohibition).
        diff_polys_raw: list[list[tuple[float, float]]] = []
        for tnet, tlid, x1, y1, x2, y2, tw in all_outer_tracks:
            if tlid == lid and tnet.upper() in diff_nets_u:
                diff_polys_raw.append(_octagonal_capsule(x1, y1, x2, y2, 0.5 * tw + hs_clr))
        for idx_g, gpoly in enumerate(_merge_guard_polygons(diff_polys_raw), start=1):
            regions_out.append(
                RegionSpec(
                    layer_id=lid,
                    polygon=gpoly,
                    prohibit_types=["COPPER", "POUR"],
                    name=f"GUARD_HS_DIFF_L{lid}_{idx_g}",
                    locked=True,
                )
            )
            hs_guard_count += 1

        # 3b. Crystal body & oscillation trace guard keepouts (`PROHIBIT ["COPPER", "POUR"]`, `xtal_clr` pullback)
        xtal_polys_raw: list[list[tuple[float, float]]] = []
        for xr in sorted(xtal_refs):
            comp_x = pcb.components.get(xr)
            if comp_x is None or int(comp_x.layer_id) != lid:
                continue
            if comp_x.pads:
                px1 = min(p.x - 0.5 * p.width for p in comp_x.pads)
                py1 = min(p.y - 0.5 * p.height for p in comp_x.pads)
                px2 = max(p.x + 0.5 * p.width for p in comp_x.pads)
                py2 = max(p.y + 0.5 * p.height for p in comp_x.pads)
            else:
                px1, py1, px2, py2 = comp_x.bbox
            xtal_polys_raw.append(_expand_rect_poly(px1, py1, px2, py2, xtal_clr))
        for tnet, tlid, x1, y1, x2, y2, tw in all_outer_tracks:
            if tlid == lid and tnet.upper() in xtal_nets_u:
                xtal_polys_raw.append(_octagonal_capsule(x1, y1, x2, y2, 0.5 * tw + xtal_clr))
        for idx_x, xpoly in enumerate(_merge_guard_polygons(xtal_polys_raw), start=1):
            regions_out.append(
                RegionSpec(
                    layer_id=lid,
                    polygon=xpoly,
                    prohibit_types=["COPPER", "POUR"],
                    name=f"GUARD_XTAL_L{lid}_{idx_x}",
                    locked=True,
                )
            )
            xtal_guard_count += 1

        # 3c. Inherit RF/ANT/RJ45/isolation keepouts + board cutouts/slots (`slot_pullback`)
        if inherit_keepouts:
            seen_inh_bb: set[tuple[int, int, int, int]] = set()
            for r_lid, r_name, r_bb, r_pts, r_pt in all_existing_regions:
                if r_lid == lid:
                    continue
                if not (r_pt & {"POUR", "COPPER", "PLANE", "ALL"}):
                    continue
                is_global_or_named = (r_lid == 12) or bool(_GUARDED_INHERIT_NAME_RE.search(r_name))
                if not is_global_or_named:
                    continue
                if _already_covered(lid, r_bb):
                    continue
                bb_k = tuple(int(round(v)) for v in r_bb)
                if bb_k in seen_inh_bb:
                    continue
                seen_inh_bb.add(bb_k)
                tag = re.sub(r"[^A-Za-z0-9_]+", "_", r_name or "KEEP").strip("_")[:24] or "KEEP"
                regions_out.append(
                    RegionSpec(
                        layer_id=lid,
                        polygon=r_pts,
                        prohibit_types=["COPPER", "POUR"],
                        name=f"GUARD_INH_{tag}_L{lid}",
                        locked=True,
                    )
                )
                inherited_count += 1

            cutout_polys_raw: list[list[tuple[float, float]]] = []
            for cp in getattr(pcb, "cutout_polygons", ()) or ():
                if len(cp) >= 3:
                    xs_c = [float(p[0]) for p in cp]
                    ys_c = [float(p[1]) for p in cp]
                    cutout_polys_raw.append(_expand_rect_poly(min(xs_c), min(ys_c), max(xs_c), max(ys_c), slot_pullback))
            for ec in extra_cutouts:
                if len(ec.polygon) >= 3:
                    xs_c = [float(p[0]) for p in ec.polygon]
                    ys_c = [float(p[1]) for p in ec.polygon]
                    cutout_polys_raw.append(_expand_rect_poly(min(xs_c), min(ys_c), max(xs_c), max(ys_c), slot_pullback))
            for idx_s, spoly in enumerate(_merge_guard_polygons(cutout_polys_raw), start=1):
                regions_out.append(
                    RegionSpec(
                        layer_id=lid,
                        polygon=spoly,
                        prohibit_types=["COPPER", "POUR"],
                        name=f"GUARD_SLOT_L{lid}_{idx_s}",
                        locked=True,
                    )
                )
                slot_guard_count += 1

        # 3d. Optional caller-supplied extra keepout polygons
        for idx_ek, ek_poly in enumerate(opt.get("extra_keepout_polygons") or (), start=1):
            if isinstance(ek_poly, (list, tuple)) and len(ek_poly) >= 3:
                pts_ek = [(round(float(p[0]), 3), round(float(p[1]), 3)) for p in ek_poly]
                regions_out.append(
                    RegionSpec(
                        layer_id=lid,
                        polygon=pts_ek,
                        prohibit_types=["COPPER", "POUR"],
                        name=f"GUARD_EXTRA_L{lid}_{idx_ek}",
                        locked=True,
                    )
                )

    return {
        "mode": "guarded",
        "pours": pours_out,
        "regions": regions_out,
        "summary": {
            "mode": "guarded",
            "net": net,
            "layers": target_layers,
            "edge_inset_mil": round(edge_inset, 2),
            "hs_clearance_mil": round(hs_clr, 2),
            "crystal_clearance_mil": round(xtal_clr, 2),
            "slot_pullback_mil": round(slot_pullback, 2),
            "keep_island": keep_island,
            "remove_dead_copper": not keep_island,
            "inherit_keepouts": inherit_keepouts,
            "pours_added": len(pours_out),
            "hs_diff_guards_added": hs_guard_count,
            "crystal_guards_added": xtal_guard_count,
            "inherited_keepouts_added": inherited_count,
            "slot_guards_added": slot_guard_count,
            "total_guard_regions_added": len(regions_out),
        },
    }
