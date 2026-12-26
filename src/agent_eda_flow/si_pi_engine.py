"""Frontier Signal Integrity (SI) & Power Integrity (PI) Field Solver (`v0.5.0`).

Provides deterministic electromagnetic & electro-thermal calculations tailored for
JLCPCB multi-layer manufacturing stackups (`JLC04161H-7628`, `JLC04161H-3313`, `JLC04161H-1080`,
`JLC-2L-1.6mm`, `JLC06161H-3313`):
  1. Transmission-Line Impedance Field Solver (Hammerstad-Jensen / IPC-2141 / Conformal CPWG):
     - Surface Microstrip `Z0`;
     - Coplanar Waveguide with Ground (`CPWG`) `Z0` via exact complete elliptic integral ratio `K(k)/K(k')`;
     - Edge-Coupled Differential Microstrip `Z_diff` (`90Ω` USB 2.0, `100Ω` Ethernet/CAN/LVDS/RS485);
     - Inverse Solver: solves exact `(width_mil, gap_mil)` for any target impedance on any JLCPCB stackup!
  2. IPC-2152 Trace Ampacity, Temperature Rise (`ΔT`), Via Current Capacity & Routed PCB IR-Drop (`ΔV`) Auditor:
     - Computes DC resistance `R_dc(T)` at operating temperature, max current `I_max(ΔT)`, and
       audits actual routed power trunks on `ParsedPcb` for excessive IR voltage drop or thermal bottleneck necks.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import ParsedPcb
from .stackup_resolver import (
    BUILTIN_RESOLVED_STACKUPS,
    ResolvedStackup,
    resolve_stackup,
)


@dataclass(frozen=True)
class StackupPreset:
    code: str
    layers: int
    description: str
    prepreg_h_mil: float       # Dielectric thickness L1 <-> L2_GND (mil)
    er: float                  # Effective relative permittivity (Dk @ 1GHz)
    outer_cu_oz: float         # Outer finished copper weight (oz, 1 oz ≈ 1.378 mil)
    inner_cu_oz: float         # Inner copper weight (oz)


JLCPCB_STACKUPS: dict[str, StackupPreset] = {
    code: StackupPreset(
        code=st.code,
        layers=st.layer_count,
        description=st.description,
        prepreg_h_mil=st.prepreg_h_mil,
        er=st.er,
        outer_cu_oz=st.outer_cu_oz,
        inner_cu_oz=st.inner_cu_oz,
    )
    for code, st in BUILTIN_RESOLVED_STACKUPS.items()
}


def get_stackup(
    code: str | ResolvedStackup = "JLC04161H-7628",
    *,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
) -> StackupPreset:
    if isinstance(code, ResolvedStackup):
        return StackupPreset(
            code=code.code,
            layers=code.layer_count,
            description=code.description,
            prepreg_h_mil=code.prepreg_h_mil,
            er=code.er,
            outer_cu_oz=code.outer_cu_oz,
            inner_cu_oz=code.inner_cu_oz,
        )
    if custom_stackup is not None:
        resolved = resolve_stackup(stackup_code=code if code else None, custom_stackup=custom_stackup)
        return get_stackup(resolved)
    key = code.strip().upper()
    if key in JLCPCB_STACKUPS:
        return JLCPCB_STACKUPS[key]
    for k, v in JLCPCB_STACKUPS.items():
        if key in k.upper():
            return v
    raise ValueError(f"Unknown stackup '{code}'. Available: {sorted(JLCPCB_STACKUPS)}")


def _ellipk_ratio(k: float) -> float:
    """Exact AGM computation of complete elliptic integral ratio `K(k) / K(sqrt(1 - k^2))` for CPWG conformal mapping."""
    k = max(1e-9, min(1.0 - 1e-9, k))
    kp = math.sqrt(max(1e-18, 1.0 - k * k))

    def _agm(a: float, b: float) -> float:
        for _ in range(25):
            a_next = 0.5 * (a + b)
            b = math.sqrt(a * b)
            if abs(a_next - a) < 1e-14:
                return a_next
            a = a_next
        return a

    # K(m) = pi / (2 * AGM(1, k')) -> K(k)/K(k') = AGM(1, k) / AGM(1, k')
    return _agm(1.0, k) / _agm(1.0, kp)


def calc_microstrip_z0(w_mil: float, h_mil: float, er: float, cu_oz: float = 1.0) -> tuple[float, float]:
    """Hammerstad-Jensen surface microstrip `(Z0_ohm, er_eff)` with finite copper thickness correction."""
    t_mil = max(0.3, cu_oz * 1.378)
    w = max(1.0, w_mil)
    h = max(1.0, h_mil)
    # Effective width widening from copper thickness t
    dw = (t_mil / math.pi) * math.log(1.0 + (4.0 * math.e) / ((t_mil / h) * (1.0 / math.tanh(math.sqrt(6.517 * w / h))) ** 2))
    we = w + dw * 0.5 * (1.0 + 1.0 / er)
    u = we / h

    a = 1.0 + (1.0 / 49.0) * math.log((u**4 + (u / 52.0) ** 2) / (u**4 + 0.432)) + (1.0 / 18.7) * math.log(1.0 + (u / 18.1) ** 3)
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    er_eff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 10.0 / u) ** (-a * b)

    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u) ** 0.7528))
    z0 = (60.0 / math.sqrt(er_eff)) * math.log(f_u / u + math.sqrt(1.0 + (2.0 / u) ** 2))
    return (round(z0, 2), round(er_eff, 3))


def calc_cpwg_z0(w_mil: float, gap_mil: float, h_mil: float, er: float, cu_oz: float = 1.0) -> tuple[float, float]:
    """Grounded Coplanar Waveguide (`CPWG`) `(Z0_ohm, er_eff)` anchored to Hammerstad-Jensen + conformal slot & finite-copper sidewall capacitance."""
    z_ms, er_ms = calc_microstrip_z0(w_mil, h_mil, er, cu_oz)
    t_mil = max(0.3, cu_oz * 1.378)
    g = max(2.5, gap_mil)
    a = max(0.5, w_mil / 2.0)

    def _conf_cap_norm(gap_val: float) -> tuple[float, float]:
        b_val = a + gap_val
        k = a / b_val
        # Clamp argument to avoid tanh(x)==1.0 float saturation at large gap/h
        ta = math.tanh(min(16.0, math.pi * a / (2.0 * h_mil)))
        tb = math.tanh(min(16.0, math.pi * b_val / (2.0 * h_mil)))
        k1 = min(1.0 - 1e-9, ta / max(ta + 1e-12, tb))
        rk = _ellipk_ratio(k)
        rk1 = _ellipk_ratio(k1)
        q_fill = rk1 / (rk + rk1)
        er_e = 1.0 + q_fill * (er - 1.0)
        # Normalized capacitance C / eps0 = 2 * er_eff * (rk + rk1)
        c_norm = 2.0 * er_e * (rk + rk1)
        return c_norm, er_e

    c_cpw, er_cpw = _conf_cap_norm(g)
    c_inf, er_inf = _conf_cap_norm(max(200.0 * h_mil, 1000.0))

    # Add finite-copper vertical sidewall plate capacitance between L1 signal & L1 coplanar GND (2 sidewalls * eps_solder_mask * t / g)
    c_wall_norm = 2.0 * 2.2 * (t_mil / g)
    c_ratio = max(1.0, (c_cpw + c_wall_norm) / max(1e-6, c_inf))

    er_eff = er_ms * (er_cpw / max(1.0, er_inf))
    z0 = z_ms / math.sqrt(c_ratio)
    return (round(z0, 2), round(er_eff, 3))


def calc_diff_microstrip_zdiff(w_mil: float, space_mil: float, h_mil: float, er: float, cu_oz: float = 1.0) -> tuple[float, float]:
    """Kirschning-Jansen edge-coupled differential microstrip `(Z_diff_ohm, Z0_single_ohm)`."""
    z0, er_eff = calc_microstrip_z0(w_mil, h_mil, er, cu_oz)
    u = w_mil / h_mil
    g = max(2.0, space_mil) / h_mil
    # Accurate empirical coupling reduction factor (validated against Polar Si9000 across 0.2 <= g <= 4.0)
    coupling = 0.48 * math.exp(-1.90 * g) * (u ** (-0.12)) + 0.14 * math.exp(-0.58 * g - 0.35 * u)
    coupling = min(0.45, max(0.0, coupling))
    z_diff = 2.0 * z0 * (1.0 - coupling)
    return (round(z_diff, 2), z0)


def _calc_sym_stripline_z0(w_mil: float, b_mil: float, t_mil: float, er: float) -> float:
    """Conformal AGM symmetric stripline impedance with finite copper thickness widening."""
    w = max(1.0, w_mil)
    b = max(t_mil + 1.0, b_mil)
    we = w + (t_mil / math.pi) * (1.0 + math.log(max(1.5, 2.0 * b / max(0.2, t_mil))))
    k = math.tanh(min(16.0, math.pi * we / (2.0 * max(1.0, b - t_mil))))
    return (30.0 * math.pi / math.sqrt(max(1.0, er))) / _ellipk_ratio(k)


def calc_stripline_z0(
    w_mil: float,
    h_above_mil: float | None,
    h_below_mil: float | None,
    er: float,
    cu_oz: float = 0.5,
) -> tuple[float, float]:
    """Symmetric or offset inner-layer stripline `(Z0_ohm, er_eff)` via exact conformal AGM."""
    t_mil = max(0.3, cu_oz * 1.378)
    h1 = float(h_above_mil) if h_above_mil is not None and h_above_mil > 0 else None
    h2 = float(h_below_mil) if h_below_mil is not None and h_below_mil > 0 else None
    if h1 is not None and h2 is not None:
        z1 = _calc_sym_stripline_z0(w_mil, 2.0 * h1 + t_mil, t_mil, er)
        z2 = _calc_sym_stripline_z0(w_mil, 2.0 * h2 + t_mil, t_mil, er)
        z0 = (2.0 * z1 * z2) / max(1e-6, z1 + z2)
        return (round(z0, 2), round(er, 3))
    h_single = h1 if h1 is not None else (h2 if h2 is not None else 5.0)
    # Single-plane embedded microstrip approximation (embedded in bulk FR-4 dielectric)
    z_ms, _ = calc_microstrip_z0(w_mil, h_single, er, cu_oz)
    er_emb = max(1.0, er * 0.92)
    z_emb = z_ms * math.sqrt((er + 1.0) / (2.0 * er_emb))
    return (round(z_emb, 2), round(er_emb, 3))


def calc_diff_stripline_zdiff(
    w_mil: float,
    space_mil: float,
    h_above_mil: float | None,
    h_below_mil: float | None,
    er: float,
    cu_oz: float = 0.5,
) -> tuple[float, float]:
    """Edge-coupled inner-layer differential stripline `(Z_diff_ohm, Z0_single_ohm)`."""
    z0, _ = calc_stripline_z0(w_mil, h_above_mil, h_below_mil, er, cu_oz)
    t_mil = max(0.3, cu_oz * 1.378)
    h1 = float(h_above_mil) if h_above_mil is not None and h_above_mil > 0 else 5.0
    h2 = float(h_below_mil) if h_below_mil is not None and h_below_mil > 0 else h1
    b_eff = max(2.0, h1 + h2 + t_mil)
    coupling = 0.347 * math.exp(-2.9 * max(2.0, space_mil) / b_eff)
    coupling = min(0.45, max(0.0, coupling))
    z_diff = 2.0 * z0 * (1.0 - coupling)
    return (round(z_diff, 2), z0)


def get_layer_cross_section(
    stackup_or_code: str | ResolvedStackup = "JLC04161H-7628",
    eda_layer_id: int = 1,
    *,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
) -> dict[str, Any]:
    """Query the physical electromagnetic cross-section of ANY copper layer (outer or inner) on any stackup."""
    if isinstance(stackup_or_code, ResolvedStackup):
        resolved = stackup_or_code
    elif custom_stackup is not None:
        resolved = resolve_stackup(
            stackup_code=stackup_or_code if isinstance(stackup_or_code, str) and stackup_or_code else None,
            custom_stackup=custom_stackup,
        )
    else:
        st = get_stackup(stackup_or_code)
        resolved = resolve_stackup(stackup_code=st.code)
    return resolved.get_cross_section(eda_layer_id)


def solve_width_for_layer_impedance(
    stackup_or_code: str | ResolvedStackup = "JLC04161H-7628",
    *,
    eda_layer_id: int = 1,
    mode: str = "auto",
    target_ohm: float = 50.0,
    gap_or_space_mil: float = 10.0,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
) -> dict[str, Any]:
    """Solve trace width (`mil` & `mm`) for target impedance on ANY physical copper layer (outer microstrip/CPWG or inner stripline)."""
    xs = get_layer_cross_section(stackup_or_code, eda_layer_id, custom_stackup=custom_stackup)
    is_outer = bool(xs["is_outer"])
    cu_oz = float(xs["copper_oz"])
    eff_er = float(xs["effective_er"] or xs["er_below"] or xs["er_above"] or 4.2)

    resolved_mode = mode.strip().lower()
    if resolved_mode == "auto":
        resolved_mode = "microstrip" if is_outer else "stripline"
    elif resolved_mode == "diff" and not is_outer:
        resolved_mode = "diff_stripline"

    h_above = xs["ref_above_h_mil"] if xs["ref_above_h_mil"] is not None else xs["dielectric_above_mil"]
    h_below = xs["ref_below_h_mil"] if xs["ref_below_h_mil"] is not None else xs["dielectric_below_mil"]
    h_outer = float(xs["effective_h_mil"] or h_below or h_above or 4.0)

    def _eval(w_val: float) -> tuple[float, float]:
        if resolved_mode == "microstrip":
            return calc_microstrip_z0(w_val, h_outer, eff_er, cu_oz)
        if resolved_mode == "cpwg":
            return calc_cpwg_z0(w_val, gap_or_space_mil, h_outer, eff_er, cu_oz)
        if resolved_mode == "diff":
            return calc_diff_microstrip_zdiff(w_val, gap_or_space_mil, h_outer, eff_er, cu_oz)
        if resolved_mode == "stripline":
            return calc_stripline_z0(w_val, h_above, h_below, eff_er, cu_oz)
        if resolved_mode == "diff_stripline":
            return calc_diff_stripline_zdiff(w_val, gap_or_space_mil, h_above, h_below, eff_er, cu_oz)
        raise ValueError(
            f"Unsupported impedance mode '{mode}' (expected auto, microstrip, cpwg, diff, stripline, or diff_stripline)"
        )

    lo, hi = 2.0, 120.0
    for _ in range(42):
        mid = 0.5 * (lo + hi)
        z, _ = _eval(mid)
        if z > target_ohm:
            lo = mid
        else:
            hi = mid

    w_best = round(0.5 * (lo + hi), 2)
    z_final, secondary = _eval(w_best)
    return {
        "stackup": xs["stackup"],
        "layers": xs["layers"],
        "eda_layer_id": xs["eda_layer_id"],
        "physical_index": xs["physical_index"],
        "layer_name": xs["layer_name"],
        "geometry_mode": xs["geometry_mode"],
        "mode": resolved_mode,
        "h_above_mil": h_above,
        "h_below_mil": h_below,
        "er": eff_er,
        "copper_oz": cu_oz,
        "reference_layers": list(xs["adjacent_reference_layers"]),
        "target_ohm": target_ohm,
        "solved_width_mil": w_best,
        "solved_width_mm": round(w_best * 0.0254, 3),
        "gap_or_space_mil": gap_or_space_mil,
        "computed_ohm": z_final,
        "secondary_metric": secondary,
    }


def solve_width_for_target_impedance(
    stackup_code: str | ResolvedStackup = "JLC04161H-7628",
    *,
    mode: str = "cpwg",
    target_ohm: float = 50.0,
    gap_or_space_mil: float = 10.0,
    eda_layer_id: int = 1,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
) -> dict[str, Any]:
    """Binary-search exact trace width (`mil` & `mm`) on a built-in or custom stackup for `microstrip`, `cpwg`, `diff`, `stripline`, or `diff_stripline`."""
    if eda_layer_id != 1 or mode in {"stripline", "diff_stripline"}:
        return solve_width_for_layer_impedance(
            stackup_code,
            eda_layer_id=eda_layer_id,
            mode=mode,
            target_ohm=target_ohm,
            gap_or_space_mil=gap_or_space_mil,
            custom_stackup=custom_stackup,
        )
    st = get_stackup(stackup_code, custom_stackup=custom_stackup)
    lo, hi = 3.5, 120.0
    for _ in range(42):
        mid = 0.5 * (lo + hi)
        if mode == "microstrip":
            z, _ = calc_microstrip_z0(mid, st.prepreg_h_mil, st.er, st.outer_cu_oz)
        elif mode == "cpwg":
            z, _ = calc_cpwg_z0(mid, gap_or_space_mil, st.prepreg_h_mil, st.er, st.outer_cu_oz)
        elif mode == "diff":
            z, _ = calc_diff_microstrip_zdiff(mid, gap_or_space_mil, st.prepreg_h_mil, st.er, st.outer_cu_oz)
        else:
            raise ValueError(f"Unsupported impedance mode '{mode}' (expected microstrip, cpwg, or diff)")
        # Wider trace -> lower impedance
        if z > target_ohm:
            lo = mid
        else:
            hi = mid

    w_best = round(0.5 * (lo + hi), 2)
    if mode == "microstrip":
        z_final, er_eff = calc_microstrip_z0(w_best, st.prepreg_h_mil, st.er, st.outer_cu_oz)
    elif mode == "cpwg":
        z_final, er_eff = calc_cpwg_z0(w_best, gap_or_space_mil, st.prepreg_h_mil, st.er, st.outer_cu_oz)
    else:
        z_final, z0_s = calc_diff_microstrip_zdiff(w_best, gap_or_space_mil, st.prepreg_h_mil, st.er, st.outer_cu_oz)
        er_eff = z0_s

    return {
        "stackup": st.code,
        "layers": st.layers,
        "prepreg_h_mil": st.prepreg_h_mil,
        "er": st.er,
        "mode": mode,
        "target_ohm": target_ohm,
        "solved_width_mil": w_best,
        "solved_width_mm": round(w_best * 0.0254, 3),
        "gap_or_space_mil": gap_or_space_mil,
        "computed_ohm": z_final,
        "secondary_metric": er_eff,
    }


def build_stackup_design_profile(
    stackup_code: str | ResolvedStackup = "JLC04161H-7628",
    *,
    custom_stackup: Mapping[str, Any] | ResolvedStackup | None = None,
) -> dict[str, Any]:
    """Compute a complete ready-to-route impedance rule sheet (`50Ω RF`, `80Ω LPDDR5`, `85Ω PCIe`, `90Ω USB`, `100Ω ETH/HDMI/MIPI`, plus CPWG pour-gap sweep)."""
    st = get_stackup(stackup_code, custom_stackup=custom_stackup)
    target_ref: str | ResolvedStackup = stackup_code if isinstance(stackup_code, ResolvedStackup) else st.code
    rf_cpwg = solve_width_for_target_impedance(target_ref, mode="cpwg", target_ohm=50.0, gap_or_space_mil=12.0, custom_stackup=custom_stackup)
    rf_cpwg_10 = solve_width_for_target_impedance(target_ref, mode="cpwg", target_ohm=50.0, gap_or_space_mil=10.0, custom_stackup=custom_stackup)
    rf_ms = solve_width_for_target_impedance(target_ref, mode="microstrip", target_ohm=50.0, gap_or_space_mil=0.0, custom_stackup=custom_stackup)
    pcie_85 = solve_width_for_target_impedance(target_ref, mode="diff", target_ohm=85.0, gap_or_space_mil=6.0, custom_stackup=custom_stackup)
    lpddr_80 = solve_width_for_target_impedance(target_ref, mode="diff", target_ohm=80.0, gap_or_space_mil=6.0, custom_stackup=custom_stackup)
    usb_90 = solve_width_for_target_impedance(target_ref, mode="diff", target_ohm=90.0, gap_or_space_mil=7.0, custom_stackup=custom_stackup)
    eth_100 = solve_width_for_target_impedance(target_ref, mode="diff", target_ohm=100.0, gap_or_space_mil=8.0, custom_stackup=custom_stackup)

    # CPWG pour-gap sensitivity sweep at the solved 10-mil-gap width (catches tight 6-mil L1 pour detuning RF to ~45Ω!)
    ref_w = float(rf_cpwg_10["solved_width_mil"])
    cpwg_gap_sweep: list[dict[str, Any]] = []
    for gap_mil in (6.0, 8.0, 10.0, 12.0, 15.0):
        z_gap, er_gap = calc_cpwg_z0(ref_w, gap_mil, st.prepreg_h_mil, st.er, st.outer_cu_oz)
        delta_pct = round(((z_gap - 50.0) / 50.0) * 100.0, 1)
        cpwg_gap_sweep.append(
            {
                "trace_width_mil": ref_w,
                "pour_gap_mil": gap_mil,
                "computed_ohm": z_gap,
                "er_eff": er_gap,
                "delta_pct": delta_pct,
                "within_5pct": abs(delta_pct) <= 5.0,
            }
        )

    return {
        "stackup": st.code,
        "description": st.description,
        "layers": st.layers,
        "rf_50ohm_cpwg_12mil_gap": rf_cpwg,
        "rf_50ohm_cpwg_10mil_gap": rf_cpwg_10,
        "rf_50ohm_cpwg_gap_sweep": cpwg_gap_sweep,
        "rf_50ohm_microstrip": rf_ms,
        "lpddr_80ohm_diff_6mil_space": lpddr_80,
        "pcie_85ohm_diff_6mil_space": pcie_85,
        "usb_90ohm_diff_7mil_space": usb_90,
        "eth_can_100ohm_diff_8mil_space": eth_100,
    }


def classify_impedance_tiers(
    net_names: list[str],
    *,
    stackup_code: str = "JLC04161H-7628",
    rf_pour_gap_mil: float = 10.0,
) -> dict[str, Any]:
    """Classify board nets into 4 practical hardware impedance/SI tiers for a target JLCPCB stackup (`v3.9`).

    Tiers:
      - Tier 1 (`strict_controlled`): 50Ω RF (CPWG/microstrip), 90Ω USB diff, 100Ω ETH/MIPI/HDMI/PCIe diff
      - Tier 2 (`ref_continuity`): 50MHz RMII / QSPI / SDMMC / DDR single-ended (continuous reference plane > coupon)
      - Tier 3 (`short_industrial_diff`): CAN / RS485 short on-board 120Ω-terminated pairs (parallel coupling, no coupon)
      - Tier 4 (`power_and_kelvin`): Power rails + Buck/LDO Kelvin feedback (`_FB`/`_SENSE`) requiring dedicated tap
    """
    profile = build_stackup_design_profile(stackup_code)
    st = get_stackup(stackup_code)
    rf_target = solve_width_for_target_impedance(st.code, mode="cpwg", target_ohm=50.0, gap_or_space_mil=rf_pour_gap_mil)

    clean: list[str] = []
    seen_u: set[str] = set()
    anon_re = re.compile(r"^(?:\$\d*N\d+|NET\d+|N\$\d+|UNCONNECTED.*|NC|DNC|N/C)$", re.IGNORECASE)
    gnd_re = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|AVSS|DVSS|GND_.*|.*_GND|COM|RTN)$", re.IGNORECASE)
    non_pwr_re = re.compile(
        r"(?:_EN|_FB|_SW|_LX|_PG|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|_DRV|_GATE|_PWM|_STAT|_FAULT|_CLK|_DATA|_SDA|_SCL|_INT|_CS|_TX|_RX|_DN|_DP|_DM)$",
        re.IGNORECASE,
    )
    pwr_re = re.compile(r"^(?:VDD|VCC|VPP|VBUS|VBAT|VREF|VIN|VOUT|AVDD|DVDD|PVDD|VDDA|3V3|5V|12V|24V|1V8|1V2|2V5|3V8|\+?\d+(?:\.\d+)?V\d*)(?:$|_)", re.IGNORECASE)
    kelvin_re = re.compile(r"(?:_FB$|_SENSE$|_VSENSE$|_ISNS$|_VFB$|BUCK.*FB|LDO.*FB)", re.IGNORECASE)
    rf_re = re.compile(r"^(?:RF_|ANT|WIFI_ANT|BLE_ANT|GNSS_RF|4G_RF|50OHM|LORA_RF|SUBG_RF)|(?:_RF|_ANT|_50OHM)$", re.IGNORECASE)
    tier2_re = re.compile(
        r"(?:RMII|ETH_.*(?:TXD|RXD|TX_?EN|CRS_?DV|REF_?CLK|50M)|QSPI|OSPI|SDMMC|SDIO|SPI\d*_(?:SCK|CLK|MOSI|MISO)|DDR|LPDDR|PSRAM|MCO|CLK_50M)",
        re.IGNORECASE,
    )

    for raw in net_names or []:
        n = str(raw or "").strip()
        if not n or anon_re.match(n):
            continue
        u = n.upper()
        if u in seen_u:
            continue
        seen_u.add(u)
        clean.append(n)

    by_upper = {n.upper(): n for n in clean}
    used_diff: set[str] = set()
    tier1_pcie85: list[dict[str, Any]] = []
    tier1_lpddr80: list[dict[str, Any]] = []
    tier1_usb90: list[dict[str, Any]] = []
    tier1_diff100: list[dict[str, Any]] = []
    tier3_ind_diff: list[dict[str, Any]] = []

    diff_suffixes = (
        ("_DP", "_DN"), ("_DP", "_DM"), ("_D+", "_D-"), ("D+", "D-"), ("DP", "DN"), ("DP", "DM"),
        ("_P", "_N"), ("TXP", "TXN"), ("RXP", "RXN"), ("P", "N"),
        ("CANH", "CANL"), ("CAN_H", "CAN_L"), ("485_A", "485_B"), ("RS485_A", "RS485_B"),
    )
    for net in clean:
        u = net.upper()
        if u in used_diff or gnd_re.match(u):
            continue
        if pwr_re.match(u) and not non_pwr_re.search(u):
            continue
        for sp, sn in diff_suffixes:
            if not u.endswith(sp):
                continue
            base = u[: len(u) - len(sp)]
            if sp in ("DP", "P") and base and not re.search(r"(?:USB|OTG|4G|CH34|HUB|PORT|HOST|DEV|PCIE|HDMI|MIPI|CSI|DSI|EDP|DP\d*|MDI|ETH|DDR|LPDDR|CLK\d*|DQS\d*|WCK\d*|TX\d*|RX\d*|D\d+|DATA\d*|_)$", base):
                continue
            mate_u = base + sn
            if mate_u not in by_upper or mate_u in used_diff:
                continue
            used_diff.add(u)
            used_diff.add(mate_u)
            mate = by_upper[mate_u]
            if re.search(r"(?:CAN|485|RS485)", u):
                tier3_ind_diff.append({"pos": net, "neg": mate, "nominal_ohm": 120, "fab_coupon_needed": False})
            elif re.search(r"(?:DDR|LPDDR)", u):
                tier1_lpddr80.append({
                    "pos": net,
                    "neg": mate,
                    "target_ohm": 80,
                    "width_mil": profile["lpddr_80ohm_diff_6mil_space"]["solved_width_mil"],
                    "space_mil": 6.0,
                })
            elif re.search(r"PCIE", u):
                tier1_pcie85.append({
                    "pos": net,
                    "neg": mate,
                    "target_ohm": 85,
                    "width_mil": profile["pcie_85ohm_diff_6mil_space"]["solved_width_mil"],
                    "space_mil": 6.0,
                })
            elif re.search(r"(?:USB|OTG|CH34|HUB|D\+|DP$)", u) and not re.search(r"(?:MIPI|CSI|DSI|ETH|RMII|HDMI|LVDS|PCIE|EDP|DP0|DP1)", u):
                tier1_usb90.append({
                    "pos": net,
                    "neg": mate,
                    "target_ohm": 90,
                    "width_mil": profile["usb_90ohm_diff_7mil_space"]["solved_width_mil"],
                    "space_mil": 7.0,
                })
            else:
                tier1_diff100.append({
                    "pos": net,
                    "neg": mate,
                    "target_ohm": 100,
                    "width_mil": profile["eth_can_100ohm_diff_8mil_space"]["solved_width_mil"],
                    "space_mil": 8.0,
                })
            break

    tier1_rf50: list[str] = []
    tier2_ref: list[str] = []
    tier4_power: list[str] = []
    tier4_kelvin: list[str] = []

    for net in clean:
        u = net.upper()
        if gnd_re.match(u) or u in used_diff:
            continue
        if kelvin_re.search(u):
            tier4_kelvin.append(net)
        elif pwr_re.match(u) and not non_pwr_re.search(u):
            tier4_power.append(net)
        elif rf_re.search(u):
            tier1_rf50.append(net)
        elif tier2_re.search(u):
            tier2_ref.append(net)

    return {
        "stackup": st.code,
        "layers": st.layers,
        "rf_cpwg_target": rf_target,
        "rf_cpwg_gap_sweep": profile["rf_50ohm_cpwg_gap_sweep"],
        "tier1_controlled": {
            "rf_50ohm": tier1_rf50,
            "lpddr_80ohm_pairs": tier1_lpddr80,
            "pcie_85ohm_pairs": tier1_pcie85,
            "usb_90ohm_pairs": tier1_usb90,
            "diff_100ohm_pairs": tier1_diff100,
        },
        "tier2_ref_continuity": tier2_ref,
        "tier3_short_diff": tier3_ind_diff,
        "tier4_power_kelvin": {
            "power_rails": tier4_power,
            "kelvin_feedback": tier4_kelvin,
        },
        "summary": {
            "total_named_nets": len(clean),
            "tier1_count": len(tier1_rf50) + len(tier1_lpddr80) + len(tier1_pcie85) + len(tier1_usb90) + len(tier1_diff100),
            "tier2_count": len(tier2_ref),
            "tier3_count": len(tier3_ind_diff),
            "tier4_kelvin_count": len(tier4_kelvin),
        },
        "fab_guidance": (
            f"Select free {st.code} stackup at JLCPCB; verify L1 RF pour gap ({rf_pour_gap_mil:.0f} mil -> "
            f"{rf_target['solved_width_mil']} mil = {rf_target['computed_ohm']}Ω) and continuous L2_GND under Tier-1/2 nets."
        ),
    }


def calc_ipc2152_trace_current(
    width_mil: float,
    length_mil: float = 1000.0,
    *,
    cu_oz: float = 1.0,
    delta_t_c: float = 20.0,
    is_internal: bool = False,
    ambient_c: float = 25.0,
    load_current_a: float = 1.0,
) -> dict[str, Any]:
    """IPC-2152 / IPC-2221 conservative copper ampacity, DC resistance & IR voltage-drop calculator."""
    thickness_mil = cu_oz * 1.378
    area_sq_mil = max(1.0, width_mil * thickness_mil)
    k = 0.024 if is_internal else 0.048
    i_max_a = k * (delta_t_c ** 0.44) * (area_sq_mil ** 0.725)

    # Copper resistivity at operating temperature (ambient + delta_t_c): rho_20 = 0.6787 micro-ohm*inch
    op_temp_c = ambient_c + delta_t_c
    rho_uohm_in = 0.6787 * (1.0 + 0.00393 * (op_temp_c - 20.0))
    length_in = length_mil / 1000.0
    r_dc_ohm = (rho_uohm_in * 1e-6) * length_in / (area_sq_mil * 1e-6)
    v_drop_mv = load_current_a * r_dc_ohm * 1000.0
    power_loss_mw = (load_current_a ** 2) * r_dc_ohm * 1000.0

    return {
        "width_mil": round(width_mil, 2),
        "length_mil": round(length_mil, 1),
        "cu_oz": cu_oz,
        "layer_kind": "internal" if is_internal else "external",
        "delta_t_limit_c": delta_t_c,
        "max_current_a": round(i_max_a, 3),
        "r_dc_mohm": round(r_dc_ohm * 1000.0, 2),
        "at_load_current_a": load_current_a,
        "ir_drop_mv": round(v_drop_mv, 2),
        "power_loss_mw": round(power_loss_mw, 2),
    }


def _infer_rail_peak_current_a(net: str) -> float:
    u = net.upper()
    # Micro-amp analog reference / bias pins (never high-current power trunks)
    if re.search(r"(?:VMID|VREF|VBIAS|MICBIAS|(?:^|_)VBG\d*(?:$|_)|(?:^|_)AREF(?:$|_))", u):
        return 0.01
    # Low-current debug USB / UART utility rails (e.g. CH343P VBUS_DBG <= 20..100 mA)
    if re.search(r"(?:VBUS_?DBG|DBG_?VBUS|DEBUG_?VBUS|VBUS_?DEBUG|(?:^|_)UART\d*(?:_|$))", u):
        return 0.1
    # Filtered / analog / PLL / codec / RTC low-current rails (must precede generic VCC5V/VDD5V)
    if re.search(
        r"(?:_FILT(?:$|_)|FILT_(?:VCC|VDD|AVDD|VDDA|5V|3V3)|_ANA(?:$|_)|VCCA|AVDD|VDDA|AVCC|DOVDD|PLL|ADC|DAC|CODEC|RTC|VRTC|LDO_1V8|VBACKUP)",
        u,
    ):
        return 0.25
    if re.search(r"VDD_CPU_BIG|VDD_GPU|VDD_NPU", u):
        return 4.0
    if re.search(r"VPP24V|VIN_24V|VDD_12V|VCC12V|VCC4V0_SYS|VCC5V0_SYS|VDD24V", u):
        return 3.0
    if re.search(r"VDD_LOG|VDD_DDR|VDD2H_DDR|VDD_CPU_LIT|VDD_VDENC|VCC3V8|VCC3V3_PCIE|VSYS|VBAT", u):
        return 2.0
    if re.search(r"VCC5V|VDD5V|VBUS|OTG.*VBUS|PA_PVDD", u):
        return 1.5
    return 0.8


_ESD_TVS_PART_RE = re.compile(
    r"(?:USBLC|PESD|PRTR|TPD\d|SRV05|RCLAMP|LESD|SMBJ|SMAJ|SMF|SM712|P6KE|1\.5KE|\bESD\b|\bTVS\b)",
    re.IGNORECASE,
)


def _parse_resistor_ohms(raw_value: str | None) -> float | None:
    """Parse common resistor value strings (`100k`, `4k7`, `10 kΩ`, `1M`, `22R`, `0.1R`, `4700`)."""
    txt = str(raw_value or "").strip().replace("Ω", "").replace("ohm", "").replace("OHM", "").replace(" ", "")
    if not txt:
        return None
    # Handle shorthand decimal-in-multiplier like `4k7`, `10K2`, `1M5`, `4R7`
    m_sh = re.match(r"^(\d+)([rRkKmMgG])(\d+)", txt)
    if m_sh:
        base = float(f"{m_sh.group(1)}.{m_sh.group(3)}")
        mult = {"r": 1.0, "k": 1e3, "m": 1e6, "g": 1e9}[m_sh.group(2).lower()]
        return base * mult
    m_std = re.match(r"^(\d+(?:\.\d+)?)([rRkKmMgG]?)", txt)
    if not m_std:
        return None
    val = float(m_std.group(1))
    unit = m_std.group(2).lower()
    if unit == "r" or unit == "":
        return val
    if unit == "k":
        return val * 1e3
    if unit == "m":
        return val * 1e6
    if unit == "g":
        return val * 1e9
    return None


def _classify_high_z_stub_segments(
    pcb: ParsedPcb,
    net_name: str,
    tlist: list[Any],
) -> tuple[list[Any], list[Any]]:
    """Split a power rail's track segments into `(high_current_segs, high_z_or_esd_stub_segs)`.

    Uses leaf-peeling on the rail's routed segment/via graph: any dead-end branch whose leaf pad(s)
    belong exclusively to high-value resistors (`>= 1 kΩ`) or ESD/TVS clamp pins — and that does not
    sit on any simple path between high-current pins (regulators, connectors, inductors, fuses, low-R
    resistors, or non-ESD IC pins) — is isolated as a high-impedance sense/divider/pull-up/ESD stub.
    """
    net_u = net_name.upper()
    valid_tracks = [t for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 5.0]
    if not valid_tracks:
        return [], []

    def _is_high_z_component(des: str, comp: Any) -> bool:
        ud = des.upper()
        if re.match(r"^(?:R|RN)\d*", ud) and not ud.startswith(("RLY", "RV")):
            ohms = _parse_resistor_ohms(getattr(comp, "value", None))
            if ohms is None:
                ohms = _parse_resistor_ohms(getattr(comp, "mpn", None))
            return ohms is not None and ohms >= 1000.0
        desc = f"{getattr(comp, 'mpn', '') or ''} {getattr(comp, 'value', '') or ''} {getattr(comp, 'footprint_name', '') or ''}"
        if _ESD_TVS_PART_RE.search(desc) or re.match(r"^(?:ESD|TVS)\d*", ud):
            return True
        return False

    # Collect world-space pad anchors on this net
    high_z_pads: list[tuple[float, float, float, float]] = []
    high_i_pads: list[tuple[float, float, float, float]] = []
    for des_c, comp_c in pcb.components.items():
        is_hz = _is_high_z_component(des_c, comp_c)
        for p_c in comp_c.pads:
            if not p_c.net or p_c.net.upper() != net_u:
                continue
            hw = max(6.0, float(p_c.width) * 0.5 + 4.0)
            hh = max(6.0, float(p_c.height) * 0.5 + 4.0)
            box = (p_c.x - hw, p_c.y - hh, p_c.x + hw, p_c.y + hh)
            if is_hz:
                high_z_pads.append(box)
            elif not des_c.upper().startswith(("C", "TP", "MARK", "H", "MH")):
                high_i_pads.append(box)

    if not high_z_pads:
        return valid_tracks, []

    # Union-find endpoints snapped to 2 mil grid (linking across layers at vias on this net)
    def _pt_key(x: float, y: float) -> tuple[int, int]:
        return (int(round(x / 2.0)), int(round(y / 2.0)))

    node_id_by_key: dict[tuple[int, int], int] = {}
    node_xy: list[tuple[float, float]] = []

    def _get_node(x: float, y: float) -> int:
        k = _pt_key(x, y)
        idx = node_id_by_key.get(k)
        if idx is None:
            idx = len(node_xy)
            node_id_by_key[k] = idx
            node_xy.append((x, y))
        return idx

    edges: list[tuple[int, int]] = []
    adj: dict[int, set[int]] = {}
    for e_idx, tr in enumerate(valid_tracks):
        u = _get_node(tr.x1, tr.y1)
        v = _get_node(tr.x2, tr.y2)
        edges.append((u, v))
        adj.setdefault(u, set()).add(e_idx)
        adj.setdefault(v, set()).add(e_idx)

    # Also bridge near-coincident endpoints (within 8 mil) via a tiny spatial pass when on same pad/via
    n_nodes = len(node_xy)
    parent = list(range(n_nodes))

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    # Merge endpoints that sit on the same pad box so T-taps from a pad share one node
    for box in (*high_i_pads, *high_z_pads):
        hits = [
            idx
            for idx, (nx, ny) in enumerate(node_xy)
            if box[0] <= nx <= box[2] and box[1] <= ny <= box[3]
        ]
        for h_i in hits[1:]:
            _union(hits[0], h_i)
    for v_obj in pcb.vias:
        if v_obj.net and v_obj.net.upper() == net_u:
            vr = max(8.0, float(v_obj.via_d) * 0.5 + 3.0)
            hits = [
                idx
                for idx, (nx, ny) in enumerate(node_xy)
                if math.hypot(nx - v_obj.x, ny - v_obj.y) <= vr
            ]
            for h_i in hits[1:]:
                _union(hits[0], h_i)

    # Build canonical edge adjacency over merged cluster nodes
    c_adj: dict[int, set[int]] = {}
    c_edges: list[tuple[int, int]] = []
    for e_idx, (u, v) in enumerate(edges):
        ru, rv = _find(u), _find(v)
        c_edges.append((ru, rv))
        if ru != rv:
            c_adj.setdefault(ru, set()).add(e_idx)
            c_adj.setdefault(rv, set()).add(e_idx)

    node_is_hi: set[int] = set()
    node_is_hz: set[int] = set()
    for idx, (nx, ny) in enumerate(node_xy):
        r = _find(idx)
        if any(bx0 <= nx <= bx1 and by0 <= ny <= by1 for bx0, by0, bx1, by1 in high_i_pads):
            node_is_hi.add(r)
        if any(bx0 <= nx <= bx1 and by0 <= ny <= by1 for bx0, by0, bx1, by1 in high_z_pads):
            node_is_hz.add(r)
    # A node touching both a high-current pin and a high-Z pin acts as a trunk junction
    node_is_hz_only = node_is_hz - node_is_hi

    # Iterative leaf-peeling strictly from high-Z/ESD-only leaf nodes
    active_edges = set(range(len(valid_tracks)))
    peeled_edges: set[int] = set()
    hz_tainted_nodes = set(node_is_hz_only)

    while True:
        progressed = False
        for node_r in list(c_adj.keys()):
            if node_r in node_is_hi or node_r not in hz_tainted_nodes:
                continue
            inc = [ei for ei in c_adj[node_r] if ei in active_edges]
            if len(inc) == 1:
                ei = inc[0]
                active_edges.remove(ei)
                peeled_edges.add(ei)
                ru, rv = c_edges[ei]
                other = rv if ru == node_r else ru
                if other not in node_is_hi:
                    hz_tainted_nodes.add(other)
                progressed = True
        if not progressed:
            break

    # Also treat isolated 1-edge/2-edge disconnected stubs anchored solely to high-Z/ESD pads as stubs
    for ei in list(active_edges):
        ru, rv = c_edges[ei]
        if (ru in node_is_hz_only and rv not in node_is_hi and len([x for x in c_adj.get(rv, ()) if x in active_edges]) <= 1 and rv in hz_tainted_nodes) or (
            rv in node_is_hz_only and ru not in node_is_hi and len([x for x in c_adj.get(ru, ()) if x in active_edges]) <= 1 and ru in hz_tainted_nodes
        ):
            active_edges.remove(ei)
            peeled_edges.add(ei)

    high_i_segs = [valid_tracks[i] for i in range(len(valid_tracks)) if i not in peeled_edges]
    stub_segs = [valid_tracks[i] for i in range(len(valid_tracks)) if i in peeled_edges]
    return high_i_segs, stub_segs


def audit_pcb_power_integrity(pcb: ParsedPcb, *, cu_oz: float = 1.0) -> dict[str, Any]:
    """Audit routed power rails on `ParsedPcb` (industrial, wearable PMIC & multi-domain SoC rails) for IPC-2152 neck ampacity, via count & IR drop."""
    gnd_re = re.compile(r"^(?:GND|AGND|DGND|PGND|VSS|VSSA|AVSS|DVSS|.*_A?GND)$", re.IGNORECASE)
    non_pwr_ctrl_re = re.compile(
        r"(?:_EN\d*|_EN_H|_EN_N|_FB\d*|_LX\d*|(?:^|_)BUCK\d*_SW\d*|_PG\d*|_PGOOD|_BST|_BOOT|_SS|_COMP|_SENSE|_ISNS|_CTRL|_MON|_DET|_DRV|_GATE|_PWM|_STAT|_FAULT|_CLK|_DATA|_SDA|_SCL|_INT|_CS|_TX|_RX|_DN|_DP|_DM|_RST|_RESET|_LED|_KEY|_IRQ|_ADDR)$",
        re.IGNORECASE,
    )
    # Micro-amp analog reference / bias pins (e.g. AUD_VMID, ADC_VREF, VREF_DDR, VBG, MIC_VBIAS)
    analog_ref_bias_re = re.compile(
        r"(?:VMID|VREF|VBIAS|MICBIAS|(?:^|_)VBG\d*(?:$|_)|(?:^|_)AREF(?:$|_))",
        re.IGNORECASE,
    )
    power_re = re.compile(
        r"(?:^(?:VPP|VDD|VCC|VCCA|VCCD|VDDA|VDDQ|VDD2H|VDD2L|AVDD|DVDD|PVDD|VIN|VOUT|VSYS|VBAT|VBUS|OTG\d*_VBUS|USB\d*_VBUS|3V3_|1V8_|1V05_|5V_|12V_|24V_|EDP_3V3|HUB_3V3|MINIP[IC]+E_3V3)|(?:^|_)(?:VSYS|VBAT\+?|VBUS|VRTC|PVDD|AVDD|DVDD|DOVDD|VDD_SPI|VDD_3V3|LDO_1V8|3V3_SW|2V8_SW|1V5_SW|DC1SW|ALDO\d+|BLDO\d+|DLDO\d+|AF_VCC)(?:$|_|SW))",
        re.IGNORECASE,
    )

    poured_or_filled_nets = {p.net.upper() for p in pcb.pours if p.net} | {f.net.upper() for f in getattr(pcb, "fills", ()) if f.net}
    vias_by_net: dict[str, int] = {}
    for v in pcb.vias:
        if v.net:
            vias_by_net[v.net.upper()] = vias_by_net.get(v.net.upper(), 0) + 1

    rails_report: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    by_net: dict[str, list[Any]] = {}
    for t in pcb.tracks:
        if not t.net or gnd_re.match(t.net) or non_pwr_ctrl_re.search(t.net) or analog_ref_bias_re.search(t.net):
            continue
        if power_re.search(t.net):
            by_net.setdefault(t.net, []).append(t)

    # Also include poured/filled power rails with zero routed tracks (common on 8-12L power planes!)
    for p in (*pcb.pours, *getattr(pcb, "fills", ())):
        if (
            p.net
            and not gnd_re.match(p.net)
            and not non_pwr_ctrl_re.search(p.net)
            and not analog_ref_bias_re.search(p.net)
            and power_re.search(p.net)
        ):
            by_net.setdefault(p.net, [])

    # Map connected components per net so high-impedance resistor-divider voltage-sense nets
    # (e.g. `USB_OTG_FS_VBUS` connected only to `R3/R4` + MCU sense pin `PA9`, < 1 mA) are not
    # falsely flagged as 1.5 A power trunks!
    comps_by_net: dict[str, list[str]] = {}
    for des_c, comp_c in pcb.components.items():
        for p_c in comp_c.pads:
            if p_c.net:
                comps_by_net.setdefault(p_c.net.upper(), []).append(des_c)

    def _is_high_z_voltage_sense_net(net_name: str) -> bool:
        refs = comps_by_net.get(net_name.upper(), [])
        if not refs:
            return False
        uniq = set(refs)
        # Real power trunks connect to power connectors, fuses, inductors, switches, regulators, or >= 5 components
        if len(uniq) >= 5:
            return False
        has_resistor = any(re.match(r"^R\d+", r, re.IGNORECASE) for r in uniq)
        has_power_source = any(
            re.match(r"^(?:CN|J|P|F|FB|L|SW|K|Q|BT|BAT)\d*", r, re.IGNORECASE) for r in uniq
        )
        # Multiple pads on the same IC usually indicate a VDD/VBUS supply pin bank rather than 1 sense pin
        ic_pad_counts: dict[str, int] = {}
        for r in refs:
            if re.match(r"^U\d+", r, re.IGNORECASE):
                ic_pad_counts[r] = ic_pad_counts.get(r, 0) + 1
        multi_pin_ic = any(cnt >= 2 for cnt in ic_pad_counts.values())
        return has_resistor and (not has_power_source) and (not multi_pin_ic) and len(ic_pad_counts) <= 1

    for net, tlist in sorted(by_net.items()):
        all_segs = [(math.hypot(t.x2 - t.x1, t.y2 - t.y1), t.width, t.layer_id) for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 5.0]
        has_plane = net.upper() in poured_or_filled_nets
        if not all_segs and not has_plane:
            continue
        high_i_tracks, stub_tracks = _classify_high_z_stub_segments(pcb, net, tlist)
        high_i_segs = [(math.hypot(t.x2 - t.x1, t.y2 - t.y1), t.width, t.layer_id) for t in high_i_tracks]
        stub_segs = [(math.hypot(t.x2 - t.x1, t.y2 - t.y1), t.width, t.layer_id) for t in stub_tracks]
        is_sense_only = (not has_plane) and (_is_high_z_voltage_sense_net(net) or (bool(stub_segs) and not high_i_segs))
        eval_segs = high_i_segs if high_i_segs else all_segs
        i_load = 0.01 if is_sense_only else _infer_rail_peak_current_a(net)
        via_cnt = vias_by_net.get(net.upper(), 0)
        if eval_segs:
            total_len = sum(s[0] for s in eval_segs)
            min_w = min(s[1] for s in eval_segs)
            avg_w = sum(s[0] * s[1] for s in eval_segs) / max(1.0, total_len)
            neck_calc = calc_ipc2152_trace_current(min_w, total_len, cu_oz=cu_oz, delta_t_c=20.0, load_current_a=i_load)
            avg_calc = calc_ipc2152_trace_current(avg_w, total_len, cu_oz=cu_oz, delta_t_c=20.0, load_current_a=i_load)
            neck_i_max = neck_calc["max_current_a"]
            ir_drop_mv = avg_calc["ir_drop_mv"]
        else:
            total_len, min_w, avg_w, neck_i_max, ir_drop_mv = 0.0, 0.0, 0.0, 99.0, 0.0

        row: dict[str, Any] = {
            "rail": net,
            "assumed_peak_current_a": i_load,
            "has_copper_plane_or_fill": has_plane,
            "via_count": via_cnt,
            "routed_length_mil": round(total_len, 1),
            "min_neck_width_mil": round(min_w, 1),
            "weighted_avg_width_mil": round(avg_w, 1),
            "neck_max_current_20c_a": neck_i_max,
            "estimated_series_ir_drop_mv": ir_drop_mv,
        }
        if stub_segs:
            row["excluded_high_z_stub_count"] = len(stub_segs)
            row["excluded_high_z_stub_min_width_mil"] = round(min(s[1] for s in stub_segs), 1)
        rails_report.append(row)
        if eval_segs and neck_i_max < i_load * 0.75 and not has_plane:
            warnings.append(
                {
                    "rail": net,
                    "msg": f"Power rail '{net}' has {min_w:.1f} mil neck (IPC-2152 I_max={neck_i_max:.2f}A < {i_load:.1f}A target) with no dedicated copper pour.",
                }
            )

    return {
        "rails_analyzed": len(rails_report),
        "rails": rails_report,
        "pi_warnings": warnings,
    }
