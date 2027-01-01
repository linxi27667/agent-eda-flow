"""JLCPCB Free-Prototyping Redline & SMT Cost-Optimization Audit Engine (`Wave 7.9`).

Zero-dependency, deterministic pre-order cost & manufacturability auditor for EasyEDA Pro
projects (`.eprj3`, `.epro2`, `.epcb2`) and manufacturing bundles (`Gerber.zip`, `BOM.csv`,
`CPL.csv`).

Capabilities:
  1. JLCPCB Free-Prototyping Redline Verification (2/4/6-layer coupon eligibility):
     - Board outline `<= 100 x 100 mm` check;
     - Layer-count process matrix (FR-4, 1.6 mm, green/matte-black solder mask, copper weight,
       surface finish, zero blind/buried vias, 6L free VIPPO vs 2L/4L paid VIPPO);
     - Min trace width & spacing (`>= 3.5/3.5 mil` 4L/6L, `>= 4.0/4.0 mil` conservative,
       `>= 5.0/5.0 mil` 2L standard free) and min drill (`>= 0.20 mm` 6L, `>= 0.30 mm` 2L/4L);
     - Specialty surcharge triggers (plated/micro slots, castellated half-holes, gold fingers).
  2. SMT Extended Library & BOM Defragmentation Audit:
     - Classifies Basic (`¥0`) vs Extended (`¥15/SKU` default) vs Hand-Solder/THT vs Special SMT;
     - Recommends deterministic 1:1 Basic Library drop-in candidates (passives + common actives);
     - Detects same-value multi-package and duplicate-SKU fragmentation for BOM consolidation.
  3. Single-Sided vs Double-Sided SMT Assembly Cost Analysis:
     - Detects dual-side assembly forcing Standard SMT (`+¥100~¥200`) and lists minority-side refs.
  4. Actionable Ranked Cost-Reduction Checklist + RMB Estimate Range + Zero-CDN Swiss HTML Report.
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
import math
import re
import zipfile
from pathlib import Path
from typing import Any

from . import __version__ as PKG_VERSION
from .bom_optimizer import load_basic_db
from .eprj3_parser import (
    ParsedPcb,
    PcbTrack,
    active_copper_layers,
    extract_enet_from_project,
    load_project_docs,
    parse_pcb_from_docs,
)
from .gerber_ir import parse_rs274x_gerber
from .parts_catalog import load_standard_parts
from .physics_solver import parse_eng_value
from .tapeout_signoff import (
    FabPackage,
    _decode_text_bytes,
    load_fab_package,
    parse_cpl_text,
)

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM

DEFAULT_EXTENDED_FEE_CNY = 15.0
FREE_BOARD_LIMIT_MM = 100.0
SIX_LAYER_GLOBAL_PROMO_LIMIT_MM = 50.0
FREE_BOARD_MIN_DIM_MM = 10.0

_IGNORED_MECH_RE = re.compile(
    r"^(?:(?:TP|TESTPOINT|MARK|FIDUCIAL|FID|MH|MTH|HOLE|LOGO|NT|NETTIE|FRAME)(?:$|[\d_-].*)|H\d+)$",
    re.IGNORECASE,
)
_NON_BOM_MECH_FP_RE = re.compile(
    r"(?:^|[\s_\-])(?:MARK[-_]?POINT|FIDUCIAL|MOUNTING[-_]?HOLE|NPTH[-_]?HOLE|"
    r"TEST[-_]?POINT|NET[-_]?TIE|LOGO[-_]?SILK|BOARD[-_]?FRAME)(?:$|[\s_\-\d])",
    re.IGNORECASE,
)
_DNP_TEXT_RE = re.compile(
    r"(?:^|[\s_\-/(\[])(?:DNP|DO[\s_-]?NOT[\s_-]?POPULATE|DNI|NO[\s_-]?FIT)(?:$|[\s_\-/)\]])|不贴|空贴",
    re.IGNORECASE,
)
_EXPLICIT_SMD_RE = re.compile(
    r"(?:SMD|SMT|卧贴|立贴|贴片|TYPE-?C|USB-?C|FPC|FFC|"
    r"SOIC|SOP|SSOP|TSSOP|QFN|DFN|LQFP|QFP|BGA|LGA|SOT-?\d+|SOD-?\d+|MSOP|QSOP|TSOP|"
    r"01005|0201|0402|0603|0805|1206)",
    re.IGNORECASE,
)
_GENERIC_PCB_TITLES = frozenset({"pcb", "pcb1", "board", "board1", "sheet1", "untitled"})
_VERIFIED_EXTRA_BASIC_PARTS: dict[str, dict[str, Any]] = {
    "C25756": {"kind": "R", "pkg": "0402", "val": 15000.0, "label": "15kΩ ±1% 0402 (UNI-ROYAL 0402WGF1502TCE)"},
    "C13167": {"kind": "R", "pkg": "0603", "val": 2700.0, "label": "2.7kΩ ±1% 0603 (UNI-ROYAL 0603WAF2701T5E)"},
    "C1548": {"kind": "C", "pkg": "0402", "val": 1.5e-11, "label": "15pF 50V C0G 0402 (Fenghua Basic)"},
    "C1603": {"kind": "C", "pkg": "0603", "val": 2.2e-10, "label": "220pF 50V X7R 0603 (Samsung Basic)"},
    "C78284": {"kind": "Q", "pkg": "SOT-23", "val": 0.0, "label": "BSS138 50V/220mA SOT-23 N-MOS (CJ Basic)"},
}
_PKG_RE = re.compile(
    r"(?<![A-Z0-9])(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512|"
    r"SOT-?23(?:-\d+)?|SOT-?223|SOT-?89|SOIC-?\d+|SOP-?\d+|SSOP-?\d+|TSSOP-?\d+|"
    r"SOD-?(?:123F?|323|523)|SMA|SMB|SMC|CASE-[ABCD]|LQFP-?\d+|QFN-?\d+|DFN-?\d+|BGA-?\d+)(?![A-Z0-9])",
    re.IGNORECASE,
)
_CHIP_PREFIX_PKG_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:[RCLF]|RES|CAP|IND|LED)[-_]?(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)(?=$|[^0-9])",
    re.IGNORECASE,
)
_THT_FOOTPRINT_RE = re.compile(
    r"(?:HDR|HEADER|PINHEADER|CONN[-_]?TH|DIP[-_]?\d+|TO-?220|TO-?92|TO-?247|TO-?3P|"
    r"KF301|KF128|KF2EDG|XH2\.?54|PH2\.?0|VH3\.?96|JST[-_]?XH|DC-?005|DC-?002|"
    r"RJ45|BNC|RELAY|TERMINAL|SCREW|AXIAL|RADIAL|THT|P2\.?54|P5\.?08|P3\.?81|"
    r"SW[-_]?TH|BUTTON[-_]?TH|FUSE[-_]?HOLDER|BARREL|DIP_SWITCH)",
    re.IGNORECASE,
)
_SPECIAL_SMT_RE = re.compile(
    r"(?:01005|0201|BGA|WLCSP|CSP|LGA|DFN-?0402|UQFN|VQFN)",
    re.IGNORECASE,
)
_GOLD_FINGER_NAME_RE = re.compile(
    r"(?:GOLD[_-]?FINGER|PCIE|M\.?2[_-]?KEY|NGFF|EDGE[_-]?CONN|SODIMM|DIMM)",
    re.IGNORECASE,
)
_SOLDER_MASK_ALIASES: dict[str, str] = {
    "green": "green",
    "绿": "green",
    "绿油": "green",
    "绿色": "green",
    "matte_black": "matte_black",
    "matte-black": "matte_black",
    "matte black": "matte_black",
    "哑黑": "matte_black",
    "哑光黑": "matte_black",
    "black": "black",
    "黑": "black",
    "黑油": "black",
    "blue": "blue",
    "蓝": "blue",
    "蓝油": "blue",
    "red": "red",
    "红": "red",
    "红油": "red",
    "white": "white",
    "白": "white",
    "白油": "white",
    "yellow": "yellow",
    "黄": "yellow",
    "黄油": "yellow",
    "purple": "purple",
    "紫": "purple",
    "紫油": "purple",
}
_ACTIVE_BASIC_MPN_HINTS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"\bAMS1117[-_ ]?3\.?3\b", re.I), "C6186", "AMS1117-3.3 SOT-223 LDO (Basic)"),
    (re.compile(r"\bLM358", re.I), "C7950", "LM358DR2G SOIC-8 Dual OpAmp (Basic)"),
    (re.compile(r"\bULN2003", re.I), "C7513", "ULN2003ADR SOIC-16 Darlington Array (Basic)"),
    (re.compile(r"\bSS34\b", re.I), "C8678", "SS34 40V/3A SMA Schottky (Basic)"),
    (re.compile(r"\bSS54\b", re.I), "C22452", "SS54 40V/5A SMB Schottky (Basic)"),
    (re.compile(r"\b1N4148W", re.I), "C2128", "1N4148WS SOD-323 Switching Diode (Basic)"),
    (re.compile(r"\bAO3400", re.I), "C20917", "AO3400A SOT-23 N-MOS (Basic)"),
    (re.compile(r"\bAO3401", re.I), "C15127", "AO3401A SOT-23 P-MOS (Basic)"),
    (re.compile(r"\bBSS138\b", re.I), "C78284", "BSS138 50V/220mA SOT-23 N-MOS (Basic)"),
    (re.compile(r"\bMMBT3904", re.I), "C20526", "MMBT3904 SOT-23 NPN (Basic)"),
    (re.compile(r"\bS8050\b", re.I), "C2146", "S8050 SOT-23 NPN (Basic)"),
    (re.compile(r"\bMMBT5551", re.I), "C2145", "MMBT5551 SOT-23 160V NPN (Basic)"),
    (re.compile(r"\bSTM32F103C8T6\b", re.I), "C8734", "STM32F103C8T6 LQFP-48 (Basic)"),
    (re.compile(r"\bSTM32F407ZET6\b", re.I), "C36869", "STM32F407ZET6 LQFP-144 (Basic)"),
)


def _normalize_pkg(footprint: str) -> str:
    raw = str(footprint or "").strip()
    if not raw:
        return ""
    m_chip = _CHIP_PREFIX_PKG_RE.search(raw)
    if m_chip:
        return m_chip.group(1).upper()
    m = _PKG_RE.search(raw)
    if m:
        tok = m.group(1).upper().replace("SOP-", "SOIC-")
        if tok == "SOT23":
            return "SOT-23"
        if tok == "SOT223":
            return "SOT-223"
        if tok == "SOD323":
            return "SOD-323"
        return tok
    return ""


def _normalize_solder_mask(color: str | None) -> str:
    key = str(color or "green").strip().lower()
    return _SOLDER_MASK_ALIASES.get(key, key or "green")


def _extract_ref_kind(des: str) -> str:
    m = re.match(r"^([A-Za-z]+)", (des or "").strip())
    if not m:
        return ""
    pref = m.group(1).upper()
    if pref in {"LED", "D", "VD", "TVS", "ESD"}:
        return "LED" if pref == "LED" else "D"
    if pref in {"R", "RN", "RT", "RV"}:
        return "R"
    if pref in {"C", "EC"}:
        return "C"
    if pref in {"L", "FB"}:
        return "L"
    if pref in {"Q", "VT", "M"}:
        return "Q"
    if pref in {"U", "IC"}:
        return "U"
    return pref


def _clean_placeholder_value(val: str, mpn: str = "") -> str:
    """Strip EasyEDA Pro unresolved template placeholders such as `={Manufacturer Part}`."""
    s = str(val or "").strip()
    if not s or (s.startswith("={") and s.endswith("}")):
        return ""
    return s


def _is_dnp_entry(
    *,
    dnp_flag: str = "",
    fitted_flag: str = "",
    value: str = "",
    comment: str = "",
    mpn: str = "",
) -> bool:
    if str(dnp_flag or "").strip().lower() in {"yes", "true", "1", "dnp", "dni", "是"}:
        return True
    if str(fitted_flag or "").strip().lower() in {"no", "false", "0", "否", "dnp", "dni"}:
        return True
    combined = f"{value} {comment} {mpn}".strip()
    if combined and _DNP_TEXT_RE.search(combined):
        return True
    val_u = str(value or "").strip().upper()
    if val_u in {"NC", "N/C", "N.C.", "UNPOPULATED", "NOT POPULATED"}:
        return True
    return False


def _is_non_bom_mechanical(
    designator: str,
    *,
    footprint: str = "",
    mpn: str = "",
    value: str = "",
    pad_count: int | None = None,
    lcsc: str = "",
) -> bool:
    des = str(designator or "").strip()
    if des and _IGNORED_MECH_RE.match(des):
        return True
    meta = f"{footprint} {mpn} {value}".strip()
    if meta and _NON_BOM_MECH_FP_RE.search(meta):
        return True
    if pad_count == 0 and not str(lcsc or "").strip():
        return True
    return False


def _extract_cap_voltage_v(text: str) -> float | None:
    s = str(text or "")
    m_kv = re.search(r"(?<![A-Z0-9])(\d+(?:\.\d+)?)\s*KV(?:DC)?(?![A-Z0-9])", s, re.IGNORECASE)
    if m_kv:
        try:
            v = float(m_kv.group(1)) * 1000.0
            return v if 100.0 <= v <= 10000.0 else None
        except ValueError:
            return None
    m = re.search(r"(?<![A-Z0-9])(\d+(?:\.\d+)?)\s*V(?:DC)?(?![A-Z0-9])", s, re.IGNORECASE)
    if not m:
        return None
    try:
        v = float(m.group(1))
        return v if 1.0 <= v <= 10000.0 else None
    except ValueError:
        return None


def _is_c0g_dielectric(text: str) -> bool:
    return bool(re.search(r"\b(?:C0G|COG|NP0|NPO)\b", str(text or ""), re.IGNORECASE))


def _point_inside_smd_pad(vx: float, vy: float, pad: Any) -> bool:
    """Exact hit test of via center `(vx, vy)` inside a possibly rotated SMD pad."""
    dx = vx - float(pad.x)
    dy = vy - float(pad.y)
    lw = float(getattr(pad, "pad_local_w", 0.0) or 0.0)
    lh = float(getattr(pad, "pad_local_h", 0.0) or 0.0)
    ang = float(getattr(pad, "pad_angle", 0.0) or 0.0)
    if lw > 0.0 and lh > 0.0:
        if abs(ang % 360.0) > 1e-6:
            rad = math.radians(-ang)
            ca, sa = math.cos(rad), math.sin(rad)
            lx = dx * ca - dy * sa
            ly = dx * sa + dy * ca
        else:
            lx, ly = dx, dy
        hw, hh = 0.5 * lw, 0.5 * lh
    else:
        lx, ly = dx, dy
        hw, hh = 0.5 * float(pad.width), 0.5 * float(pad.height)
    if hw <= 0.0 or hh <= 0.0:
        return False
    shape = str(getattr(pad, "pad_shape", "RECT") or "RECT").upper()
    if shape in {"ELLIPSE", "CIRCLE", "ROUND"}:
        return (lx / hw) ** 2 + (ly / hh) ** 2 <= 1.0 + 1e-6
    return abs(lx) <= hw + 1e-6 and abs(ly) <= hh + 1e-6


def _extract_gerber_min_trace_mil(fab_pkg: FabPackage) -> float | None:
    """Compute true minimum copper trace width (mil) from RS-274X Gerber, excluding pour-border strokes.

    EasyEDA Pro emits a thin `3.0~4.0 mil` circular aperture outline stroke immediately around every
    `G36*...G37*` filled copper pour polygon. Those strokes are part of solid copper pour boundaries,
    not standalone etched traces. Excluding dark `draw` ops whose endpoints lie on dark `region`
    vertices on the same copper layer recovers the exact routed trace width without false positives.
    """
    filtered_widths_mm: list[float] = []
    fallback_widths_mm: list[float] = []
    quant_nm = 10_000  # 10 um quantization for vertex coincidence

    for ld in fab_pkg.copper_layers.values():
        if ld.operations:
            reg_pts: set[tuple[int, int]] = set()
            for op in ld.operations:
                if op.kind == "region" and op.dark:
                    for poly in op.paths:
                        for px, py in poly:
                            reg_pts.add((round(px / quant_nm), round(py / quant_nm)))
            for op in ld.operations:
                if op.kind != "draw" or not op.dark or not op.aperture:
                    continue
                w_mm = op.aperture.width / 1_000_000.0
                if w_mm <= 0.0:
                    continue
                fallback_widths_mm.append(w_mm)
                if reg_pts:
                    on_reg = True
                    for path in op.paths:
                        if not path:
                            continue
                        p0 = (round(path[0][0] / quant_nm), round(path[0][1] / quant_nm))
                        p1 = (round(path[-1][0] / quant_nm), round(path[-1][1] / quant_nm))
                        if p0 not in reg_pts or p1 not in reg_pts:
                            on_reg = False
                            break
                    if on_reg:
                        continue
                filtered_widths_mm.append(w_mm)
        else:
            for seg in ld.segments:
                if seg.width_mm > 0.0:
                    filtered_widths_mm.append(seg.width_mm)
                    fallback_widths_mm.append(seg.width_mm)

    use_widths = filtered_widths_mm or fallback_widths_mm
    if not use_widths:
        return None
    return round(min(use_widths) * MM_TO_MIL, 2)


def _detect_gerber_vippo(fab_pkg: FabPackage) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Detect Via-in-Pad hits directly from standalone Gerber outer-layer flashes + Excellon drills."""
    top_flashes = fab_pkg.copper_layers[1].flashes if 1 in fab_pkg.copper_layers else []
    bot_flashes = fab_pkg.copper_layers[2].flashes if 2 in fab_pkg.copper_layers else []
    if not top_flashes and not bot_flashes:
        return [], []

    def _index_flashes(fls: list[Any]) -> dict[tuple[int, int], list[Any]]:
        grid: dict[tuple[int, int], list[Any]] = {}
        for fl in fls:
            if max(fl.w_mm, fl.h_mm) <= 0.0:
                continue
            x1 = int(math.floor((fl.x_mm - 0.5 * fl.w_mm) / 0.5))
            x2 = int(math.floor((fl.x_mm + 0.5 * fl.w_mm) / 0.5))
            y1 = int(math.floor((fl.y_mm - 0.5 * fl.h_mm) / 0.5))
            y2 = int(math.floor((fl.y_mm + 0.5 * fl.h_mm) / 0.5))
            if (x2 - x1 + 1) * (y2 - y1 + 1) > 400:
                continue
            for gx in range(x1, x2 + 1):
                for gy in range(y1, y2 + 1):
                    grid.setdefault((gx, gy), []).append(fl)
        return grid

    top_grid = _index_flashes(top_flashes)
    bot_grid = _index_flashes(bot_flashes)
    vip_sig: list[dict[str, Any]] = []
    vip_th: list[dict[str, Any]] = []

    for d in fab_pkg.drills:
        if not d.plated or d.end_mm is not None or d.diam_mm <= 0.0 or d.diam_mm > 0.45:
            continue
        gx, gy = int(math.floor(d.x_mm / 0.5)), int(math.floor(d.y_mm / 0.5))
        t_hits = [
            fl for fl in top_grid.get((gx, gy), ())
            if abs(d.x_mm - fl.x_mm) <= 0.5 * fl.w_mm + 1e-4 and abs(d.y_mm - fl.y_mm) <= 0.5 * fl.h_mm + 1e-4
        ]
        b_hits = [
            fl for fl in bot_grid.get((gx, gy), ())
            if abs(d.x_mm - fl.x_mm) <= 0.5 * fl.w_mm + 1e-4 and abs(d.y_mm - fl.y_mm) <= 0.5 * fl.h_mm + 1e-4
        ]
        matched = False
        for side_lbl, hits, opp in (("Top", t_hits, b_hits), ("Bottom", b_hits, t_hits)):
            for fl in hits:
                # Ignore standard circular via annular ring centered on the drill
                is_via_ring = (
                    fl.shape == "C"
                    and math.hypot(d.x_mm - fl.x_mm, d.y_mm - fl.y_mm) <= 0.05
                    and fl.w_mm <= max(0.75, d.diam_mm + 0.45)
                )
                if is_via_ring:
                    continue
                # Ignore through-hole pads that have an identical centered pad on the opposite outer layer
                has_matching_th = any(
                    math.hypot(fl.x_mm - of.x_mm, fl.y_mm - of.y_mm) <= 0.05
                    and abs(fl.w_mm - of.w_mm) <= 0.05
                    and abs(fl.h_mm - of.h_mm) <= 0.05
                    for of in opp
                )
                if has_matching_th:
                    continue
                is_thermal = min(fl.w_mm, fl.h_mm) >= 1.4 and (fl.w_mm * fl.h_mm) >= 2.25
                hit = {
                    "via_id": f"{d.source_file}:{d.line}",
                    "net": "",
                    "pad": f"{side_lbl}@({d.x_mm:.2f},{d.y_mm:.2f})mm",
                    "thermal_pad": is_thermal,
                }
                if is_thermal:
                    vip_th.append(hit)
                else:
                    vip_sig.append(hit)
                matched = True
                break
            if matched:
                break
    return vip_sig, vip_th


def _load_merged_basic_catalog() -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], list[tuple[str, float, str]]]]:
    """Merge `jlcpcb_basic_parts.json`, verified `standard_parts.json` (`basic=True`), and verified extras."""
    db = load_basic_db()
    basic_map: dict[str, dict[str, Any]] = {
        k.upper(): dict(v) for k, v in (db.get("parts") or {}).items()
    }
    try:
        std_parts = load_standard_parts().get("parts") or []
    except Exception:
        std_parts = []
    for item in std_parts:
        if not item.get("basic"):
            continue
        code = str(item.get("lcsc") or "").strip().upper()
        if not code.startswith("C"):
            continue
        cat = str(item.get("category") or "").lower()
        kind = {"resistor": "R", "capacitor": "C", "diode": "D", "led": "LED", "inductor": "L"}.get(cat, "U")
        pkg = _normalize_pkg(str(item.get("footprint") or ""))
        val_num = parse_eng_value(str(item.get("value") or ""), expected_kind=kind) if kind in {"R", "C"} else 0.0
        # Verified `standard_parts.json` (SYS_LIB LCSC verified) overrides stale entries on conflict
        basic_map[code] = {
            "kind": kind,
            "pkg": pkg,
            "val": float(val_num) if val_num is not None else 0.0,
            "label": f"{item.get('value', '')} {pkg} ({item.get('mpn', code)})".strip(),
        }

    for code, meta in _VERIFIED_EXTRA_BASIC_PARTS.items():
        if code not in basic_map:
            basic_map[code] = dict(meta)

    by_kind_pkg: dict[tuple[str, str], list[tuple[str, float, str]]] = {}
    for code, meta in sorted(basic_map.items()):
        k = str(meta.get("kind") or "")
        pkg = _normalize_pkg(str(meta.get("pkg") or "")) or str(meta.get("pkg") or "").upper()
        if k in {"R", "C"} and pkg:
            by_kind_pkg.setdefault((k, pkg), []).append(
                (code, float(meta.get("val") or 0.0), str(meta.get("label") or code))
            )
    return basic_map, by_kind_pkg


def _seg_to_seg_dist(
    ax1: float, ay1: float, ax2: float, ay2: float,
    bx1: float, by1: float, bx2: float, by2: float,
) -> float:
    """Exact Euclidean distance between two 2D line segments."""
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    def _on_seg(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> bool:
        return min(px, rx) - 1e-9 <= qx <= max(px, rx) + 1e-9 and min(py, ry) - 1e-9 <= qy <= max(py, ry) + 1e-9

    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)

    if (o1 * o2 < 0.0) and (o3 * o4 < 0.0):
        return 0.0
    if abs(o1) <= 1e-9 and _on_seg(ax1, ay1, bx1, by1, ax2, ay2):
        return 0.0
    if abs(o2) <= 1e-9 and _on_seg(ax1, ay1, bx2, by2, ax2, ay2):
        return 0.0
    if abs(o3) <= 1e-9 and _on_seg(bx1, by1, ax1, ay1, bx2, by2):
        return 0.0
    if abs(o4) <= 1e-9 and _on_seg(bx1, by1, ax2, ay2, bx2, by2):
        return 0.0

    def _pt_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
        dx, dy = x2 - x1, y2 - y1
        lsq = dx * dx + dy * dy
        if lsq <= 1e-12:
            return math.hypot(px - x1, py - y1)
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / lsq))
        return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))

    return min(
        _pt_seg(ax1, ay1, bx1, by1, bx2, by2),
        _pt_seg(ax2, ay2, bx1, by1, bx2, by2),
        _pt_seg(bx1, by1, ax1, ay1, ax2, ay2),
        _pt_seg(bx2, by2, ax1, ay1, ax2, ay2),
    )


def _compute_min_trace_spacing_mil(tracks: list[PcbTrack]) -> float | None:
    """Fast spatial-grid edge-to-edge clearance across same-layer distinct-net tracks (mil)."""
    by_layer: dict[int, list[PcbTrack]] = {}
    for t in tracks:
        if t.width > 0.0 and t.net:
            by_layer.setdefault(t.layer_id, []).append(t)

    min_gap: float | None = None
    cell = 25.0
    pad = 12.0

    for layer_tracks in by_layer.values():
        if len(layer_tracks) < 2:
            continue
        grid: dict[tuple[int, int], list[int]] = {}
        bboxes: list[tuple[float, float, float, float]] = []
        for idx, t in enumerate(layer_tracks):
            hw = 0.5 * t.width + pad
            x1, x2 = min(t.x1, t.x2) - hw, max(t.x1, t.x2) + hw
            y1, y2 = min(t.y1, t.y2) - hw, max(t.y1, t.y2) + hw
            bboxes.append((x1, y1, x2, y2))
            gx1, gx2 = int(math.floor(x1 / cell)), int(math.floor(x2 / cell))
            gy1, gy2 = int(math.floor(y1 / cell)), int(math.floor(y2 / cell))
            if (gx2 - gx1 + 1) * (gy2 - gy1 + 1) <= 400:
                for gx in range(gx1, gx2 + 1):
                    for gy in range(gy1, gy2 + 1):
                        grid.setdefault((gx, gy), []).append(idx)
            else:
                # DDA stepping along long diagonal traces so zero board-spanning nets are skipped
                seg_len = math.hypot(t.x2 - t.x1, t.y2 - t.y1)
                steps = max(1, int(math.ceil(seg_len / (cell * 0.5))))
                r_cells = max(1, int(math.ceil(hw / cell)))
                visited: set[tuple[int, int]] = set()
                for s in range(steps + 1):
                    u = s / steps
                    px = t.x1 + (t.x2 - t.x1) * u
                    py = t.y1 + (t.y2 - t.y1) * u
                    cgx = int(math.floor(px / cell))
                    cgy = int(math.floor(py / cell))
                    for dgx in range(-r_cells, r_cells + 1):
                        for dgy in range(-r_cells, r_cells + 1):
                            visited.add((cgx + dgx, cgy + dgy))
                for cell_key in visited:
                    grid.setdefault(cell_key, []).append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for bucket in grid.values():
            nb = len(bucket)
            if nb < 2:
                continue
            for i in range(nb):
                ia = bucket[i]
                ta = layer_tracks[ia]
                ba = bboxes[ia]
                for j in range(i + 1, nb):
                    ib = bucket[j]
                    if ia == ib:
                        continue
                    pk = (ia, ib) if ia < ib else (ib, ia)
                    if pk in seen_pairs:
                        continue
                    seen_pairs.add(pk)
                    tb = layer_tracks[ib]
                    if ta.net == tb.net:
                        continue
                    bb = bboxes[ib]
                    if ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1]:
                        continue
                    center_d = _seg_to_seg_dist(ta.x1, ta.y1, ta.x2, ta.y2, tb.x1, tb.y1, tb.x2, tb.y2)
                    edge_gap = max(0.0, center_d - 0.5 * (ta.width + tb.width))
                    if min_gap is None or edge_gap < min_gap:
                        min_gap = edge_gap
    return round(min_gap, 2) if min_gap is not None else None


def _pt_to_outline_dist_mil(px: float, py: float, outline: list[tuple[float, float]], bbox: tuple[float, float, float, float]) -> float:
    """Distance from point `(px, py)` to board boundary edges in mil."""
    if len(outline) >= 3:
        best = float("inf")
        n = len(outline)
        for i in range(n):
            x1, y1 = outline[i]
            x2, y2 = outline[(i + 1) % n]
            dx, dy = x2 - x1, y2 - y1
            lsq = dx * dx + dy * dy
            if lsq <= 1e-9:
                d = math.hypot(px - x1, py - y1)
            else:
                t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / lsq))
                d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
            if d < best:
                best = d
        return best
    bx1, by1, bx2, by2 = bbox
    return min(abs(px - bx1), abs(px - bx2), abs(py - by1), abs(py - by2))


def _extract_gerber_outline_metrics(gerber_path: Path) -> dict[str, Any]:
    """Extract board dimensions & outline/slot hints from a Gerber ZIP or directory."""
    files_raw: list[tuple[str, bytes]] = []
    if gerber_path.is_file() and gerber_path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(gerber_path) as zf:
                for m in zf.infolist():
                    if not m.is_dir():
                        files_raw.append((m.filename, zf.read(m)))
        except (zipfile.BadZipFile, OSError):
            return {}
    elif gerber_path.is_dir():
        for p in sorted(gerber_path.rglob("*")):
            if p.is_file():
                files_raw.append((p.relative_to(gerber_path).as_posix(), p.read_bytes()))

    outline_files: list[tuple[str, bytes]] = []
    for fname, raw in files_raw:
        low = Path(fname).name.lower()
        ext = Path(fname).suffix.lower()
        if ext in {".gko", ".gm1", ".gml"} or any(k in low for k in ("outline", "edge_cuts", "edge.cuts", "profile", "boardoutline")):
            outline_files.append((fname, raw))

    xs: list[float] = []
    ys: list[float] = []
    for fname, raw in outline_files:
        try:
            ld = parse_rs274x_gerber(_decode_text_bytes(raw), 11, fname)
        except Exception:
            continue
        for seg in ld.segments:
            xs.extend((seg.x1_mm, seg.x2_mm))
            ys.extend((seg.y1_mm, seg.y2_mm))
        for poly in ld.regions:
            for px, py in poly:
                xs.append(px)
                ys.append(py)

    if xs and ys:
        w = round(max(xs) - min(xs), 2)
        h = round(max(ys) - min(ys), 2)
        return {
            "width_mm": w,
            "height_mm": h,
            "outline_source": outline_files[0][0],
        }
    return {}


def _parse_rich_bom_csv(bom_path: Path) -> list[dict[str, Any]]:
    """Parse JLCPCB / EasyEDA BOM CSV/TSV preserving Value, Footprint, LCSC, MPN, Qty & DNP."""
    raw = bom_path.read_bytes()
    text = _decode_text_bytes(raw)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    delim = "\t" if "\t" in lines[0] else ","
    reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim)
    rows: list[dict[str, Any]] = []
    for r in reader:
        clean = {str(k or "").strip().lstrip("\ufeff"): str(v or "").strip() for k, v in r.items() if k is not None}
        if not any(clean.values()):
            continue
        low_map = {k.lower(): v for k, v in clean.items()}

        def _pick(*keys: str, _src: dict[str, str] = low_map) -> str:
            for k in keys:
                val = _src.get(k.lower(), "")
                if val:
                    return val
            return ""

        dnp_flag = _pick("dnp", "do not populate", "不贴片")
        fitted_flag = _pick("add into bom", "addintobom", "fitted", "populate", "贴片")
        lcsc = _pick("lcsc part #", "lcsc part name", "lcsc part", "lcsc", "supplier part", "立创商城编号", "jlcpcb part #").upper()
        mpn = _pick("manufacturer part", "mpn", "型号", "part number")
        comment = _pick("comment", "备注")
        val_raw = _pick("value", "值", "comment")
        val = _clean_placeholder_value(val_raw, mpn)
        fp = _pick("footprint", "封装", "package", "footprintname")

        if _is_dnp_entry(dnp_flag=dnp_flag, fitted_flag=fitted_flag, value=val_raw, comment=comment, mpn=mpn):
            continue

        des_raw = _pick("designator", "位号", "refdes", "reference", "ref", "元件位号")
        raw_refs = [x.strip() for x in re.split(r"[,;\s]+", des_raw) if x.strip()]
        refs = [x for x in raw_refs if not _is_non_bom_mechanical(x, footprint=fp, mpn=mpn, value=val, lcsc=lcsc)]
        # If the row had explicit designators and ALL of them were mechanical/fiducial/test-points, skip it!
        if raw_refs and not refs:
            continue
        if not raw_refs and _is_non_bom_mechanical("", footprint=fp, mpn=mpn, value=val, lcsc=lcsc):
            continue

        qty_raw = _pick("quantity", "qty", "数量")
        try:
            qty = int(re.search(r"\d+", qty_raw).group(0)) if qty_raw and re.search(r"\d+", qty_raw) else len(refs)
        except Exception:
            qty = len(refs)
        if not refs and qty <= 0:
            continue
        # When some mechanical refs were filtered out of a mixed row, clamp qty to remaining valid refs
        eff_qty = len(refs) if (raw_refs and len(refs) < len(raw_refs)) else max(qty, len(refs), 1)
        rows.append(
            {
                "designators": refs or [f"PART_{len(rows) + 1}"],
                "qty": eff_qty,
                "lcsc": lcsc,
                "mpn": mpn,
                "value": val,
                "footprint": fp,
            }
        )
    return rows


def _parse_rich_cpl_csv(cpl_path: Path) -> list[dict[str, Any]]:
    """Parse CPL CSV/TSV preserving side (`layer_id`), optional `footprint`, and optional `smd` flag."""
    text = _decode_text_bytes(cpl_path.read_bytes())
    base_rows = parse_cpl_text(text)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return base_rows
    delim = "\t" if "\t" in lines[0] else ","
    extra_by_des: dict[str, dict[str, Any]] = {}
    try:
        reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim)
        for r in reader:
            clean = {str(k or "").strip().lstrip("\ufeff").lower(): str(v or "").strip() for k, v in r.items() if k is not None}
            des = clean.get("designator") or clean.get("位号") or clean.get("ref") or ""
            if not des:
                continue
            fp = clean.get("footprint") or clean.get("封装") or clean.get("package") or ""
            smd_s = (clean.get("smd") or "").strip().lower()
            is_smd: bool | None = None
            if smd_s in {"yes", "true", "1", "smd", "是"}:
                is_smd = True
            elif smd_s in {"no", "false", "0", "th", "tht", "否"}:
                is_smd = False
            extra_by_des[des] = {"footprint": fp, "is_smd": is_smd}
    except Exception:
        extra_by_des = {}
    for row in base_rows:
        ext = extra_by_des.get(str(row.get("designator") or "").strip())
        if ext:
            if ext.get("footprint"):
                row["footprint"] = ext["footprint"]
            if ext.get("is_smd") is not None:
                row["is_smd"] = ext["is_smd"]
    return base_rows


def _detect_input_kind(path: Path) -> str:
    if path.is_dir():
        if any(path.glob("*.eprj3")) or (path / "PCB").is_dir() or (path / "SHEET").is_dir():
            return "project"
        return "gerber"
    ext = path.suffix.lower()
    if ext in {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru"}:
        return "project"
    if ext == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                names = [n.lower() for n in zf.namelist()]
            if any(n.endswith((".epcb2", ".esch2", ".eprj3")) or n.endswith("project.json") for n in names):
                return "project"
        except (zipfile.BadZipFile, OSError):
            pass
        return "gerber"
    if ext in {".csv", ".tsv", ".txt"}:
        try:
            head = _decode_text_bytes(path.read_bytes()[:4096]).splitlines()[0].lower()
        except Exception:
            head = ""
        if any(k in head for k in ("mid x", "center-x", "rotation", "x坐标")) and "lcsc" not in head:
            return "cpl"
        return "bom"
    return "project"


def _analyze_pcb_process(
    pcb: ParsedPcb | None,
    fab_pkg: FabPackage | None,
    gerber_outline: dict[str, Any],
    *,
    board_thickness_mm: float = 1.6,
    solder_mask_color: str = "green",
    material: str = "FR-4",
    surface_finish: str | None = None,
    copper_oz: float = 1.0,
    has_castellated: bool | None = None,
    has_gold_fingers: bool | None = None,
    has_blind_buried: bool | None = None,
) -> dict[str, Any]:
    """Extract physical board specs and evaluate JLCPCB free-prototyping redlines."""
    width_mm: float | None = None
    height_mm: float | None = None
    layer_count: int | None = None
    min_track_mil: float | None = None
    min_spacing_mil: float | None = None
    min_via_drill_mm: float | None = None
    min_via_od_mm: float | None = None
    min_hole_drill_mm: float | None = None
    min_annular_ring_mm: float | None = None
    blind_buried_vias: list[dict[str, Any]] = []
    vip_signal_hits: list[dict[str, Any]] = []
    vip_thermal_hits: list[dict[str, Any]] = []
    slot_triggers: list[dict[str, Any]] = []
    castellated_hits: list[dict[str, Any]] = []
    gold_finger_hits: list[dict[str, Any]] = []
    outline_source = "unmeasured"

    if pcb is not None:
        bx1, by1, bx2, by2 = pcb.board_bbox
        if bx2 > bx1 and by2 > by1:
            width_mm = round((bx2 - bx1) * MIL_TO_MM, 2)
            height_mm = round((by2 - by1) * MIL_TO_MM, 2)
            outline_source = "pcb_outline"
        layer_count = len(active_copper_layers(pcb))
        widths = [t.width for t in pcb.tracks if t.width > 0.0]
        if widths:
            min_track_mil = round(min(widths), 2)
            min_spacing_mil = _compute_min_trace_spacing_mil(pcb.tracks)

        all_vias = [*pcb.vias, *pcb.footprint_vias]
        for v in all_vias:
            hd_mm = v.hole_d * MIL_TO_MM
            od_mm = v.via_d * MIL_TO_MM
            if hd_mm > 0.0:
                min_via_drill_mm = hd_mm if min_via_drill_mm is None else min(min_via_drill_mm, hd_mm)
                min_hole_drill_mm = hd_mm if min_hole_drill_mm is None else min(min_hole_drill_mm, hd_mm)
            if od_mm > 0.0:
                min_via_od_mm = od_mm if min_via_od_mm is None else min(min_via_od_mm, od_mm)
            if od_mm > 0.0 and hd_mm > 0.0:
                ring = 0.5 * (od_mm - hd_mm)
                min_annular_ring_mm = ring if min_annular_ring_mm is None else min(min_annular_ring_mm, ring)
            vtype = (v.via_type or "NORMAL").upper()
            is_bb = any(tok in vtype for tok in ("BLIND", "BURIED", "MICRO"))
            if not is_bb and v.start_layer_id is not None and v.end_layer_id is not None:
                if {v.start_layer_id, v.end_layer_id} != {1, 2}:
                    is_bb = True
            if is_bb:
                blind_buried_vias.append(
                    {
                        "via_id": v.via_id,
                        "net": v.net,
                        "via_type": vtype,
                        "span": [v.start_layer_id, v.end_layer_id],
                    }
                )

        # Collect SMD pads for VIPPO & gold-finger checks, and TH pads for drill/slot/castellated checks
        smd_pads: list[tuple[str, Any, bool]] = []
        edge_finger_candidates: dict[str, list[tuple[str, float, float]]] = {
            "left": [],
            "right": [],
            "bottom": [],
            "top": [],
        }

        for des, comp in sorted(pcb.components.items()):
            if _GOLD_FINGER_NAME_RE.search(f"{comp.footprint_name} {comp.mpn} {comp.value}"):
                gold_finger_hits.append({"ref": des, "reason": f"Edge-connector footprint '{comp.footprint_name}'"})
            for p in comp.pads:
                if p.hole_d > 0.1 or p.layer_id == 12:
                    hd_mm = p.hole_d * MIL_TO_MM
                    if hd_mm > 0.0:
                        min_hole_drill_mm = hd_mm if min_hole_drill_mm is None else min(min_hole_drill_mm, hd_mm)
                    # Plated slot pad detection
                    ht = (p.hole_type or "ROUND").upper()
                    is_slot = ht == "SLOT" or (
                        p.hole_w > 0.1 and p.hole_h > 0.1 and abs(p.hole_w - p.hole_h) > 2.0
                    )
                    if is_slot:
                        sw_mm = min(p.hole_w, p.hole_h) * MIL_TO_MM if (p.hole_w > 0.1 and p.hole_h > 0.1) else hd_mm
                        slot_triggers.append(
                            {
                                "kind": "plated_slot_pad" if p.plated else "npth_slot_pad",
                                "ref": f"{des}.{p.num}",
                                "min_width_mm": round(sw_mm, 3),
                                "plated": bool(p.plated),
                            }
                        )
                    # Castellated half-hole detection: round plated TH pad whose drill cuts the board outline
                    if (
                        p.plated
                        and not is_slot
                        and width_mm is not None
                        and not _is_non_bom_mechanical(
                            des, footprint=comp.footprint_name, mpn=comp.mpn, value=comp.value, lcsc=comp.lcsc
                        )
                    ):
                        d_edge = _pt_to_outline_dist_mil(p.x, p.y, pcb.board_outline, pcb.board_bbox)
                        drill_cut_lim = min(14.0, max(6.0, 0.5 * p.hole_d + 2.0))
                        if d_edge <= drill_cut_lim:
                            castellated_hits.append(
                                {
                                    "ref": f"{des}.{p.num}",
                                    "edge_dist_mm": round(d_edge * MIL_TO_MM, 3),
                                }
                            )
                else:
                    # SMD pad
                    pnum_u = str(p.num or "").upper()
                    is_thermal = (
                        pnum_u in {"EP", "EPAD", "PAD", "0", "THERMAL"}
                        or (min(p.width, p.height) >= 55.0 and p.width * p.height >= 3500.0)
                    )
                    smd_pads.append((des, p, is_thermal))
                    # Gold finger pad candidate check: elongated SMD pad near board edge
                    if width_mm is not None and p.layer_id in {1, 2}:
                        long_side = max(p.width, p.height)
                        short_side = max(1.0, min(p.width, p.height))
                        if long_side >= 60.0 and (long_side / short_side) >= 1.8:
                            if abs(p.x - bx1) <= 130.0:
                                edge_finger_candidates["left"].append((des, p.y, p.x))
                            elif abs(p.x - bx2) <= 130.0:
                                edge_finger_candidates["right"].append((des, p.y, p.x))
                            elif abs(p.y - by1) <= 130.0:
                                edge_finger_candidates["bottom"].append((des, p.x, p.y))
                            elif abs(p.y - by2) <= 130.0:
                                edge_finger_candidates["top"].append((des, p.x, p.y))

        # Check aligned row of >= 6 elongated edge pads -> gold fingers
        for edge_name, cands in edge_finger_candidates.items():
            if len(cands) >= 6:
                coords = sorted(c[1] for c in cands)
                pitches = [coords[i + 1] - coords[i] for i in range(len(coords) - 1) if coords[i + 1] - coords[i] > 5.0]
                if len(pitches) >= 5 and max(pitches) <= 115.0:
                    gold_finger_hits.append(
                        {
                            "edge": edge_name,
                            "pad_count": len(cands),
                            "reason": f"{len(cands)} aligned elongated SMD pads along {edge_name} board edge",
                        }
                    )

        # Via-in-pad check (vias landing inside SMD pads in exact pad-local rotated geometry)
        for v in all_vias:
            for des, p, is_thermal in smd_pads:
                if _point_inside_smd_pad(v.x, v.y, p):
                    hit = {
                        "via_id": v.via_id,
                        "net": v.net,
                        "pad": f"{des}.{p.num}",
                        "thermal_pad": is_thermal,
                    }
                    if is_thermal:
                        vip_thermal_hits.append(hit)
                    else:
                        vip_signal_hits.append(hit)
                    break

        # Board cutouts / internal milling slots
        for idx_c, (cx1, cy1, cx2, cy2) in enumerate(pcb.cutouts):
            cw_mm = abs(cx2 - cx1) * MIL_TO_MM
            ch_mm = abs(cy2 - cy1) * MIL_TO_MM
            min_dim = min(cw_mm, ch_mm)
            if min_dim > 0.0 and min_dim < 0.8:
                slot_triggers.append(
                    {
                        "kind": "micro_cutout_slot",
                        "ref": f"CUTOUT_{idx_c + 1}",
                        "min_width_mm": round(min_dim, 3),
                        "plated": False,
                    }
                )

    # Supplement / override from Gerber package when provided
    if fab_pkg is not None:
        if layer_count is None and fab_pkg.copper_layers:
            layer_count = len(fab_pkg.copper_layers)
        if width_mm is None and gerber_outline.get("width_mm"):
            width_mm = float(gerber_outline["width_mm"])
            height_mm = float(gerber_outline["height_mm"])
            outline_source = str(gerber_outline.get("outline_source") or "gerber_outline")
        elif width_mm is None and fab_pkg.copper_layers:
            gxs: list[float] = []
            gys: list[float] = []
            for ld in fab_pkg.copper_layers.values():
                for fl in ld.flashes:
                    gxs.extend((fl.x_mm - 0.5 * fl.w_mm, fl.x_mm + 0.5 * fl.w_mm))
                    gys.extend((fl.y_mm - 0.5 * fl.h_mm, fl.y_mm + 0.5 * fl.h_mm))
                for seg in ld.segments:
                    gxs.extend((seg.x1_mm, seg.x2_mm))
                    gys.extend((seg.y1_mm, seg.y2_mm))
            if gxs and gys:
                width_mm = round(max(gxs) - min(gxs), 2)
                height_mm = round(max(gys) - min(gys), 2)
                outline_source = "gerber_copper_bbox_fallback"

        g_min_mil = _extract_gerber_min_trace_mil(fab_pkg)
        if g_min_mil is not None:
            min_track_mil = g_min_mil if min_track_mil is None else min(min_track_mil, g_min_mil)

        if pcb is None and not vip_signal_hits and not vip_thermal_hits:
            g_vip_sig, g_vip_th = _detect_gerber_vippo(fab_pkg)
            vip_signal_hits.extend(g_vip_sig)
            vip_thermal_hits.extend(g_vip_th)

        for d in fab_pkg.drills:
            if d.diam_mm > 0.0:
                min_hole_drill_mm = d.diam_mm if min_hole_drill_mm is None else min(min_hole_drill_mm, d.diam_mm)
                if d.plated:
                    min_via_drill_mm = d.diam_mm if min_via_drill_mm is None else min(min_via_drill_mm, d.diam_mm)
            if d.end_mm is not None:
                slot_triggers.append(
                    {
                        "kind": "gerber_routed_slot",
                        "ref": f"{d.source_file}:{d.line}",
                        "min_width_mm": round(d.diam_mm, 3),
                        "plated": bool(d.plated),
                    }
                )
            if d.span is not None and layer_count and d.span != (1, layer_count):
                blind_buried_vias.append(
                    {
                        "via_id": f"{d.source_file}:{d.line}",
                        "net": "",
                        "via_type": "BLIND_OR_BURIED",
                        "span": list(d.span),
                    }
                )
        for code, _sev, detail in fab_pkg.issues:
            if code == "FAB_UNSUPPORTED_SPAN":
                blind_buried_vias.append(
                    {
                        "via_id": detail,
                        "net": "",
                        "via_type": "BLIND_OR_BURIED_DRL",
                        "span": [],
                    }
                )

    eff_layers = layer_count if layer_count is not None else 2
    mask_norm = _normalize_solder_mask(solder_mask_color)
    mat_norm = str(material or "FR-4").strip().upper()
    finish_norm = (
        str(surface_finish).strip().upper()
        if surface_finish
        else ("ENIG" if eff_layers == 6 else "HASL")
    )

    eff_blind_buried = bool(has_blind_buried) if has_blind_buried is not None else bool(blind_buried_vias)
    eff_castellated = bool(has_castellated) if has_castellated is not None else (len(castellated_hits) >= 2)
    eff_gold_fingers = bool(has_gold_fingers) if has_gold_fingers is not None else bool(gold_finger_hits)

    # Evaluate JLCPCB Free-Prototyping Redline Gates
    checks: list[dict[str, Any]] = []
    pcb_surcharge_min = 0.0
    pcb_surcharge_max = 0.0
    free_coupon_blockers: list[str] = []

    def _add_check(
        code: str,
        name: str,
        status: str,
        measured: str,
        limit: str,
        surcharge_range: tuple[float, float],
        advice: str,
        *,
        blocks_free_coupon: bool = False,
    ) -> None:
        nonlocal pcb_surcharge_min, pcb_surcharge_max
        checks.append(
            {
                "code": code,
                "name": name,
                "status": status,  # PASS | WARN | FAIL | UNMEASURED
                "measured": measured,
                "free_limit": limit,
                "surcharge_cny_range": [round(surcharge_range[0], 2), round(surcharge_range[1], 2)],
                "blocks_free_coupon": blocks_free_coupon,
                "advice": advice,
            }
        )
        if status == "FAIL":
            pcb_surcharge_min += surcharge_range[0]
            pcb_surcharge_max += surcharge_range[1]
            if blocks_free_coupon:
                free_coupon_blockers.append(code)
        elif status == "WARN":
            pcb_surcharge_min += surcharge_range[0]
            pcb_surcharge_max += surcharge_range[1]

    # 1. Board Size <= 100 x 100 mm (with 6L <= 50 x 50 mm dual-region golden tier vs 50~100 mm domestic tier)
    free_size_tier = "unmeasured"
    if width_mm is None or height_mm is None:
        _add_check(
            "FREE_SIZE_LIMIT",
            "板框尺寸 (免费券 <= 100×100mm)",
            "UNMEASURED",
            "未提供板框/Gerber",
            "<= 100.0 × 100.0 mm",
            (0.0, 0.0),
            "补充 .eprj3 / .epro2 或 Gerber.zip(.GKO) 以核验 100×100mm 免费券门槛。",
        )
    elif min(width_mm, height_mm) < FREE_BOARD_MIN_DIM_MM - 0.05:
        free_size_tier = "under_10mm"
        _add_check(
            "FREE_SIZE_LIMIT",
            "板框尺寸 (免费券 10~100mm)",
            "FAIL",
            f"{width_mm:.2f} × {height_mm:.2f} mm",
            "10.0 ~ 100.0 mm",
            (30.0, 80.0),
            "单边小于 10mm 超出免费打样最小单片尺寸，建议加宽或加辅助工艺边至 >= 10mm。",
            blocks_free_coupon=True,
        )
    else:
        over_w = max(0.0, width_mm - FREE_BOARD_LIMIT_MM)
        over_h = max(0.0, height_mm - FREE_BOARD_LIMIT_MM)
        if width_mm <= FREE_BOARD_LIMIT_MM + 0.05 and height_mm <= FREE_BOARD_LIMIT_MM + 0.05:
            if eff_layers == 6:
                within_50 = (
                    width_mm <= SIX_LAYER_GLOBAL_PROMO_LIMIT_MM + 0.05
                    and height_mm <= SIX_LAYER_GLOBAL_PROMO_LIMIT_MM + 0.05
                )
                if within_50:
                    free_size_tier = "6l_le_50x50mm"
                    _add_check(
                        "FREE_SIZE_LIMIT",
                        "板框尺寸 (6L <=50×50mm 双区黄金档 / <=100×100mm 国内免费券)",
                        "PASS",
                        f"{width_mm:.2f} × {height_mm:.2f} mm",
                        "<= 50×50mm (双区) / <= 100×100mm (国内6L券)",
                        (0.0, 0.0),
                        "满足 <=50×50mm 6L 双区黄金档：国内享 6L 沉金盘中孔免费券 (5片¥0)，海外 JLCPCB 亦享 $2 沉金盘中孔特惠档。",
                    )
                else:
                    free_size_tier = "6l_50_to_100mm"
                    _add_check(
                        "FREE_SIZE_LIMIT",
                        "板框尺寸 (6L <=50×50mm 双区黄金档 / <=100×100mm 国内免费券)",
                        "PASS",
                        f"{width_mm:.2f} × {height_mm:.2f} mm",
                        "<= 100×100mm (国内6L券) / <= 50×50mm (海外$2档)",
                        (0.0, 0.0),
                        "满足国内嘉立创 6L 免费沉金盘中孔券 (<=100×100mm, 仅绿油1.6mm/月限1张/需真6L复杂度与晒照审核)；已超出海外 JLCPCB 6L <=50×50mm $2 特惠档。",
                    )
            else:
                free_size_tier = "le_100x100mm"
                _add_check(
                    "FREE_SIZE_LIMIT",
                    "板框尺寸 (免费券 <= 100×100mm)",
                    "PASS",
                    f"{width_mm:.2f} × {height_mm:.2f} mm",
                    "<= 100.0 × 100.0 mm",
                    (0.0, 0.0),
                    "满足嘉立创 10×10cm 免费打样尺寸上限。",
                )
        else:
            free_size_tier = "over_100x100mm"
            area_cm2 = (width_mm * height_mm) / 100.0
            if eff_layers <= 2:
                base_lo, base_hi = max(25.0, round(area_cm2 * 0.25, 0)), max(60.0, round(area_cm2 * 0.55, 0))
            elif eff_layers == 4:
                base_lo, base_hi = max(80.0, round(area_cm2 * 0.65, 0)), max(180.0, round(area_cm2 * 1.25, 0))
            else:
                base_lo, base_hi = max(220.0, round(area_cm2 * 1.4, 0)), max(480.0, round(area_cm2 * 2.4, 0))
            shrink_parts = []
            if over_w > 0:
                shrink_parts.append(f"宽缩减 {over_w:.1f} mm")
            if over_h > 0:
                shrink_parts.append(f"高缩减 {over_h:.1f} mm")
            _add_check(
                "FREE_SIZE_LIMIT",
                "板框尺寸 (免费券 <= 100×100mm)",
                "FAIL",
                f"{width_mm:.2f} × {height_mm:.2f} mm",
                "<= 100.0 × 100.0 mm",
                (base_lo, base_hi),
                f"超出 100×100mm 免费门槛（建议{'且'.join(shrink_parts)}至 100mm 内即可享 ¥0 免费券）。",
                blocks_free_coupon=True,
            )

    # 2. Layer Count & Material / Thickness / Solder Mask / Copper Weight / Finish
    if layer_count is None:
        _add_check(
            "FREE_LAYER_STACK",
            "层数与板材工艺 (2/4/6L FR-4 1.6mm)",
            "UNMEASURED",
            "未提供 PCB/Gerber",
            "2/4/6 层 FR-4, 1.6mm, 绿油/哑黑, 1oz",
            (0.0, 0.0),
            "提供 .eprj3 / .epro2 或 Gerber.zip 以核验层数与叠层。",
        )
    else:
        proc_issues: list[str] = []
        s_lo, s_hi = 0.0, 0.0
        blocks = False
        if eff_layers not in {1, 2, 4, 6}:
            proc_issues.append(f"{eff_layers}层板不在 2/4/6L 免费券范围")
            s_lo += 450.0
            s_hi += 950.0
            blocks = True
        if mat_norm != "FR-4":
            proc_issues.append(f"基材 {mat_norm} 非标准 FR-4")
            s_lo += 100.0
            s_hi += 300.0
            blocks = True
        if eff_layers == 6 and abs(board_thickness_mm - 1.6) > 0.05:
            proc_issues.append(f"6层免费券仅支持 1.6mm（当前 {board_thickness_mm:.1f}mm）")
            s_lo += 80.0
            s_hi += 180.0
            blocks = True
        elif board_thickness_mm < 0.79 or board_thickness_mm > 1.65:
            proc_issues.append(f"板厚 {board_thickness_mm:.1f}mm 超出常规免费档 (0.8~1.6mm)")
            s_lo += 50.0
            s_hi += 150.0
            blocks = True
        if eff_layers == 6 and mask_norm != "green":
            proc_issues.append(f"6层免费打样券仅支持绿油（当前 {mask_norm}，改绿油即可享免费券）")
            s_lo += 30.0
            s_hi += 80.0
            blocks = True
        elif mask_norm not in {"green", "matte_black"}:
            proc_issues.append(f"阻焊色 {mask_norm} 可能产生工艺加价/交期延长（推荐绿油/哑黑）")
            s_lo += 15.0
            s_hi += 40.0
        if copper_oz > 1.05:
            proc_issues.append(f"外层铜厚 {copper_oz:g}oz 触发厚铜加价（免费档为 1oz）")
            s_lo += 80.0
            s_hi += 220.0
            blocks = True
        if finish_norm == "ENIG" and eff_layers in {2, 4}:
            proc_issues.append("2L/4L 选沉金 (ENIG) 需额外收费（有铅/无铅喷锡免费，6L 免费券含沉金）")
            s_lo += 50.0
            s_hi += 120.0
            blocks = True

        measured_proc = f"{eff_layers}L / {mat_norm} / {board_thickness_mm:g}mm / {mask_norm} / {copper_oz:g}oz / {finish_norm}"
        if not proc_issues:
            tier_note = (
                "6L 免费券含沉金 (ENIG) 与免费盘中孔。"
                if eff_layers == 6
                else f"{eff_layers}L 常规工艺满足免费券条件。"
            )
            _add_check(
                "FREE_LAYER_STACK",
                "层数与板材工艺 (2/4/6L FR-4 1.6mm)",
                "PASS",
                measured_proc,
                "2/4/6L, FR-4, 1.6mm, 绿油/哑黑, 1oz",
                (0.0, 0.0),
                tier_note,
            )
        else:
            _add_check(
                "FREE_LAYER_STACK",
                "层数与板材工艺 (2/4/6L FR-4 1.6mm)",
                "FAIL" if blocks else "WARN",
                measured_proc,
                "2/4/6L, FR-4, 1.6mm, 绿油/哑黑, 1oz",
                (s_lo, s_hi),
                "；".join(proc_issues),
                blocks_free_coupon=blocks,
            )

    # 3. Blind / Buried Vias
    if eff_blind_buried:
        _add_check(
            "NO_BLIND_BURIED_VIAS",
            "盲埋孔工艺核验 (免费档禁止盲埋孔)",
            "FAIL",
            f"检出 {max(1, len(blind_buried_vias))} 处盲/埋/微孔",
            "0 盲埋孔 (全通孔 PTH)",
            (600.0, 1500.0),
            "盲埋孔触发高阶 HDI 加价且不可用免费券，建议改为标准通孔或升级 6L 通孔盘中孔方案。",
            blocks_free_coupon=True,
        )
    else:
        _add_check(
            "NO_BLIND_BURIED_VIAS",
            "盲埋孔工艺核验 (免费档禁止盲埋孔)",
            "PASS",
            "0 盲埋孔 (全通孔)",
            "0 盲埋孔 (全通孔 PTH)",
            (0.0, 0.0),
            "全通孔结构，无 HDI 盲埋孔加价。",
        )

    # 4. Via-in-Pad / VIPPO Rule (6L FREE vs 2L/4L PAID)
    if vip_signal_hits:
        pad_counts: dict[str, int] = {}
        for h in vip_signal_hits:
            pad_counts[h["pad"]] = pad_counts.get(h["pad"], 0) + 1
        sample_pads = ", ".join(
            f"{p}×{cnt}" if cnt > 1 else p
            for p, cnt in list(pad_counts.items())[:5]
        )
        if eff_layers >= 6 and (
            width_mm is None
            or (width_mm <= FREE_BOARD_LIMIT_MM + 0.05 and (height_mm or 0.0) <= FREE_BOARD_LIMIT_MM + 0.05)
        ):
            _add_check(
                "VIA_IN_PAD_RULE",
                "盘中孔 / 盘上孔 (VIPPO 免费规则)",
                "PASS",
                f"检出 {len(vip_signal_hits)} 处贴片焊盘盘中孔 ({eff_layers}L)",
                "6L+ 免费树脂塞孔+电镀填平; 2L/4L 需避开焊盘",
                (0.0, 0.0),
                "6层板享受嘉立创免费树脂塞孔盘中孔 (VIPPO)，无需额外付费。",
            )
        else:
            _add_check(
                "VIA_IN_PAD_RULE",
                "盘中孔 / 盘上孔 (VIPPO 免费规则)",
                "FAIL",
                f"{eff_layers}L 检出 {len(vip_signal_hits)} 处非散热贴片焊盘盘中孔 ({sample_pads})",
                "2L/4L 禁止非 EPAD 焊盘内打孔 (仅 6L+ 免费 VIPPO)",
                (150.0, 300.0),
                f"{eff_layers}L 树脂塞孔盘中孔需加价 ¥150~300 且不可用免费券：建议将过孔拉出焊盘，或将 <=100×100mm 4L 升级为 6L 免费沉金盘中孔券。",
                blocks_free_coupon=True,
            )
    elif vip_thermal_hits and eff_layers < 6:
        _add_check(
            "VIA_IN_PAD_RULE",
            "盘中孔 / 盘上孔 (VIPPO 免费规则)",
            "WARN",
            f"仅散热焊盘(EPAD)含 {len(vip_thermal_hits)} 颗过孔，其余贴片焊盘 0 处",
            "非 EPAD 焊盘 0 盘中孔 (EPAD 过孔注意防漏锡)",
            (0.0, 0.0),
            "散热焊盘过孔不强制树脂塞孔，但建议背面盖油或减小钢网开窗防回流漏锡。",
        )
    else:
        _add_check(
            "VIA_IN_PAD_RULE",
            "盘中孔 / 盘上孔 (VIPPO 免费规则)",
            "PASS",
            "0 处非散热贴片焊盘盘中孔",
            "2L/4L 无非 EPAD 盘中孔; 6L+ 免费 VIPPO",
            (0.0, 0.0),
            "无付费盘中孔加价风险。",
        )

    # 5. Min Trace Width & Spacing
    free_w_lim = 5.0 if eff_layers <= 2 else 3.5
    hard_w_lim = 4.0 if eff_layers <= 2 else 3.5
    if min_track_mil is None:
        _add_check(
            "MIN_TRACE_WIDTH_SPACING",
            "最小线宽 / 线距工艺阈值",
            "UNMEASURED",
            "无已布走线",
            f">= {free_w_lim:.1f} / {free_w_lim:.1f} mil ({eff_layers}L)",
            (0.0, 0.0),
            "当前文件不含已布铜线，布线完成后再复核最小线宽线距。",
        )
    else:
        sp_txt = f"{min_spacing_mil:.2f} mil" if min_spacing_mil is not None else "N/A"
        meas_txt = f"线宽 {min_track_mil:.2f} mil / 线距 {sp_txt}"
        w_fail = min_track_mil < hard_w_lim - 0.05
        s_fail = min_spacing_mil is not None and min_spacing_mil < hard_w_lim - 0.05
        w_warn = (not w_fail) and min_track_mil < free_w_lim - 0.05
        s_warn = (not s_fail) and min_spacing_mil is not None and min_spacing_mil < free_w_lim - 0.05
        if w_fail or s_fail:
            _add_check(
                "MIN_TRACE_WIDTH_SPACING",
                "最小线宽 / 线距工艺阈值",
                "FAIL",
                meas_txt,
                f">= {hard_w_lim:.1f} / {hard_w_lim:.1f} mil ({eff_layers}L 免费下限)",
                (80.0, 220.0),
                f"最小线宽/线距低于 {eff_layers}L 免费下限 {hard_w_lim:.1f} mil，将触发精密蚀刻加价；建议调宽走线并拉开间距至 >= {max(4.0, free_w_lim):.1f} mil。",
                blocks_free_coupon=True,
            )
        elif w_warn or s_warn:
            _add_check(
                "MIN_TRACE_WIDTH_SPACING",
                "最小线宽 / 线距工艺阈值",
                "WARN",
                meas_txt,
                f">= {free_w_lim:.1f} / {free_w_lim:.1f} mil ({eff_layers}L 稳妥免费)",
                (20.0, 60.0),
                f"2L 存在 {min_track_mil:.2f} mil (< 5 mil) 细线，部分免费券/喷锡工艺可能加收细线费；建议放宽至 >= 5.0 mil 或升 4L 免费券。",
            )
        else:
            _add_check(
                "MIN_TRACE_WIDTH_SPACING",
                "最小线宽 / 线距工艺阈值",
                "PASS",
                meas_txt,
                f">= {free_w_lim:.1f} / {free_w_lim:.1f} mil ({eff_layers}L)",
                (0.0, 0.0),
                "满足嘉立创免费打样线宽线距工艺裕量。",
            )

    # 6. Min Drill / Via Hole Threshold (>= 0.30 mm on 2L/4L, >= 0.20 mm on 6L)
    free_drill_mm = 0.20 if eff_layers >= 6 else 0.30
    free_od_mm = 0.35 if eff_layers >= 6 else 0.50
    if min_hole_drill_mm is None:
        _add_check(
            "MIN_DRILL_THRESHOLD",
            "最小过孔 / 钻孔加价阈值",
            "UNMEASURED",
            "无过孔或通孔数据",
            f">= {free_drill_mm:.2f} mm ({eff_layers}L 免费孔径)",
            (0.0, 0.0),
            "当前工程无钻孔数据，放孔完成后再核验最小钻孔。",
        )
    else:
        od_txt = f" / 过孔外径 {min_via_od_mm:.3f} mm" if min_via_od_mm is not None else ""
        meas_d = f"最小钻孔 {min_hole_drill_mm:.3f} mm{od_txt}"
        if min_hole_drill_mm < 0.195:
            _add_check(
                "MIN_DRILL_THRESHOLD",
                "最小过孔 / 钻孔加价阈值",
                "FAIL",
                meas_d,
                f">= {free_drill_mm:.2f} mm (全层 0.15mm 均收费)",
                (150.0, 350.0),
                f"检出 < 0.20mm 超小微孔 ({min_hole_drill_mm:.3f}mm)，将触发高额小孔钻咀加价；请放大过孔至 >= {free_drill_mm:.2f}mm。",
                blocks_free_coupon=True,
            )
        elif min_hole_drill_mm < free_drill_mm - 0.005:
            hint_6l = "（或 <=100×100mm 4L 改用 6L 免费券，6L 支持 0.20mm 免费过孔）" if eff_layers == 4 else ""
            _add_check(
                "MIN_DRILL_THRESHOLD",
                "最小过孔 / 钻孔加价阈值",
                "FAIL",
                meas_d,
                f">= {free_drill_mm:.2f} mm ({eff_layers}L 免费门槛)",
                (40.0, 120.0),
                f"{eff_layers}L 检出 < 0.30mm 过孔 ({min_hole_drill_mm:.3f}mm)，触发小过孔加价；建议统一改为 0.30/0.60mm (12/24 mil){hint_6l}。",
                blocks_free_coupon=True,
            )
        elif min_via_od_mm is not None and min_via_od_mm < free_od_mm - 0.01:
            _add_check(
                "MIN_DRILL_THRESHOLD",
                "最小过孔 / 钻孔加价阈值",
                "WARN",
                meas_d,
                f"孔径 >= {free_drill_mm:.2f} mm, 外径 >= {free_od_mm:.2f} mm",
                (20.0, 60.0),
                f"过孔焊环外径 {min_via_od_mm:.3f}mm 偏紧，建议外径 >= {max(free_od_mm, min_hole_drill_mm + 0.25):.2f}mm 以免良率/工艺加价。",
            )
        else:
            _add_check(
                "MIN_DRILL_THRESHOLD",
                "最小过孔 / 钻孔加价阈值",
                "PASS",
                meas_d,
                f">= {free_drill_mm:.2f} mm ({eff_layers}L)",
                (0.0, 0.0),
                "满足嘉立创免费钻孔规格（推荐常规 2L/4L 0.30/0.60mm，6L 0.20/0.35mm）。",
            )

    # 7. Specialty Surcharge Triggers (Slots, Castellated Half-Holes, Gold Fingers)
    spec_msgs: list[str] = []
    spec_lo, spec_hi = 0.0, 0.0
    spec_blocks = False
    if eff_castellated:
        spec_msgs.append(f"半孔/邮票孔 ({max(1, len(castellated_hits))} 处，加价 ¥150~250 且不可用免费券)")
        spec_lo += 150.0
        spec_hi += 250.0
        spec_blocks = True
    if eff_gold_fingers:
        spec_msgs.append("金手指/斜边工艺 (加价 ¥100~300 且不可用免费券)")
        spec_lo += 100.0
        spec_hi += 300.0
        spec_blocks = True
    plated_slots = [s for s in slot_triggers if s.get("plated")]
    micro_plated_slots = [s for s in plated_slots if float(s.get("min_width_mm") or 9.9) < 0.495]
    micro_npth_slots = [
        s for s in slot_triggers if (not s.get("plated")) and float(s.get("min_width_mm") or 9.9) < 0.795
    ]
    if micro_plated_slots or micro_npth_slots:
        micro_cnt = len(micro_plated_slots) + len(micro_npth_slots)
        spec_msgs.append(f"超窄槽孔 (金属化<0.50mm/非金属化<0.80mm, {micro_cnt} 处，加价 ¥30~80)")
        spec_lo += 30.0
        spec_hi += 80.0
    elif len(plated_slots) > 16:
        spec_msgs.append(f"金属化槽孔较多 ({len(plated_slots)} 处，注意核对槽孔加工费)")
        spec_lo += 15.0
        spec_hi += 45.0

    if spec_msgs:
        _add_check(
            "SPECIALTY_TRIGGERS",
            "异形加价项 (槽孔 / 半孔 / 金手指)",
            "FAIL" if spec_blocks else "WARN",
            "；".join(spec_msgs),
            "无半孔、无金手指、金属化槽孔 >= 0.50mm / 非金属化 >= 0.80mm",
            (spec_lo, spec_hi),
            "半孔与金手指会直接令免费打样券失效；若非模块必选，建议改为内缩排针或标准连接器。",
            blocks_free_coupon=spec_blocks,
        )
    else:
        slot_info = f"含 {len(slot_triggers)} 处常规槽孔" if slot_triggers else "0 特殊加价特征"
        _add_check(
            "SPECIALTY_TRIGGERS",
            "异形加价项 (槽孔 / 半孔 / 金手指)",
            "PASS",
            slot_info,
            "无半孔、无金手指、金属化槽孔 >= 0.50mm / 非金属化 >= 0.80mm",
            (0.0, 0.0),
            "未触发半孔、金手指或超窄槽孔额外费用。",
        )

    has_geometry_measured = width_mm is not None and layer_count is not None
    free_eligible = bool(has_geometry_measured and not free_coupon_blockers)
    if not has_geometry_measured:
        free_verdict = "UNMEASURED"
        free_tier = "UNMEASURED (缺少板框/层数)"
    elif free_eligible:
        free_verdict = "PASS"
        if eff_layers == 6:
            if free_size_tier == "6l_le_50x50mm":
                free_tier = "6L 沉金盘中孔免费券 (<=50×50mm 双区黄金档: 国内5片¥0 / 海外$2特惠)"
            else:
                free_tier = "6L 国内沉金盘中孔免费券 (<=100×100mm 5片¥0; 超海外50×50mm $2特惠档)"
        elif eff_layers == 4:
            free_tier = "4L 免费打样券 (<=100×100mm, 5片 ¥0)"
        else:
            free_tier = f"{eff_layers}L 免费打样券 (<=100×100mm, 5片 ¥0)"
    else:
        free_verdict = "FAIL"
        free_tier = f"不满足免费券 ({', '.join(free_coupon_blockers)})"

    pcb_est_min = 0.0 if free_eligible else round(max(pcb_surcharge_min, 20.0 if has_geometry_measured else 0.0), 2)
    pcb_est_max = 0.0 if free_eligible else round(max(pcb_surcharge_max, 50.0 if has_geometry_measured else 0.0), 2)
    if free_eligible and pcb_surcharge_max > 0.0:
        pcb_est_min = round(pcb_surcharge_min, 2)
        pcb_est_max = round(pcb_surcharge_max, 2)

    return {
        "board_width_mm": width_mm,
        "board_height_mm": height_mm,
        "board_area_cm2": round((width_mm * height_mm) / 100.0, 2) if (width_mm and height_mm) else None,
        "outline_source": outline_source,
        "layer_count": layer_count,
        "material": mat_norm,
        "board_thickness_mm": board_thickness_mm,
        "solder_mask_color": mask_norm,
        "surface_finish": finish_norm,
        "copper_oz": copper_oz,
        "min_track_width_mil": min_track_mil,
        "min_track_width_mm": round(min_track_mil * MIL_TO_MM, 3) if min_track_mil is not None else None,
        "min_trace_spacing_mil": min_spacing_mil,
        "min_trace_spacing_mm": round(min_spacing_mil * MIL_TO_MM, 3) if min_spacing_mil is not None else None,
        "min_via_drill_mm": round(min_via_drill_mm, 3) if min_via_drill_mm is not None else None,
        "min_via_od_mm": round(min_via_od_mm, 3) if min_via_od_mm is not None else None,
        "min_hole_drill_mm": round(min_hole_drill_mm, 3) if min_hole_drill_mm is not None else None,
        "min_annular_ring_mm": round(min_annular_ring_mm, 3) if min_annular_ring_mm is not None else None,
        "blind_buried_count": len(blind_buried_vias),
        "vip_signal_count": len(vip_signal_hits),
        "vip_thermal_count": len(vip_thermal_hits),
        "slot_count": len(slot_triggers),
        "castellated_detected": eff_castellated,
        "gold_fingers_detected": eff_gold_fingers,
        "free_coupon_eligible": free_eligible,
        "free_coupon_verdict": free_verdict,
        "free_coupon_tier": free_tier,
        "free_coupon_size_tier": free_size_tier,
        "free_coupon_blockers": free_coupon_blockers,
        "estimated_pcb_fab_cny_range": [pcb_est_min, pcb_est_max],
        "checks": checks,
    }


def _extract_bom_and_sides(
    pcb: ParsedPcb | None,
    enet: dict[str, Any] | None,
    bom_rows: list[dict[str, Any]] | None,
    cpl_rows: list[dict[str, Any]] | None,
    *,
    extended_fee_cny: float = DEFAULT_EXTENDED_FEE_CNY,
    layer_count: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build SMT Basic/Extended/Hand-Solder classification, swap hints, defragmentation & side analysis."""
    basic_map, by_kind_pkg = _load_merged_basic_catalog()

    # Build per-designator physical side, TH/SMD & optional CPL footprint map
    ref_side: dict[str, int] = {}
    ref_is_tht: dict[str, bool] = {}
    ref_cpl_fp: dict[str, str] = {}
    ref_cpl_is_smd: dict[str, bool] = {}
    excluded_dnp = 0
    excluded_mech = 0

    if pcb is not None:
        for des, comp in pcb.components.items():
            if not comp.add_into_bom or _is_dnp_entry(value=comp.value, mpn=comp.mpn):
                continue
            if _is_non_bom_mechanical(
                des,
                footprint=comp.footprint_name,
                mpn=comp.mpn,
                value=comp.value,
                pad_count=len(comp.pads),
                lcsc=comp.lcsc,
            ):
                continue
            ref_side[des] = int(comp.layer_id)
            if comp.pads:
                th_pads = sum(1 for p in comp.pads if p.hole_d > 0.1 or p.layer_id == 12)
                smd_pads = len(comp.pads) - th_pads
                ref_is_tht[des] = th_pads > 0 and smd_pads == 0
    if cpl_rows:
        for row in cpl_rows:
            des = str(row.get("designator") or "").strip()
            fp_c = str(row.get("footprint") or "").strip()
            if des and not _is_non_bom_mechanical(des, footprint=fp_c):
                ref_side[des] = int(row.get("layer_id") or 1)
                if fp_c:
                    ref_cpl_fp[des] = fp_c
                if row.get("is_smd") is not None:
                    ref_cpl_is_smd[des] = bool(row["is_smd"])

    # Collect raw BOM rows from explicit BOM.csv -> enet -> pcb.components
    raw_items: list[dict[str, Any]] = []
    bom_source = "none"
    if bom_rows is not None:
        bom_source = "bom_csv"
        for r in bom_rows:
            mpn = str(r.get("mpn") or "").strip()
            val_raw = str(r.get("value") or "").strip()
            fp = str(r.get("footprint") or "").strip()
            lcsc = str(r.get("lcsc") or "").strip().upper()
            if _is_dnp_entry(value=val_raw, mpn=mpn):
                excluded_dnp += max(1, int(r.get("qty") or len(r.get("designators") or []) or 1))
                continue
            raw_des = [str(x).strip() for x in (r.get("designators") or []) if str(x).strip()]
            kept_des = [
                x for x in raw_des
                if not _is_non_bom_mechanical(x, footprint=fp, mpn=mpn, value=val_raw, lcsc=lcsc)
            ]
            if raw_des and not kept_des:
                excluded_mech += len(raw_des)
                continue
            if not raw_des and _is_non_bom_mechanical("", footprint=fp, mpn=mpn, value=val_raw, lcsc=lcsc):
                excluded_mech += max(1, int(r.get("qty") or 1))
                continue
            excluded_mech += max(0, len(raw_des) - len(kept_des))
            eff_qty = len(kept_des) if (raw_des and len(kept_des) < len(raw_des)) else int(r.get("qty") or len(kept_des) or 1)
            raw_items.append(
                {
                    "designators": kept_des,
                    "qty": max(1, eff_qty),
                    "lcsc": lcsc,
                    "mpn": mpn,
                    "value": _clean_placeholder_value(val_raw, mpn),
                    "footprint": fp,
                }
            )
    elif enet is not None and (enet.get("components") or {}):
        bom_source = "enet"
        for _cid, comp in (enet.get("components") or {}).items():
            props = comp.get("props") or {}
            des = str(props.get("Designator") or "").strip()
            fp = str(props.get("FootprintName") or "").strip()
            mpn = str(props.get("Manufacturer Part") or "").strip()
            val_raw = str(props.get("Value") or "").strip()
            comment = str(props.get("Comment") or "").strip()
            lcsc = str(props.get("Supplier Part") or "").strip().upper()
            if not des or _is_non_bom_mechanical(des, footprint=fp, mpn=mpn, value=val_raw, lcsc=lcsc):
                excluded_mech += 1
                continue
            if _is_dnp_entry(
                dnp_flag=str(props.get("DNP") or props.get("Do Not Populate") or ""),
                fitted_flag=str(props.get("Add into BOM") or "yes"),
                value=val_raw,
                comment=comment,
                mpn=mpn,
            ):
                excluded_dnp += 1
                continue
            raw_items.append(
                {
                    "designators": [des],
                    "qty": 1,
                    "lcsc": lcsc,
                    "mpn": mpn,
                    "value": _clean_placeholder_value(val_raw, mpn),
                    "footprint": fp,
                }
            )
    elif pcb is not None:
        bom_source = "pcb"
        for des, comp in sorted(pcb.components.items()):
            if _is_non_bom_mechanical(
                des,
                footprint=comp.footprint_name,
                mpn=comp.mpn,
                value=comp.value,
                pad_count=len(comp.pads),
                lcsc=comp.lcsc,
            ):
                excluded_mech += 1
                continue
            if not comp.add_into_bom or _is_dnp_entry(value=comp.value, mpn=comp.mpn):
                excluded_dnp += 1
                continue
            raw_items.append(
                {
                    "designators": [des],
                    "qty": 1,
                    "lcsc": (comp.lcsc or "").strip().upper(),
                    "mpn": (comp.mpn or "").strip(),
                    "value": _clean_placeholder_value(comp.value or "", comp.mpn or ""),
                    "footprint": (comp.footprint_name or "").strip(),
                }
            )

    # Group BOM items by unique SKU (`lcsc` if present, else `(mpn, value, footprint)`)
    grouped: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        lcsc = item["lcsc"]
        mpn = item["mpn"]
        val = item["value"]
        fp = item["footprint"]
        if not fp and item["designators"]:
            if pcb is not None:
                c0 = pcb.components.get(item["designators"][0])
                if c0:
                    fp = c0.footprint_name
                    if not lcsc:
                        lcsc = (c0.lcsc or "").strip().upper()
                    if not val:
                        val = _clean_placeholder_value(c0.value or "", c0.mpn or "")
                    if not mpn:
                        mpn = c0.mpn
            if not fp:
                for d0 in item["designators"]:
                    if d0 in ref_cpl_fp:
                        fp = ref_cpl_fp[d0]
                        break
        gkey = lcsc if lcsc else f"NOLCSC:{mpn}|{val}|{fp}"
        ent = grouped.setdefault(
            gkey,
            {
                "sku_key": gkey,
                "lcsc": lcsc,
                "mpn": mpn,
                "value": val,
                "footprint": fp,
                "qty": 0,
                "designators": [],
            },
        )
        if not ent["footprint"] and fp:
            ent["footprint"] = fp
        if not ent["value"] and val:
            ent["value"] = val
        if not ent["mpn"] and mpn:
            ent["mpn"] = mpn
        ent["qty"] += item["qty"]
        ent["designators"].extend(item["designators"])

    bom_lines: list[dict[str, Any]] = []
    basic_swaps: list[dict[str, Any]] = []
    hand_solder_items: list[dict[str, Any]] = []
    special_smt_items: list[dict[str, Any]] = []
    counts = {"basic": 0, "extended": 0, "hand_solder": 0, "missing_lcsc": 0}

    # For defragmentation tracking: key = (kind, canonical_val_bucket)
    defrag_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for _gkey, grp in sorted(grouped.items(), key=lambda kv: (-kv[1]["qty"], kv[0])):
        des_list = sorted(set(grp["designators"]))
        ref0 = des_list[0] if des_list else ""
        kind = _extract_ref_kind(ref0)
        lcsc = grp["lcsc"]
        fp = grp["footprint"]
        pkg = _normalize_pkg(fp)
        hint_str = f"{fp} {grp['mpn']} {grp['value']}"

        # Determine THT / hand-solder vs Special SMT:
        # 1) Authoritative PCB pad geometry wins whenever available;
        # 2) Else explicit SMD markers in footprint/MPN override hybrid-connector CPL `SMD=No`
        #    (e.g. USB-C `USB-C_SMD-TYPE-C-31-M-12_1` has 12 SMD pins + 4 TH shield legs, exported `SMD=No` by EasyEDA Pro);
        # 3) Else CPL `SMD` flag wins when available;
        # 4) Else fallback to THT footprint regex (never guessing THT on footprint-less `J*` rows).
        pcb_tht_votes = [ref_is_tht[d] for d in des_list if d in ref_is_tht]
        cpl_smd_votes = [ref_cpl_is_smd[d] for d in des_list if d in ref_cpl_is_smd]
        explicit_smd = bool(_EXPLICIT_SMD_RE.search(hint_str))
        if pcb_tht_votes:
            is_tht = all(pcb_tht_votes)
        elif explicit_smd:
            is_tht = False
        elif cpl_smd_votes:
            is_tht = all(not v for v in cpl_smd_votes)
        else:
            is_tht = bool(_THT_FOOTPRINT_RE.search(hint_str)) or (
                bool(fp)
                and ref0.upper().startswith(("J", "CN", "TB", "RLY"))
                and not any(k in fp.upper() for k in ("SMD", "SMT", "TYPE-C", "USB", "FPC", "FFC"))
            )
        is_special_smt = (not is_tht) and bool(_SPECIAL_SMT_RE.search(hint_str))

        if is_tht:
            tier = "hand_solder"
            counts["hand_solder"] += 1
            feeder_fee = 0.0
            hand_solder_items.append(
                {
                    "designators": des_list,
                    "qty": grp["qty"],
                    "lcsc": lcsc or "-",
                    "mpn": grp["mpn"] or grp["value"] or "-",
                    "footprint": fp or "-",
                    "advice": "插件/手焊件建议打样时选择不贴装自行手焊，可省插件开机费约 ¥15~30。",
                }
            )
        elif not lcsc:
            tier = "missing_lcsc"
            counts["missing_lcsc"] += 1
            feeder_fee = extended_fee_cny  # conservative worst-case if assigned to extended
        elif lcsc in basic_map:
            tier = "basic"
            counts["basic"] += 1
            feeder_fee = 0.0
        else:
            tier = "extended"
            counts["extended"] += 1
            feeder_fee = extended_fee_cny

        if is_special_smt:
            special_smt_items.append(
                {
                    "designators": des_list,
                    "qty": grp["qty"],
                    "lcsc": lcsc or "-",
                    "footprint": fp or pkg,
                    "note": "含 0201/BGA/LGA/超细间距封装，需走标准型 SMT 或增加 X-Ray 检测费。",
                }
            )

        # Parse engineering value for passive matching & defragmentation
        parsed_val: float | None = None
        if kind in {"R", "C"}:
            parsed_val = parse_eng_value(grp["value"] or grp["mpn"], expected_kind=kind)

        # Guard against recommending an X7R/X5R Basic cap for a precision C0G/NP0 cap
        needs_c0g = (kind == "C") and _is_c0g_dielectric(f"{grp['value']} {grp['mpn']}")
        cap_voltage_v: float | None = None
        if kind == "C":
            cap_voltage_v = _extract_cap_voltage_v(
                f"{grp['value']} {grp['mpn']} {(basic_map.get(lcsc) or {}).get('label', '')}"
            )

        # Deterministic 1:1 Basic Library swap candidate
        swap_cand: dict[str, Any] | None = None
        if tier in {"extended", "missing_lcsc"}:
            if kind in {"R", "C"} and pkg and parsed_val is not None:
                for b_code, b_val, b_lbl in by_kind_pkg.get((kind, pkg), ()):
                    if needs_c0g and not _is_c0g_dielectric(b_lbl):
                        continue
                    if (b_val == 0.0 and parsed_val == 0.0) or (
                        b_val > 0.0 and parsed_val > 0.0 and abs(parsed_val - b_val) / b_val <= 0.005
                    ):
                        swap_cand = {
                            "suggested_basic_lcsc": b_code,
                            "suggested_label": b_lbl,
                            "saves_cny": extended_fee_cny if tier == "extended" else 0.0,
                        }
                        break
            else:
                search_str = f"{grp['mpn']} {grp['value']}"
                for pat, b_code, b_lbl in _ACTIVE_BASIC_MPN_HINTS:
                    if pat.search(search_str):
                        swap_cand = {
                            "suggested_basic_lcsc": b_code,
                            "suggested_label": b_lbl,
                            "saves_cny": extended_fee_cny if tier == "extended" else 0.0,
                        }
                        break

        line_obj: dict[str, Any] = {
            "sku_key": grp["sku_key"],
            "lcsc": lcsc,
            "tier": tier,
            "kind": kind,
            "qty": grp["qty"],
            "value": grp["value"],
            "mpn": grp["mpn"],
            "footprint": fp,
            "package": pkg,
            "designators": des_list,
            "feeder_fee_cny": feeder_fee,
            "is_tht": is_tht,
            "is_special_smt": is_special_smt,
        }
        if swap_cand is not None:
            line_obj["basic_alternative"] = swap_cand
            basic_swaps.append(
                {
                    "sku_key": grp["sku_key"],
                    "current_lcsc": lcsc or "(缺失)",
                    "designators": des_list,
                    "value": grp["value"] or grp["mpn"],
                    "package": pkg or fp,
                    "suggested_basic_lcsc": swap_cand["suggested_basic_lcsc"],
                    "suggested_label": swap_cand["suggested_label"],
                    "saves_cny": swap_cand["saves_cny"],
                }
            )
        bom_lines.append(line_obj)

        # Register passives into defragmentation buckets by exact normalized engineering value
        if kind in {"R", "C"} and parsed_val is not None and not is_tht:
            line_obj["_cap_v"] = cap_voltage_v
            line_obj["_c0g"] = needs_c0g
            val_bucket = f"{parsed_val:.3e}"
            defrag_buckets.setdefault((kind, val_bucket), []).append(line_obj)

    # BOM Defragmentation analysis (same value across multiple LCSC codes or multiple packages)
    # Safeguard: never merge incompatible explicit capacitor voltage tiers (e.g. 50V 1206 -> 10V 0603)
    # or precision C0G/NP0 dielectric into X5R/X7R.
    defragmentations: list[dict[str, Any]] = []
    for (kind, _vb), raw_bucket_items in sorted(defrag_buckets.items()):
        if len(raw_bucket_items) < 2:
            continue
        sub_groups: list[list[dict[str, Any]]]
        if kind == "C":
            # Split explicitly tagged C0G vs non-C0G first, then split incompatible high-voltage (>=25V) vs low-voltage (<=16V)
            diel_groups: dict[str, list[dict[str, Any]]] = {}
            for it in raw_bucket_items:
                dkey = "C0G" if it.get("_c0g") else "MLCC"
                diel_groups.setdefault(dkey, []).append(it)
            sub_groups = []
            for d_items in diel_groups.values():
                known_vs = [float(it["_cap_v"]) for it in d_items if it.get("_cap_v") is not None]
                if len(known_vs) >= 2 and (max(known_vs) / max(1.0, min(known_vs))) >= 2.0:
                    tier_buckets: dict[str, list[dict[str, Any]]] = {}
                    for it in d_items:
                        cv = it.get("_cap_v")
                        if cv is None:
                            tkey = "LV"
                        elif float(cv) >= 200.0:
                            tkey = "ISO_HV"
                        elif float(cv) >= 50.0:
                            tkey = "HV50"
                        elif float(cv) >= 25.0:
                            tkey = "MV25"
                        else:
                            tkey = "LV"
                        tier_buckets.setdefault(tkey, []).append(it)
                    for bucket in tier_buckets.values():
                        if len(bucket) >= 2:
                            sub_groups.append(bucket)
                else:
                    sub_groups.append(d_items)
        else:
            sub_groups = [raw_bucket_items]

        for items in sub_groups:
            if len(items) < 2:
                continue
            pkgs = sorted({it["package"] or it["footprint"] or "UNKNOWN" for it in items})
            # Pick best target SKU to unify into: Basic first, higher voltage safety for caps, then highest qty
            ranked = sorted(
                items,
                key=lambda x: (
                    0 if x["tier"] == "basic" else 1,
                    -(float(x.get("_cap_v") or 0.0)) if kind == "C" else 0.0,
                    -x["qty"],
                    x["lcsc"],
                ),
            )
            target = ranked[0]
            redundant = ranked[1:]
            redundant_extended = [r for r in redundant if r["tier"] == "extended"]
            frag_kind = "MULTI_PKG_SAME_VALUE" if len(pkgs) > 1 else "DUPLICATE_SKU_SAME_PKG"
            savings = round(len(redundant_extended) * extended_fee_cny, 2)
            has_0201_upsize = "0201" in pkgs and (target["package"] or "") != "0201"
            upsize_note = "（注意：含 0201 封装放大迁移，需确认高密区布板空间）" if has_0201_upsize else ""
            fee_note = (
                f"可减少 {len(items) - 1} 盘物料并立省换料费 ¥{savings:.0f}。"
                if savings > 0
                else f"均为基础库（不产生额外换料费），合并后可减少 {len(items) - 1} 盘物料简化采购与备料。"
            )
            defragmentations.append(
                {
                    "kind": frag_kind,
                    "component_kind": kind,
                    "value": target["value"] or target["mpn"],
                    "packages_found": pkgs,
                    "sku_count": len(items),
                    "recommended_target": {
                        "lcsc": target["lcsc"] or "(待选基础库)",
                        "package": target["package"] or target["footprint"],
                        "tier": target["tier"],
                        "qty": target["qty"],
                    },
                    "redundant_skus": [
                        {
                            "sku_key": r["sku_key"],
                            "lcsc": r["lcsc"] or "(缺失)",
                            "package": r["package"] or r["footprint"],
                            "tier": r["tier"],
                            "designators": r["designators"],
                        }
                        for r in redundant
                    ],
                    "eliminates_extended_skus": len(redundant_extended),
                    "saves_cny": savings,
                    "advice": (
                        f"同阻容值 {target['value'] or target['mpn']} 拆成了 {len(items)} 种物料"
                        f"（封装 {', '.join(pkgs)}），统一合并至 {target['lcsc'] or target['package']} "
                        f"{fee_note}{upsize_note}"
                    ),
                }
            )

    # Strip internal scratch keys from emitted BOM lines
    for ln in bom_lines:
        ln.pop("_cap_v", None)
        ln.pop("_c0g", None)

    # Assembly side analysis (Single-sided vs Double-sided SMT, respecting 6L / 0201 / BGA / LGA Standard SMT floor)
    top_smt_refs: list[str] = []
    bot_smt_refs: list[str] = []
    top_skus: set[str] = set()
    bot_skus: set[str] = set()
    for ln in bom_lines:
        if ln["is_tht"]:
            continue
        for des in ln["designators"]:
            side = ref_side.get(des)
            if side == 1:
                top_smt_refs.append(des)
                top_skus.add(ln["sku_key"])
            elif side == 2:
                bot_smt_refs.append(des)
                bot_skus.add(ln["sku_key"])

    eff_layers = layer_count if layer_count is not None else 2
    std_reasons: list[str] = []
    if eff_layers >= 6:
        std_reasons.append(f"{eff_layers}层板")
    if special_smt_items:
        std_reasons.append("0201/BGA/LGA 精密封装")
    requires_standard_smt = bool(std_reasons)

    if top_smt_refs and bot_smt_refs:
        smt_sides = "double_sided"
        minority_side = "Bottom" if len(bot_smt_refs) <= len(top_smt_refs) else "Top"
        minority_refs = sorted(bot_smt_refs if minority_side == "Bottom" else top_smt_refs)
        smt_process_tier = "standard_double_sided"
        if requires_standard_smt:
            smt_base_range = [170.0, 280.0]
            double_side_extra = [60.0, 100.0]
            reason_txt = "与".join(std_reasons)
            side_advice = (
                f"检测到双面贴片（Top {len(top_smt_refs)} 颗 / Bottom {len(bot_smt_refs)} 颗），"
                f"因含{reason_txt}无论单双面均需走标准型 SMT；将 {minority_side} 面的 {len(minority_refs)} 颗器件"
                f"（{', '.join(minority_refs[:8])}）迁回主面可省去第二张钢网与二次回流换面费约 ¥60~100。"
            )
        else:
            smt_base_range = [150.0, 260.0]
            double_side_extra = [100.0, 180.0]
            side_advice = (
                f"检测到双面贴片（Top {len(top_smt_refs)} 颗 / Bottom {len(bot_smt_refs)} 颗），"
                f"将被迫升级标准型 SMT 并增加双面钢网与换面费约 ¥100~180；"
                f"将 {minority_side} 面的 {len(minority_refs)} 颗器件（{', '.join(minority_refs[:8])}）"
                "迁回主面即可降级为单面经济型 SMT。"
            )
    elif top_smt_refs:
        smt_sides = "single_sided_top"
        minority_side = None
        minority_refs = []
        double_side_extra = [0.0, 0.0]
        if requires_standard_smt:
            smt_process_tier = "standard_single_sided"
            smt_base_range = [110.0, 180.0]
            side_advice = f"单面 Top 贴片（{len(top_smt_refs)} 颗 SMT），因含{'与'.join(std_reasons)}需走标准型单面 SMT。"
        else:
            smt_process_tier = "economic_single_sided"
            smt_base_range = [50.0, 80.0]
            side_advice = f"单面 Top 贴片（{len(top_smt_refs)} 颗 SMT），支持嘉立创经济型单面 SMT 低成本贴装。"
    elif bot_smt_refs:
        smt_sides = "single_sided_bottom"
        minority_side = None
        minority_refs = []
        double_side_extra = [0.0, 0.0]
        if requires_standard_smt:
            smt_process_tier = "standard_single_sided"
            smt_base_range = [110.0, 180.0]
            side_advice = f"单面 Bottom 贴片（{len(bot_smt_refs)} 颗 SMT），因含{'与'.join(std_reasons)}需走标准型单面 SMT。"
        else:
            smt_process_tier = "economic_single_sided"
            smt_base_range = [50.0, 80.0]
            side_advice = f"单面 Bottom 贴片（{len(bot_smt_refs)} 颗 SMT），支持嘉立创经济型单面 SMT 低成本贴装。"
    else:
        smt_sides = "unknown"
        minority_side = None
        minority_refs = []
        double_side_extra = [0.0, 0.0]
        if requires_standard_smt and bom_lines:
            smt_process_tier = "standard_single_sided"
            smt_base_range = [110.0, 180.0]
            side_advice = f"未提供 PCB/CPL 坐标面信息，因含{'与'.join(std_reasons)}暂按单面标准型 SMT 估算。"
        else:
            smt_process_tier = "economic_single_sided" if bom_lines else "none"
            smt_base_range = [50.0, 80.0] if bom_lines else [0.0, 0.0]
            side_advice = "未提供 PCB/CPL 坐标面信息，暂按单面经济型 SMT 估算；补充 CPL.csv 或 .eprj3 可核验双面贴片。"

    extended_fee_total = round(counts["extended"] * extended_fee_cny, 2)

    smt_block = {
        "bom_source": bom_source,
        "extended_fee_per_sku_cny": extended_fee_cny,
        "unique_skus": len(bom_lines),
        "total_placements": sum(x["qty"] for x in bom_lines),
        "basic_lines": counts["basic"],
        "extended_lines": counts["extended"],
        "hand_solder_lines": counts["hand_solder"],
        "missing_lcsc_lines": counts["missing_lcsc"],
        "special_smt_lines": len(special_smt_items),
        "excluded_dnp_count": excluded_dnp,
        "excluded_mechanical_count": excluded_mech,
        "estimated_extended_feeder_fee_cny": extended_fee_total,
        "basic_swap_candidates": basic_swaps,
        "bom_defragmentations": defragmentations,
        "hand_solder_items": hand_solder_items,
        "special_smt_items": special_smt_items,
        "bom_lines": bom_lines,
    }
    assembly_block = {
        "smt_sides": smt_sides,
        "smt_process_tier": smt_process_tier,
        "requires_standard_smt": requires_standard_smt,
        "is_double_sided": smt_sides == "double_sided",
        "top_smt_count": len(top_smt_refs),
        "bottom_smt_count": len(bot_smt_refs),
        "top_unique_skus": len(top_skus),
        "bottom_unique_skus": len(bot_skus),
        "minority_side": minority_side,
        "minority_side_refs": minority_refs,
        "estimated_smt_assembly_base_cny_range": smt_base_range,
        "double_sided_extra_cny_range": double_side_extra,
        "advice": side_advice,
    }
    return smt_block, assembly_block


def _build_savings_plan_and_totals(
    pcb_info: dict[str, Any],
    smt_info: dict[str, Any],
    asm_info: dict[str, Any],
    *,
    qty: int = 5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build a non-overlapping, priority-ranked cost-reduction checklist and RMB totals."""
    actions: list[dict[str, Any]] = []
    claimed_extended_skus: set[str] = set()
    ext_fee = float(smt_info["extended_fee_per_sku_cny"])

    # 1. Free-coupon PCB blockers (P0)
    for chk in pcb_info["checks"]:
        if chk["status"] == "FAIL":
            lo, hi = chk["surcharge_cny_range"]
            if hi > 0:
                actions.append(
                    {
                        "id": f"PCB_{chk['code']}",
                        "priority": "P0",
                        "category": "pcb_free_coupon",
                        "title": f"消除 PCB 加价红线：{chk['name']}",
                        "affected_items": [chk["measured"]],
                        "estimated_saving_cny_min": lo,
                        "estimated_saving_cny_max": hi,
                        "action": chk["advice"],
                    }
                )

    # 2. Double-sided -> Single-sided SMT consolidation (P0)
    if asm_info["is_double_sided"]:
        d_lo, d_hi = asm_info["double_sided_extra_cny_range"]
        target_smt_lbl = "单面标准型 SMT（省二面钢网/回流）" if asm_info.get("requires_standard_smt") else "单面经济型 SMT"
        actions.append(
            {
                "id": "SMT_SINGLE_SIDE",
                "priority": "P0",
                "category": "smt_single_side",
                "title": f"双面贴片收敛为{target_smt_lbl}（迁移 {asm_info['minority_side']} 面 {len(asm_info['minority_side_refs'])} 颗）",
                "affected_items": asm_info["minority_side_refs"][:12],
                "estimated_saving_cny_min": d_lo,
                "estimated_saving_cny_max": d_hi,
                "action": asm_info["advice"],
            }
        )

    # 3. 1:1 Basic Library replacements (P1)
    swappable_ext = [s for s in smt_info["basic_swap_candidates"] if s["saves_cny"] > 0]
    for sw in swappable_ext:
        claimed_extended_skus.add(sw["sku_key"])
    if swappable_ext:
        swap_save = round(len(swappable_ext) * ext_fee, 2)
        actions.append(
            {
                "id": "SMT_BASIC_SWAPS",
                "priority": "P1",
                "category": "smt_basic_swap",
                "title": f"替换 {len(swappable_ext)} 种扩展库阻容/常用料为基础库（¥{ext_fee:g}/种 -> ¥0）",
                "affected_items": [f"{s['current_lcsc']}->{s['suggested_basic_lcsc']}({','.join(s['designators'][:3])})" for s in swappable_ext],
                "estimated_saving_cny_min": swap_save,
                "estimated_saving_cny_max": swap_save,
                "action": "按下方「基础库 1:1 替代清单」直接替换 LCSC 料号，零电路改动即免换料费。",
            }
        )

    # 4. BOM Defragmentation (only count additional extended SKUs NOT already claimed by basic swaps!)
    extra_defrag_skus = 0
    defrag_labels: list[str] = []
    for df in smt_info["bom_defragmentations"]:
        defrag_labels.append(f"{df['value']}({'/'.join(df['packages_found'])})")
        for r in df["redundant_skus"]:
            if r["tier"] == "extended" and r["sku_key"] not in claimed_extended_skus:
                claimed_extended_skus.add(r["sku_key"])
                extra_defrag_skus += 1
    if smt_info["bom_defragmentations"]:
        defrag_save = round(extra_defrag_skus * ext_fee, 2)
        actions.append(
            {
                "id": "BOM_DEFRAGMENT",
                "priority": "P1" if defrag_save > 0 else "P2",
                "category": "bom_defragment",
                "title": f"合并 {len(smt_info['bom_defragmentations'])} 组同值碎片物料（去重省料盘）",
                "affected_items": defrag_labels,
                "estimated_saving_cny_min": defrag_save,
                "estimated_saving_cny_max": defrag_save,
                "action": "同阻值/同容值统一封装与单一基础库料号，降低换料费与贴装出错率。",
            }
        )

    # 5. Hand-solder / THT打样自焊省插件费 (P2)
    tht_items = smt_info["hand_solder_items"]
    if tht_items:
        tht_lo = round(min(60.0, 15.0 + 5.0 * len(tht_items)), 2)
        tht_hi = round(min(120.0, 30.0 + 12.0 * len(tht_items)), 2)
        actions.append(
            {
                "id": "THT_SELF_SOLDER",
                "priority": "P2",
                "category": "hand_solder_opt",
                "title": f"打样阶段 {len(tht_items)} 种插件/连接器改自行手焊",
                "affected_items": [",".join(it["designators"][:3]) for it in tht_items[:8]],
                "estimated_saving_cny_min": tht_lo,
                "estimated_saving_cny_max": tht_hi,
                "action": "排针、接线端子、直插继电器等插件在嘉立创打样勾选「不贴片」自焊可省波峰/手焊插件费。",
            }
        )

    # Totals (order batch & per-board)
    boards = max(1, int(qty))
    pcb_lo, pcb_hi = pcb_info["estimated_pcb_fab_cny_range"]
    smt_base_lo, smt_base_hi = asm_info["estimated_smt_assembly_base_cny_range"]
    ext_total = float(smt_info["estimated_extended_feeder_fee_cny"])
    tht_fee_lo = round(min(60.0, 15.0 + 5.0 * len(tht_items)), 2) if tht_items else 0.0
    tht_fee_hi = round(min(120.0, 30.0 + 12.0 * len(tht_items)), 2) if tht_items else 0.0

    cur_lo = round(pcb_lo + smt_base_lo + ext_total + tht_fee_lo, 2)
    cur_hi = round(pcb_hi + smt_base_hi + ext_total + tht_fee_hi, 2)
    sav_lo = round(sum(a["estimated_saving_cny_min"] for a in actions), 2)
    sav_hi = round(sum(a["estimated_saving_cny_max"] for a in actions), 2)
    opt_lo = round(max(0.0, cur_lo - sav_lo), 2)
    opt_hi = round(max(opt_lo, cur_hi - sav_hi), 2)

    totals = {
        "batch_qty": boards,
        "pcb_fab_cny_range": [pcb_lo, pcb_hi],
        "smt_assembly_base_cny_range": [smt_base_lo, smt_base_hi],
        "smt_extended_feeder_fee_cny": ext_total,
        "tht_plugin_cny_range": [tht_fee_lo, tht_fee_hi],
        "order_current_cny_range": [cur_lo, cur_hi],
        "order_potential_savings_cny_range": [sav_lo, sav_hi],
        "order_optimized_cny_range": [opt_lo, opt_hi],
        "per_board_current_cny_range": [round(cur_lo / boards, 2), round(cur_hi / boards, 2)],
        "per_board_optimized_cny_range": [round(opt_lo / boards, 2), round(opt_hi / boards, 2)],
        "note": (
            f"估算基于嘉立创常规 {boards} 片打样与 SMT 工艺价目（扩展库 ¥{ext_fee:g}/种，不含芯片器件本身采购价），"
            "实际费用以下单页实时核价为准。"
        ),
    }
    return actions, totals


def audit_fab_cost_from_parsed(
    pcb: ParsedPcb | None,
    enet: dict[str, Any] | None = None,
    *,
    fab_pkg: FabPackage | None = None,
    gerber_outline: dict[str, Any] | None = None,
    bom_rows: list[dict[str, Any]] | None = None,
    cpl_rows: list[dict[str, Any]] | None = None,
    board_title: str = "Board",
    sources: list[str] | None = None,
    board_thickness_mm: float = 1.6,
    solder_mask_color: str = "green",
    material: str = "FR-4",
    surface_finish: str | None = None,
    copper_oz: float = 1.0,
    qty: int = 5,
    extended_fee_cny: float = DEFAULT_EXTENDED_FEE_CNY,
    has_castellated: bool | None = None,
    has_gold_fingers: bool | None = None,
    has_blind_buried: bool | None = None,
) -> dict[str, Any]:
    """Run the full JLCPCB free-prototyping & SMT cost-saving audit on parsed in-memory artifacts."""
    pcb_info = _analyze_pcb_process(
        pcb,
        fab_pkg,
        gerber_outline or {},
        board_thickness_mm=board_thickness_mm,
        solder_mask_color=solder_mask_color,
        material=material,
        surface_finish=surface_finish,
        copper_oz=copper_oz,
        has_castellated=has_castellated,
        has_gold_fingers=has_gold_fingers,
        has_blind_buried=has_blind_buried,
    )
    smt_info, asm_info = _extract_bom_and_sides(
        pcb,
        enet,
        bom_rows=bom_rows,
        cpl_rows=cpl_rows,
        extended_fee_cny=extended_fee_cny,
        layer_count=pcb_info["layer_count"],
    )
    actions, totals = _build_savings_plan_and_totals(pcb_info, smt_info, asm_info, qty=qty)

    return {
        "schema": "agent-eda-flow/fab-cost-audit/v1",
        "engine_version": str(PKG_VERSION),
        "generated_at": dt.datetime.now(dt.UTC).astimezone().isoformat(timespec="seconds"),
        "board_title": board_title or (pcb.title if pcb else "Board"),
        "sources": sources or [],
        "free_coupon_eligible": pcb_info["free_coupon_eligible"],
        "free_coupon_verdict": pcb_info["free_coupon_verdict"],
        "free_coupon_tier": pcb_info["free_coupon_tier"],
        "pcb_redlines": pcb_info,
        "smt_audit": smt_info,
        "assembly_sides": asm_info,
        "savings_plan": actions,
        "cost_estimate": totals,
        "summary": {
            "free_coupon_verdict": pcb_info["free_coupon_verdict"],
            "free_coupon_eligible": pcb_info["free_coupon_eligible"],
            "free_coupon_tier": pcb_info["free_coupon_tier"],
            "board_size_mm": (
                [pcb_info["board_width_mm"], pcb_info["board_height_mm"]]
                if pcb_info["board_width_mm"] is not None
                else None
            ),
            "layer_count": pcb_info["layer_count"],
            "smt_sides": asm_info["smt_sides"],
            "basic_lines": smt_info["basic_lines"],
            "extended_lines": smt_info["extended_lines"],
            "hand_solder_lines": smt_info["hand_solder_lines"],
            "extended_feeder_fee_cny": smt_info["estimated_extended_feeder_fee_cny"],
            "basic_swap_count": len(smt_info["basic_swap_candidates"]),
            "defragmentation_groups": len(smt_info["bom_defragmentations"]),
            "savings_actions_count": len(actions),
            "order_current_cny_range": totals["order_current_cny_range"],
            "order_potential_savings_cny_range": totals["order_potential_savings_cny_range"],
            "per_board_current_cny_range": totals["per_board_current_cny_range"],
            "per_board_optimized_cny_range": totals["per_board_optimized_cny_range"],
        },
    }


def audit_fab_cost(
    *,
    path: Path | None = None,
    project_path: Path | None = None,
    gerber_path: Path | None = None,
    bom_path: Path | None = None,
    cpl_path: Path | None = None,
    pcb_title: str | None = None,
    board_thickness_mm: float = 1.6,
    solder_mask_color: str = "green",
    material: str = "FR-4",
    surface_finish: str | None = None,
    copper_oz: float = 1.0,
    qty: int = 5,
    extended_fee_cny: float = DEFAULT_EXTENDED_FEE_CNY,
    has_castellated: bool | None = None,
    has_gold_fingers: bool | None = None,
    has_blind_buried: bool | None = None,
) -> dict[str, Any]:
    """Audit `.eprj3` / `.epro2` / `Gerber.zip` / `BOM.csv` / `CPL.csv` for JLCPCB free-coupon & SMT savings."""
    eff_proj = project_path
    eff_gerber = gerber_path
    eff_bom = bom_path
    eff_cpl = cpl_path

    if path is not None:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"Input path not found: {p}")
        kind = _detect_input_kind(p)
        if kind == "project" and eff_proj is None:
            eff_proj = p
        elif kind == "gerber" and eff_gerber is None:
            eff_gerber = p
        elif kind == "bom" and eff_bom is None:
            eff_bom = p
        elif kind == "cpl" and eff_cpl is None:
            eff_cpl = p

    if not any((eff_proj, eff_gerber, eff_bom, eff_cpl)):
        raise ValueError("Provide at least one input: --path (.eprj3/.epro2/Gerber.zip/BOM.csv), --gerber, --bom, or --cpl")

    sources: list[str] = []
    pcb: ParsedPcb | None = None
    enet: dict[str, Any] | None = None
    title = "Board"

    if eff_proj is not None:
        p = Path(eff_proj)
        sources.append(f"project:{p.name}")
        docs = load_project_docs(p)
        try:
            pcb = parse_pcb_from_docs(docs, pcb_title=pcb_title)
            raw_title = (pcb.title or "").strip()
            fallback_name = p.stem if p.is_file() else p.name
            title = fallback_name if (not raw_title or raw_title.lower() in _GENERIC_PCB_TITLES) else raw_title
        except Exception:
            pcb = None
            title = p.stem if p.is_file() else p.name
        try:
            enet = extract_enet_from_project(p)
        except Exception:
            enet = None

    fab_pkg: FabPackage | None = None
    gerber_outline: dict[str, Any] = {}
    if eff_gerber is not None:
        gp = Path(eff_gerber)
        sources.append(f"gerber:{gp.name}")
        fab_pkg = load_fab_package(gerber_path=gp)
        gerber_outline = _extract_gerber_outline_metrics(gp)
        if title == "Board":
            title = gp.stem

    bom_rows: list[dict[str, Any]] | None = None
    if eff_bom is not None:
        bp = Path(eff_bom)
        sources.append(f"bom:{bp.name}")
        bom_rows = _parse_rich_bom_csv(bp)
        if title == "Board":
            title = bp.stem

    cpl_rows: list[dict[str, Any]] | None = None
    if eff_cpl is not None:
        cp = Path(eff_cpl)
        sources.append(f"cpl:{cp.name}")
        cpl_rows = _parse_rich_cpl_csv(cp)
        if title == "Board":
            title = cp.stem

    return audit_fab_cost_from_parsed(
        pcb,
        enet,
        fab_pkg=fab_pkg,
        gerber_outline=gerber_outline,
        bom_rows=bom_rows,
        cpl_rows=cpl_rows,
        board_title=title,
        sources=sources,
        board_thickness_mm=board_thickness_mm,
        solder_mask_color=solder_mask_color,
        material=material,
        surface_finish=surface_finish,
        copper_oz=copper_oz,
        qty=qty,
        extended_fee_cny=extended_fee_cny,
        has_castellated=has_castellated,
        has_gold_fingers=has_gold_fingers,
        has_blind_buried=has_blind_buried,
    )


def format_fab_cost_text(report: dict[str, Any]) -> str:
    """Format a concise human-readable terminal summary of `audit_fab_cost`."""
    pcb = report["pcb_redlines"]
    smt = report["smt_audit"]
    asm = report["assembly_sides"]
    est = report["cost_estimate"]
    sz = (
        f"{pcb['board_width_mm']:.2f} x {pcb['board_height_mm']:.2f} mm"
        if pcb["board_width_mm"] is not None
        else "UNMEASURED"
    )
    lines = [
        f"=== JLCPCB Free-Fab & SMT Cost Audit : {report['board_title']} ===",
        f"Free Coupon : [{report['free_coupon_verdict']}] {report['free_coupon_tier']}",
        f"Board Spec  : {sz} | {pcb['layer_count'] or '?'}L | {pcb['material']} {pcb['board_thickness_mm']:g}mm | {pcb['solder_mask_color']}",
        f"SMT Profile : Basic={smt['basic_lines']} | Extended={smt['extended_lines']} (¥{smt['estimated_extended_feeder_fee_cny']:.0f}) | THT={smt['hand_solder_lines']} | Side={asm['smt_sides']}",
        f"Est. Batch ({est['batch_qty']} pcs) : ¥{est['order_current_cny_range'][0]:.0f}~¥{est['order_current_cny_range'][1]:.0f}  ->  Optimized: ¥{est['order_optimized_cny_range'][0]:.0f}~¥{est['order_optimized_cny_range'][1]:.0f}  (Save ¥{est['order_potential_savings_cny_range'][0]:.0f}~¥{est['order_potential_savings_cny_range'][1]:.0f})",
        f"Per-Board   : ¥{est['per_board_current_cny_range'][0]:.2f}~¥{est['per_board_current_cny_range'][1]:.2f}  ->  Optimized: ¥{est['per_board_optimized_cny_range'][0]:.2f}~¥{est['per_board_optimized_cny_range'][1]:.2f}",
        "",
        "--- Redline Checks ---",
    ]
    for chk in pcb["checks"]:
        lines.append(f"  [{chk['status']:10s}] {chk['name']}: {chk['measured']} (Limit: {chk['free_limit']})")
    if report["savings_plan"]:
        lines.append("")
        lines.append("--- Ranked Cost Reduction Actions ---")
        for act in report["savings_plan"]:
            sav_str = _fmt_cny_range(act["estimated_saving_cny_min"], act["estimated_saving_cny_max"])
            lines.append(f"  [{act['priority']}] {act['title']} | Save {sav_str}")
    return "\n".join(lines)


def _fmt_cny_range(lo: float, hi: float, *, decimals: int = 0) -> str:
    fmt = f"{{:.{decimals}f}}"
    if abs(hi - lo) < 1e-6:
        return f"¥{fmt.format(lo)}"
    return f"¥{fmt.format(lo)}~¥{fmt.format(hi)}"


def _side_label_zh(side_code: str) -> str:
    return {
        "single_sided_top": "单面 Top",
        "single_sided_bottom": "单面 Bottom",
        "double_sided": "双面贴片",
        "unknown": "贴片面未测定",
    }.get(side_code, side_code)


def _render_size_diagram_svg(width_mm: float | None, height_mm: float | None) -> str:
    """Render an archival Swiss-grid SVG comparing actual board size against JLCPCB 100x100mm free limit."""
    max_dim = max(115.0, float(width_mm or 0.0) + 12.0, float(height_mm or 0.0) + 12.0)
    scale = 132.0 / max_dim
    ox, oy = 38.0, 26.0
    lim_px = 100.0 * scale

    parts = [
        '<svg viewBox="0 0 220 192" width="220" height="192" role="img" aria-label="100x100mm Free Limit Diagram" '
        'style="display:block;background:#F9F8F4;border:1px solid #DFDDD4;border-radius:4px">',
        # 100x100mm free boundary
        f'<rect x="{ox:.1f}" y="{oy:.1f}" width="{lim_px:.1f}" height="{lim_px:.1f}" '
        'fill="#EAF5EF" stroke="#0E6B47" stroke-width="1.2" stroke-dasharray="4 3"/>',
        f'<text x="110" y="{oy - 8:.1f}" text-anchor="middle" font-size="9.5" '
        'font-family="Consolas,monospace" fill="#0E6B47">100 x 100 mm FREE LIMIT</text>',
    ]
    if width_mm is not None and height_mm is not None:
        bw = width_mm * scale
        bh = height_mm * scale
        over = width_mm > FREE_BOARD_LIMIT_MM + 0.05 or height_mm > FREE_BOARD_LIMIT_MM + 0.05
        stroke = "#B42318" if over else "#141517"
        fill = "rgba(180,35,24,0.14)" if over else "rgba(14,107,71,0.18)"
        parts.append(
            f'<rect x="{ox:.1f}" y="{oy:.1f}" width="{bw:.1f}" height="{bh:.1f}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="1.6"/>'
        )
        dim_lbl = f"{width_mm:.1f} x {height_mm:.1f} mm"
        if bw >= 92.0 and bh >= 24.0:
            tx, ty = ox + bw * 0.5, oy + bh * 0.5 + 3.5
            anchor = "middle"
        else:
            tx = 110.0
            ty = oy + max(bh, lim_px) + 15.0 if (oy + bh + 16.0 > oy + lim_px) else oy + bh + 16.0
            anchor = "middle"
        parts.append(
            f'<text x="{tx:.1f}" y="{min(ty, 168.0):.1f}" text-anchor="{anchor}" '
            f'font-size="10" font-weight="700" font-family="Consolas,monospace" fill="{stroke}">'
            f"{dim_lbl}</text>"
        )
    else:
        parts.append(
            f'<text x="110" y="{oy + lim_px * 0.5 + 3:.1f}" text-anchor="middle" '
            'font-size="10" font-family="Consolas,monospace" fill="#666B75">OUTLINE UNMEASURED</text>'
        )
    parts.append(
        '<text x="110" y="182" text-anchor="middle" font-size="8.8" font-family="Consolas,monospace" fill="#666B75">'
        'SCALE: 100x100mm COUPON FRAME</text></svg>'
    )
    return "".join(parts)


def render_fab_cost_html(report: dict[str, Any]) -> str:
    """Render a zero-CDN Swiss Hardware Technical Monograph single-page HTML report (`DESIGN.md`)."""
    title_esc = html.escape(str(report.get("board_title") or "Board"))
    verdict = str(report.get("free_coupon_verdict") or "UNMEASURED")
    tier_esc = html.escape(str(report.get("free_coupon_tier") or ""))
    pcb = report["pcb_redlines"]
    smt = report["smt_audit"]
    asm = report["assembly_sides"]
    est = report["cost_estimate"]
    sources_esc = html.escape(" · ".join(report.get("sources") or ["in-memory"]))
    gen_at = html.escape(str(report.get("generated_at") or ""))
    eng_ver = html.escape(str(report.get("engine_version") or PKG_VERSION))

    v_cls = "pill-pass" if verdict == "PASS" else ("pill-fail" if verdict == "FAIL" else "pill-warn")
    sz_txt = (
        f"{pcb['board_width_mm']:.2f} × {pcb['board_height_mm']:.2f} mm"
        if pcb["board_width_mm"] is not None
        else "未测定"
    )
    layer_txt = f"{pcb['layer_count']}L" if pcb["layer_count"] is not None else "?L"
    svg_box = _render_size_diagram_svg(pcb["board_width_mm"], pcb["board_height_mm"])

    def _status_badge(st: str) -> str:
        s = st.upper()
        cls = "pill-pass" if s == "PASS" else ("pill-fail" if s == "FAIL" else "pill-warn")
        return f'<span class="pill {cls}">{html.escape(s)}</span>'

    def _tier_badge(tier: str) -> str:
        mapping = {
            "basic": ("基础库 ¥0", "pill-pass"),
            "extended": (f"扩展库 ¥{smt['extended_fee_per_sku_cny']:g}", "pill-warn"),
            "hand_solder": ("插件/手焊", "pill-neutral"),
            "missing_lcsc": ("缺料号", "pill-fail"),
        }
        lbl, cls = mapping.get(tier, (tier, "pill-neutral"))
        return f'<span class="pill {cls}">{html.escape(lbl)}</span>'

    # Redline table rows
    check_rows: list[str] = []
    for chk in pcb["checks"]:
        sr = chk["surcharge_cny_range"]
        sr_txt = f"+¥{sr[0]:.0f}~¥{sr[1]:.0f}" if sr[1] > 0 else "¥0"
        check_rows.append(
            "<tr>"
            f"<td><strong>{html.escape(chk['name'])}</strong><div class='sub'>{html.escape(chk['code'])}</div></td>"
            f"<td class='mono'>{html.escape(chk['measured'])}</td>"
            f"<td class='mono'>{html.escape(chk['free_limit'])}</td>"
            f"<td>{_status_badge(chk['status'])}</td>"
            f"<td class='mono num'>{html.escape(sr_txt)}</td>"
            f"<td>{html.escape(chk['advice'])}</td>"
            "</tr>"
        )

    # Savings plan rows
    action_rows: list[str] = []
    for act in report["savings_plan"]:
        p_cls = "pill-fail" if act["priority"] == "P0" else ("pill-warn" if act["priority"] == "P1" else "pill-neutral")
        refs_txt = ", ".join(act.get("affected_items") or [])[:120]
        if act["estimated_saving_cny_max"] <= 0.0 and act["category"] == "bom_defragment":
            sav_cell = "已计入基础库替代"
            sav_cls = "mono num sub"
        else:
            sav_cell = _fmt_cny_range(act["estimated_saving_cny_min"], act["estimated_saving_cny_max"])
            sav_cls = "mono num save-ink"
        action_rows.append(
            "<tr>"
            f"<td><span class='pill {p_cls}'>{html.escape(act['priority'])}</span></td>"
            f"<td><strong>{html.escape(act['title'])}</strong><div class='sub'>{html.escape(act['action'])}</div></td>"
            f"<td class='mono'>{html.escape(refs_txt or '-')}</td>"
            f"<td class='{sav_cls}'>{html.escape(sav_cell)}</td>"
            "</tr>"
        )
    if not action_rows:
        action_rows.append(
            "<tr><td colspan='4' class='empty-row'>当前板卡已达成免费券红线与基础库收敛，暂无额外降本项。</td></tr>"
        )

    # Basic swap rows
    swap_rows: list[str] = []
    for sw in smt["basic_swap_candidates"]:
        swap_rows.append(
            "<tr>"
            f"<td class='mono'>{html.escape(', '.join(sw['designators'][:8]))}</td>"
            f"<td>{html.escape(str(sw['value']))} <span class='sub'>{html.escape(str(sw['package']))}</span></td>"
            f"<td class='mono'>{html.escape(str(sw['current_lcsc']))}</td>"
            f"<td class='mono pass-ink'><strong>{html.escape(str(sw['suggested_basic_lcsc']))}</strong>"
            f"<div class='sub'>{html.escape(str(sw['suggested_label']))}</div></td>"
            f"<td class='mono num save-ink'>¥{sw['saves_cny']:.0f}</td>"
            "</tr>"
        )
    if not swap_rows:
        swap_rows.append("<tr><td colspan='5' class='empty-row'>无待替换的通用阻容/常用扩展库料号。</td></tr>")

    # Defrag rows
    defrag_rows: list[str] = []
    for df in smt["bom_defragmentations"]:
        red_txt = "; ".join(
            f"{r['lcsc']}({r['package']}: {','.join(r['designators'][:4])})" for r in df["redundant_skus"]
        )
        defrag_rows.append(
            "<tr>"
            f"<td><strong>{html.escape(str(df['value']))}</strong><div class='sub'>{html.escape(df['kind'])}</div></td>"
            f"<td class='mono'>{html.escape(', '.join(df['packages_found']))}</td>"
            f"<td class='mono'>{html.escape(df['recommended_target']['lcsc'])} ({html.escape(df['recommended_target']['package'])})</td>"
            f"<td class='mono'>{html.escape(red_txt)}</td>"
            f"<td class='mono num save-ink'>¥{df['saves_cny']:.0f}</td>"
            "</tr>"
        )
    if not defrag_rows:
        defrag_rows.append("<tr><td colspan='5' class='empty-row'>未检出同值多封装或重复 LCSC 料号碎片化问题。</td></tr>")

    # Full BOM ledger rows (filterable offline)
    bom_table_rows: list[str] = []
    for ln in smt["bom_lines"]:
        alt = ln.get("basic_alternative")
        alt_txt = f"-> {alt['suggested_basic_lcsc']}" if isinstance(alt, dict) else "-"
        bom_table_rows.append(
            f"<tr data-tier='{html.escape(ln['tier'])}'>"
            f"<td class='mono'>{html.escape(', '.join(ln['designators'][:10]))}</td>"
            f"<td class='mono num'>{ln['qty']}</td>"
            f"<td>{html.escape(ln['value'] or ln['mpn'] or '-')}</td>"
            f"<td class='mono'>{html.escape(ln['package'] or ln['footprint'] or '-')}</td>"
            f"<td class='mono'>{html.escape(ln['lcsc'] or '-')}</td>"
            f"<td>{_tier_badge(ln['tier'])}</td>"
            f"<td class='mono num'>¥{ln['feeder_fee_cny']:.0f}</td>"
            f"<td class='mono'>{html.escape(alt_txt)}</td>"
            "</tr>"
        )
    if not bom_table_rows:
        bom_table_rows.append("<tr><td colspan='8' class='empty-row'>未解析到 BOM 清单行。</td></tr>")

    total_smt_side = max(1, asm["top_smt_count"] + asm["bottom_smt_count"])
    top_pct = round(100.0 * asm["top_smt_count"] / total_smt_side, 1)
    bot_pct = round(100.0 * asm["bottom_smt_count"] / total_smt_side, 1)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>JLCPCB 免费打样与 SMT 省钱体检报告 — {title_esc}</title>
<style>
:root {{
  --bg: #F6F5F0;
  --card: #FFFFFF;
  --sec: #EFECE4;
  --sub: #F9F8F4;
  --border: #DFDDD4;
  --ink: #141517;
  --body: #3C4047;
  --muted: #666B75;
  --emerald: #0E6B47;
  --emerald-bg: #EAF5EF;
  --emerald-bd: #B7DEC9;
  --copper: #9A5B13;
  --copper-bg: #FEF6E7;
  --copper-bd: #F3D5A5;
  --crimson: #B42318;
  --crimson-bg: #FEF2F2;
  --crimson-bd: #FECACA;
  --sans: "Microsoft YaHei UI", "PingFang SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono: ui-monospace, "Cascadia Mono", Consolas, "SFMono-Regular", monospace;
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.55;
  background: var(--bg);
  color: var(--body);
  -webkit-font-smoothing: auto;
}}
.page {{ max-width: 1180px; margin: 0 auto; padding: 24px 20px 44px; }}
.sheet-header {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 20px 24px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 18px;
}}
.kicker {{
  font-family: var(--mono);
  font-size: 12px;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--muted);
  margin-bottom: 4px;
}}
h1 {{ font-size: 22px; font-weight: 700; color: var(--ink); line-height: 1.25; }}
.meta-line {{ margin-top: 6px; font-size: 12px; color: var(--muted); font-family: var(--mono); overflow-wrap: anywhere; }}
.verdict-box {{ text-align: right; min-width: 210px; }}
.verdict-tier {{ margin-top: 6px; font-size: 12px; color: var(--muted); }}
.pill {{
  display: inline-block;
  font-family: var(--mono);
  font-size: 12px;
  font-weight: 600;
  padding: 2px 9px;
  border-radius: 4px;
  border: 1px solid var(--border);
  white-space: nowrap;
  flex-shrink: 0;
}}
.pill-lg {{ font-size: 13px; padding: 4px 12px; }}
.pill-pass {{ background: var(--emerald-bg); color: var(--emerald); border-color: var(--emerald-bd); }}
.pill-warn {{ background: var(--copper-bg); color: var(--copper); border-color: var(--copper-bd); }}
.pill-fail {{ background: var(--crimson-bg); color: var(--crimson); border-color: var(--crimson-bd); }}
.pill-neutral {{ background: var(--sec); color: var(--body); border-color: var(--border); }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 18px;
}}
.kpi-card {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 15px 16px;
}}
.kpi-label {{ font-size: 12px; color: var(--muted); margin-bottom: 6px; }}
.kpi-val {{
  font-family: var(--mono);
  font-variant-numeric: tabular-nums;
  font-size: 20px;
  font-weight: 700;
  color: var(--ink);
  line-height: 1.2;
}}
.kpi-sub {{ margin-top: 6px; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }}
.pass-ink {{ color: var(--emerald); }}
.save-ink {{ color: var(--emerald); font-weight: 700; }}
.warn-ink {{ color: var(--copper); }}
.fail-ink {{ color: var(--crimson); }}
.panel {{
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  margin-bottom: 18px;
  overflow: hidden;
}}
.panel-head {{
  background: var(--sec);
  border-bottom: 1px solid var(--border);
  padding: 11px 18px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
}}
.panel-title {{ font-size: 15px; font-weight: 700; color: var(--ink); }}
.panel-note {{ font-size: 12px; color: var(--muted); font-family: var(--mono); }}
.panel-body {{ padding: 16px 18px; }}
.split-grid {{
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}}
.table-wrap {{ width: 100%; overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
th {{
  text-align: left;
  font-size: 12px;
  font-weight: 700;
  color: var(--ink);
  background: var(--sub);
  border-bottom: 1px solid var(--border);
  padding: 8px 10px;
  white-space: nowrap;
}}
td {{
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}}
tr:last-child td {{ border-bottom: none; }}
.mono {{ font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 12px; }}
.num {{ text-align: right; white-space: nowrap; }}
.sub {{ font-size: 12px; color: var(--muted); margin-top: 2px; }}
.empty-row {{ text-align: center; color: var(--muted); padding: 16px; }}
.side-bar {{
  display: flex;
  height: 12px;
  border-radius: 4px;
  overflow: hidden;
  border: 1px solid var(--border);
  background: var(--sub);
  margin: 10px 0 8px;
}}
.side-top {{ background: var(--emerald); }}
.side-bot {{ background: var(--copper); }}
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.filter-btn {{
  background: var(--card);
  color: var(--body);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  min-width: 0;
}}
.filter-btn.active {{ background: var(--ink); color: #FFFFFF; border-color: var(--ink); }}
.search-input {{
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 4px 9px;
  font-size: 12px;
  min-width: 180px;
  background: var(--card);
  color: var(--ink);
}}
.footnote {{
  margin-top: 12px;
  padding: 10px 14px;
  background: var(--sub);
  border: 1px solid var(--border);
  border-radius: 4px;
  font-size: 12px;
  color: var(--muted);
}}
@media (max-width: 900px) {{
  .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  .split-grid {{ grid-template-columns: 1fr; }}
  .verdict-box {{ text-align: left; }}
}}
@media (max-width: 520px) {{
  .kpi-grid {{ grid-template-columns: 1fr; }}
  .page {{ padding: 14px 12px 32px; }}
}}
</style>
</head>
<body>
<div class="page">
  <header class="sheet-header">
    <div>
      <div class="kicker">AGENT-EDA-FLOW · JLCPCB FAB &amp; SMT COST AUDIT</div>
      <h1>{title_esc}</h1>
      <div class="meta-line">SOURCE: {sources_esc} · ENGINE v{eng_ver} · {gen_at}</div>
    </div>
    <div class="verdict-box">
      <div><span class="pill pill-lg {v_cls}">免费券资格: {html.escape(verdict)}</span></div>
      <div class="verdict-tier">{tier_esc}</div>
    </div>
  </header>

  <section class="kpi-grid">
    <div class="kpi-card">
      <div class="kpi-label">板框与层数规格</div>
      <div class="kpi-val">{html.escape(sz_txt)}</div>
      <div class="kpi-sub">{html.escape(layer_txt)} · {html.escape(pcb['material'])} · {pcb['board_thickness_mm']:g}mm · {html.escape(pcb['solder_mask_color'])}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">当前打样+贴片估算 ({est['batch_qty']} 片)</div>
      <div class="kpi-val">¥{est['order_current_cny_range'][0]:.0f}~¥{est['order_current_cny_range'][1]:.0f}</div>
      <div class="kpi-sub">折合单板 ¥{est['per_board_current_cny_range'][0]:.2f}~¥{est['per_board_current_cny_range'][1]:.2f}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">可执行降本空间</div>
      <div class="kpi-val save-ink">¥{est['order_potential_savings_cny_range'][0]:.0f}~¥{est['order_potential_savings_cny_range'][1]:.0f}</div>
      <div class="kpi-sub">优化后单板 ¥{est['per_board_optimized_cny_range'][0]:.2f}~¥{est['per_board_optimized_cny_range'][1]:.2f} · {len(report['savings_plan'])} 项动作</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">SMT 扩展库与贴装面</div>
      <div class="kpi-val">{smt['extended_lines']} 扩展 / {smt['basic_lines']} 基础</div>
      <div class="kpi-sub">换料费 ¥{smt['estimated_extended_feeder_fee_cny']:.0f} · 插件 {smt['hand_solder_lines']} 种 · {html.escape(_side_label_zh(asm['smt_sides']))}</div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <span class="panel-title">1. 嘉立创免费打样红线核验 (2/4/6 层工艺规则)</span>
      <span class="panel-note">MIN TRACK: {pcb['min_track_width_mil'] if pcb['min_track_width_mil'] is not None else 'N/A'} mil · MIN DRILL: {pcb['min_hole_drill_mm'] if pcb['min_hole_drill_mm'] is not None else 'N/A'} mm</span>
    </div>
    <div class="panel-body">
      <div class="split-grid">
        <div>{svg_box}</div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>核验项</th>
                <th>实测值</th>
                <th>免费工艺门槛</th>
                <th>判定</th>
                <th class="num">加价估算</th>
                <th>优化说明</th>
              </tr>
            </thead>
            <tbody>{"".join(check_rows)}</tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <span class="panel-title">2. 单板与批次降本行动清单</span>
      <span class="panel-note">PRIORITY P0 -> P2 · NON-OVERLAPPING SAVINGS</span>
    </div>
    <div class="panel-body">
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>级别</th>
              <th>降本动作与依据</th>
              <th>涉及位号 / 项</th>
              <th class="num">预估省钱 (RMB)</th>
            </tr>
          </thead>
          <tbody>{"".join(action_rows)}</tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <span class="panel-title">3. 单/双面贴片与插件成本分析</span>
      <span class="panel-note">TOP {asm['top_smt_count']} PCS · BOTTOM {asm['bottom_smt_count']} PCS</span>
    </div>
    <div class="panel-body">
      <div><strong>贴片面结论：</strong>{html.escape(asm['advice'])}</div>
      <div class="side-bar" title="Top {top_pct}% / Bottom {bot_pct}%">
        <div class="side-top" style="width:{top_pct}%"></div>
        <div class="side-bot" style="width:{bot_pct}%"></div>
      </div>
      <div class="meta-line">Top SMT: {asm['top_smt_count']} pcs ({asm['top_unique_skus']} SKU) · Bottom SMT: {asm['bottom_smt_count']} pcs ({asm['bottom_unique_skus']} SKU) · 贴片基础费估算 ¥{asm['estimated_smt_assembly_base_cny_range'][0]:.0f}~¥{asm['estimated_smt_assembly_base_cny_range'][1]:.0f}</div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <span class="panel-title">4. SMT 基础库 1:1 替代候选 &amp; BOM 去碎片化</span>
      <span class="panel-note">EXTENDED FEEDER FEE: ¥{smt['extended_fee_per_sku_cny']:g}/SKU</span>
    </div>
    <div class="panel-body">
      <h3 style="font-size:13px;color:var(--ink);margin-bottom:8px;">高复用基础库替代候选</h3>
      <div class="table-wrap" style="margin-bottom:16px;">
        <table>
          <thead>
            <tr>
              <th>位号</th>
              <th>规格 / 封装</th>
              <th>当前料号</th>
              <th>推荐基础库料号</th>
              <th class="num">立省换料费</th>
            </tr>
          </thead>
          <tbody>{"".join(swap_rows)}</tbody>
        </table>
      </div>
      <h3 style="font-size:13px;color:var(--ink);margin-bottom:8px;">BOM 同值去碎片化合并建议</h3>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>同值物料</th>
              <th>分散封装</th>
              <th>建议统一目标</th>
              <th>待合并冗余料号</th>
              <th class="num">立省换料费</th>
            </tr>
          </thead>
          <tbody>{"".join(defrag_rows)}</tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <span class="panel-title">5. 完整 BOM 换料费台账 ({smt['unique_skus']} SKU / {smt['total_placements']} 焊点位)</span>
      <div class="filter-bar">
        <button class="filter-btn active" onclick="filterBom('all', this)">全部</button>
        <button class="filter-btn" onclick="filterBom('extended', this)">扩展库</button>
        <button class="filter-btn" onclick="filterBom('basic', this)">基础库</button>
        <button class="filter-btn" onclick="filterBom('hand_solder', this)">插件/手焊</button>
        <input id="bom-search" class="search-input" type="search" placeholder="筛选位号 / 料号 / 值..." oninput="applyBomSearch()"/>
      </div>
    </div>
    <div class="panel-body">
      <div class="table-wrap">
        <table id="bom-table">
          <thead>
            <tr>
              <th>位号</th>
              <th class="num">数量</th>
              <th>值 / 型号</th>
              <th>封装</th>
              <th>LCSC 料号</th>
              <th>库别</th>
              <th class="num">换料费</th>
              <th>基础库建议</th>
            </tr>
          </thead>
          <tbody>{"".join(bom_table_rows)}</tbody>
        </table>
      </div>
      <div class="footnote">{html.escape(est['note'])}</div>
    </div>
  </section>
</div>
<script>
var activeTier = 'all';
function filterBom(tier, btn) {{
  activeTier = tier;
  var btns = document.querySelectorAll('.filter-btn');
  for (var i = 0; i < btns.length; i++) btns[i].classList.remove('active');
  if (btn) btn.classList.add('active');
  applyBomSearch();
}}
function applyBomSearch() {{
  var q = (document.getElementById('bom-search').value || '').trim().toLowerCase();
  var rows = document.querySelectorAll('#bom-table tbody tr[data-tier]');
  for (var i = 0; i < rows.length; i++) {{
    var tr = rows[i];
    var tierOk = activeTier === 'all' || tr.getAttribute('data-tier') === activeTier;
    var textOk = !q || tr.textContent.toLowerCase().indexOf(q) !== -1;
    tr.style.display = (tierOk && textOk) ? '' : 'none';
  }}
}}
</script>
</body>
</html>
"""
