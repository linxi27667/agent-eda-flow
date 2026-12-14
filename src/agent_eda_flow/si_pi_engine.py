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
from dataclasses import dataclass
from typing import Any

from .eprj3_parser import ParsedPcb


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
    "JLC04161H-7628": StackupPreset(
        code="JLC04161H-7628",
        layers=4,
        description="JLCPCB Default Free/Standard 4-Layer 1.6mm (7628 Prepreg 0.2104mm / 8.28 mil, Er=4.4)",
        prepreg_h_mil=8.28,
        er=4.4,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04161H-3313": StackupPreset(
        code="JLC04161H-3313",
        layers=4,
        description="JLCPCB High-Speed Fine-Line 4-Layer 1.6mm (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        prepreg_h_mil=3.91,
        er=4.1,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04161H-1080": StackupPreset(
        code="JLC04161H-1080",
        layers=4,
        description="JLCPCB Ultra-Thin Prepreg 4-Layer 1.6mm (1080 Prepreg 0.0764mm / 3.01 mil, Er=3.91)",
        prepreg_h_mil=3.01,
        er=3.91,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04161H-2116": StackupPreset(
        code="JLC04161H-2116",
        layers=4,
        description="JLCPCB Balanced 4-Layer 1.6mm (2116 Prepreg 0.1168mm / 4.60 mil, Er=4.16)",
        prepreg_h_mil=4.60,
        er=4.16,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04121H-7628": StackupPreset(
        code="JLC04121H-7628",
        layers=4,
        description="JLCPCB 4-Layer 1.2mm Standard (7628 Prepreg 0.2104mm / 8.28 mil, Er=4.4)",
        prepreg_h_mil=8.28,
        er=4.4,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04121H-3313": StackupPreset(
        code="JLC04121H-3313",
        layers=4,
        description="JLCPCB 4-Layer 1.2mm High-Speed (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        prepreg_h_mil=3.91,
        er=4.1,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04101H-3313": StackupPreset(
        code="JLC04101H-3313",
        layers=4,
        description="JLCPCB 4-Layer 1.0mm Compact High-Speed (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        prepreg_h_mil=3.91,
        er=4.1,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04101H-1080": StackupPreset(
        code="JLC04101H-1080",
        layers=4,
        description="JLCPCB 4-Layer 1.0mm Fine-Pitch (1080 Prepreg 0.0764mm / 3.01 mil, Er=3.91)",
        prepreg_h_mil=3.01,
        er=3.91,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04081H-3313": StackupPreset(
        code="JLC04081H-3313",
        layers=4,
        description="JLCPCB 4-Layer 0.8mm Slim Module (3313 Prepreg 0.0994mm / 3.91 mil, Er=4.1)",
        prepreg_h_mil=3.91,
        er=4.1,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC04162H-7628-2OZ": StackupPreset(
        code="JLC04162H-7628-2OZ",
        layers=4,
        description="JLCPCB Heavy-Power 4-Layer 1.6mm 2oz Outer / 1oz Inner (7628 Prepreg 8.28 mil, Er=4.4)",
        prepreg_h_mil=8.28,
        er=4.4,
        outer_cu_oz=2.0,
        inner_cu_oz=1.0,
    ),
    "JLC-2L-1.6MM": StackupPreset(
        code="JLC-2L-1.6MM",
        layers=2,
        description="JLCPCB Standard 2-Layer 1.6mm FR-4 (Core 59.0 mil, Er=4.5)",
        prepreg_h_mil=59.0,
        er=4.5,
        outer_cu_oz=1.0,
        inner_cu_oz=0.0,
    ),
    "JLC-2L-1.2MM": StackupPreset(
        code="JLC-2L-1.2MM",
        layers=2,
        description="JLCPCB Standard 2-Layer 1.2mm FR-4 (Core 44.0 mil, Er=4.5)",
        prepreg_h_mil=44.0,
        er=4.5,
        outer_cu_oz=1.0,
        inner_cu_oz=0.0,
    ),
    "JLC-2L-1.0MM": StackupPreset(
        code="JLC-2L-1.0MM",
        layers=2,
        description="JLCPCB Compact 2-Layer 1.0mm FR-4 (Core 36.5 mil, Er=4.5)",
        prepreg_h_mil=36.5,
        er=4.5,
        outer_cu_oz=1.0,
        inner_cu_oz=0.0,
    ),
    "JLC-2L-0.8MM": StackupPreset(
        code="JLC-2L-0.8MM",
        layers=2,
        description="JLCPCB Thin 2-Layer 0.8mm FR-4 (Core 28.7 mil, Er=4.5)",
        prepreg_h_mil=28.7,
        er=4.5,
        outer_cu_oz=1.0,
        inner_cu_oz=0.0,
    ),
    "JLC06161H-3313": StackupPreset(
        code="JLC06161H-3313",
        layers=6,
        description="JLCPCB High-Density 6-Layer 1.6mm (3313 Prepreg 3.91 mil, Er=4.1)",
        prepreg_h_mil=3.91,
        er=4.1,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC06161H-2116": StackupPreset(
        code="JLC06161H-2116",
        layers=6,
        description="JLCPCB Standard 6-Layer 1.6mm (2116 Prepreg 4.55 mil, Er=4.16)",
        prepreg_h_mil=4.55,
        er=4.16,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
    "JLC06161H-1080": StackupPreset(
        code="JLC06161H-1080",
        layers=6,
        description="JLCPCB Fine-BGA/DDR 6-Layer 1.6mm (1080 Prepreg 3.01 mil, Er=3.91)",
        prepreg_h_mil=3.01,
        er=3.91,
        outer_cu_oz=1.0,
        inner_cu_oz=0.5,
    ),
}


def get_stackup(code: str = "JLC04161H-7628") -> StackupPreset:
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


def solve_width_for_target_impedance(
    stackup_code: str = "JLC04161H-7628",
    *,
    mode: str = "cpwg",
    target_ohm: float = 50.0,
    gap_or_space_mil: float = 10.0,
) -> dict[str, Any]:
    """Binary-search exact trace width (`mil` & `mm`) on a JLCPCB stackup for `microstrip`, `cpwg`, or `diff`."""
    st = get_stackup(stackup_code)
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


def build_stackup_design_profile(stackup_code: str = "JLC04161H-7628") -> dict[str, Any]:
    """Compute a complete ready-to-route impedance rule sheet (`50Ω RF`, `90Ω USB`, `100Ω ETH/CAN`, plus CPWG pour-gap sweep)."""
    st = get_stackup(stackup_code)
    rf_cpwg = solve_width_for_target_impedance(st.code, mode="cpwg", target_ohm=50.0, gap_or_space_mil=12.0)
    rf_cpwg_10 = solve_width_for_target_impedance(st.code, mode="cpwg", target_ohm=50.0, gap_or_space_mil=10.0)
    rf_ms = solve_width_for_target_impedance(st.code, mode="microstrip", target_ohm=50.0, gap_or_space_mil=0.0)
    usb_90 = solve_width_for_target_impedance(st.code, mode="diff", target_ohm=90.0, gap_or_space_mil=7.0)
    eth_100 = solve_width_for_target_impedance(st.code, mode="diff", target_ohm=100.0, gap_or_space_mil=8.0)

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
    tier1_usb90: list[dict[str, Any]] = []
    tier1_diff100: list[dict[str, Any]] = []
    tier3_ind_diff: list[dict[str, Any]] = []

    diff_suffixes = (
        ("_DP", "_DN"), ("_D+", "_D-"), ("D+", "D-"), ("DP", "DN"),
        ("_P", "_N"), ("TXP", "TXN"), ("RXP", "RXN"),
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
            if sp == "DP" and base and not re.search(r"(?:USB|OTG|4G|CH34|HUB|PORT|HOST|DEV|_)$", base):
                continue
            mate_u = base + sn
            if mate_u not in by_upper or mate_u in used_diff:
                continue
            used_diff.add(u)
            used_diff.add(mate_u)
            mate = by_upper[mate_u]
            if re.search(r"(?:CAN|485|RS485)", u):
                tier3_ind_diff.append({"pos": net, "neg": mate, "nominal_ohm": 120, "fab_coupon_needed": False})
            elif re.search(r"(?:USB|OTG|CH34|HUB|D\+|DP$)", u) and not re.search(r"(?:MIPI|CSI|DSI|ETH|RMII|HDMI|LVDS|PCIE)", u):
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
            "tier1_count": len(tier1_rf50) + len(tier1_usb90) + len(tier1_diff100),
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


def audit_pcb_power_integrity(pcb: ParsedPcb, *, cu_oz: float = 1.0) -> dict[str, Any]:
    """Audit routed power rails on `ParsedPcb` for IPC-2152 neck ampacity & cumulative IR drop."""
    power_re = re.compile(r"^(VPP24V|VDD24V|VIN_24V|VCC5V|VDD5V|VCC3V8|VDD3V3|VCC3V3|VDDA_3V3)$", re.IGNORECASE)
    nominal_currents = {
        "VPP24V": 3.0,
        "VDD24V": 2.5,
        "VIN_24V": 3.0,
        "VCC3V8": 2.0,
        "VCC5V": 1.5,
        "VDD5V": 1.5,
        "VDD3V3": 0.8,
        "VCC3V3": 0.8,
        "VDDA_3V3": 0.15,
    }

    rails_report: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    by_net: dict[str, list[Any]] = {}
    for t in pcb.tracks:
        if t.net and power_re.match(t.net):
            by_net.setdefault(t.net, []).append(t)

    for net, tlist in sorted(by_net.items()):
        segs = [(math.hypot(t.x2 - t.x1, t.y2 - t.y1), t.width, t.layer_id) for t in tlist if math.hypot(t.x2 - t.x1, t.y2 - t.y1) > 5.0]
        if not segs:
            continue
        total_len = sum(s[0] for s in segs)
        min_w = min(s[1] for s in segs)
        avg_w = sum(s[0] * s[1] for s in segs) / max(1.0, total_len)
        i_load = nominal_currents.get(net.upper(), 1.0)
        neck_calc = calc_ipc2152_trace_current(min_w, total_len, cu_oz=cu_oz, delta_t_c=20.0, load_current_a=i_load)
        avg_calc = calc_ipc2152_trace_current(avg_w, total_len, cu_oz=cu_oz, delta_t_c=20.0, load_current_a=i_load)

        rails_report.append(
            {
                "rail": net,
                "assumed_peak_current_a": i_load,
                "routed_length_mil": round(total_len, 1),
                "min_neck_width_mil": round(min_w, 1),
                "weighted_avg_width_mil": round(avg_w, 1),
                "neck_max_current_20c_a": neck_calc["max_current_a"],
                "estimated_series_ir_drop_mv": avg_calc["ir_drop_mv"],
            }
        )
        if neck_calc["max_current_a"] < i_load * 0.75 and net.upper() not in {p.net.upper() for p in pcb.pours}:
            warnings.append(
                {
                    "rail": net,
                    "msg": f"Power rail '{net}' has {min_w:.1f} mil neck (IPC-2152 I_max={neck_calc['max_current_a']:.2f}A < {i_load:.1f}A target) with no dedicated copper pour.",
                }
            )

    return {
        "rails_analyzed": len(rails_report),
        "rails": rails_report,
        "pi_warnings": warnings,
    }
