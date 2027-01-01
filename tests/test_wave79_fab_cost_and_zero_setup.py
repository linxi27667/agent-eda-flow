"""Wave 7.9 Regression Suite: JLCPCB Free-Fab & SMT Cost Auditor + 30s Zero-Setup MCP Quickstart.

Covers:
  1. JLCPCB free-prototyping redlines (PASS <=100x100mm, oversized >100mm FAIL, 4L vs 6L small drill & VIPPO,
     fine trace spacing/width, blind/buried vias, castellated half-holes, gold fingers);
  2. SMT Extended Library (¥15/SKU), 1:1 Basic replacements, BOM defragmentation (multi-pkg & duplicate SKU),
     hand-solder THT identification, non-overlapping savings arithmetic;
  3. Double-sided vs Single-sided SMT detection from both PCB geometry and standalone BOM+CPL CSVs;
  4. Standalone Gerber.zip + BOM.csv + CPL.csv audit + real fixture `.eprj3` CLI `fab-cost --html --json`;
  5. Zero-CDN Swiss Monograph HTML report invariants + lossless `tapeout-signoff` integration;
  6. `init-mcp` 5-client configurator (claude/cursor/codex/antigravity/windsurf/all), default dry-run idempotency,
     `--apply` `.bak` backup & existing-server preservation;
  7. PyInstaller spec / portable bundle script validation + 47 MCP tools freeze check.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agent_eda_flow import mcp_server
from agent_eda_flow.cli import main as cli_main
from agent_eda_flow.eprj3_parser import ParsedPcb, PcbComponent, PcbPad, PcbTrack, PcbVia
from agent_eda_flow.fab_cost_audit import (
    audit_fab_cost,
    audit_fab_cost_from_parsed,
    render_fab_cost_html,
)
from agent_eda_flow.mcp_quickstart import (
    QUICKSTART_CLIENTS,
    init_mcp_quickstart,
    inspect_mcp_environment,
)
from agent_eda_flow.tapeout_signoff import export_golden_fab_bundle, run_tapeout_signoff_file

REPO_ROOT = Path(__file__).resolve().parent.parent
CASE2_FIXED = REPO_ROOT / "examples" / "case2-4layer-mcu-emc-audit" / "fixed_board"
CASE4_AFTER = REPO_ROOT / "examples" / "case4-4layer-industrial-signoff" / "after_signoff"
MM_TO_MIL = 1.0 / 0.0254


def _make_synthetic_pcb(
    *,
    width_mm: float = 60.0,
    height_mm: float = 40.0,
    layers: tuple[int, ...] = (1, 2, 15, 16),
    track_width_mil: float = 8.0,
    track_spacing_mil: float = 10.0,
    via_drill_mm: float = 0.30,
    via_od_mm: float = 0.60,
    via_type: str = "NORMAL",
    vip_on_signal_pad: bool = False,
    castellated: bool = False,
    gold_fingers: bool = False,
    double_sided: bool = False,
    components: dict[str, PcbComponent] | None = None,
) -> ParsedPcb:
    w_mil = width_mm * MM_TO_MIL
    h_mil = height_mm * MM_TO_MIL
    layer_dict = {lid: {"id": lid, "name": f"L{lid}"} for lid in layers}

    if components is None:
        r1 = PcbComponent(
            "c_r1", "R1", 1, 400.0, 400.0, 0.0,
            footprint_name="R0603", mpn="0603WAF1002T5E", lcsc="C25804", value="10k",
            pads=[
                PcbPad("1", "p1", "VCC3V3", 1, 370.0, 400.0, 32.0, 36.0),
                PcbPad("2", "p2", "SIG1", 1, 430.0, 400.0, 32.0, 36.0),
            ],
        )
        c1 = PcbComponent(
            "c_c1", "C1", 2 if double_sided else 1, 600.0, 400.0, 0.0,
            footprint_name="C0603", mpn="CC0603KRX7R9BB104", lcsc="C14663", value="100nF",
            pads=[
                PcbPad("1", "p3", "VCC3V3", 2 if double_sided else 1, 570.0, 400.0, 32.0, 36.0),
                PcbPad("2", "p4", "GND", 2 if double_sided else 1, 630.0, 400.0, 32.0, 36.0),
            ],
        )
        components = {"R1": r1, "C1": c1}

    if castellated:
        components["J_CAST"] = PcbComponent(
            "c_cast", "J1", 1, 0.0, 500.0, 0.0,
            footprint_name="CASTELLATED_2P", mpn="CAST", lcsc="", value="EDGE",
            pads=[
                PcbPad("1", "cp1", "SIG1", 12, 2.0, 400.0, 40.0, 40.0, hole_d=24.0, plated=True),
                PcbPad("2", "cp2", "GND", 12, 2.0, 500.0, 40.0, 40.0, hole_d=24.0, plated=True),
            ],
        )

    if gold_fingers:
        gf_pads = [
            PcbPad(str(i + 1), f"gf{i}", f"GF_{i}", 1, 300.0 + i * 50.0, 50.0, 28.0, 90.0)
            for i in range(8)
        ]
        components["J_EDGE"] = PcbComponent(
            "c_gf", "J2", 1, 500.0, 50.0, 0.0,
            footprint_name="EDGE_PAD_8P", mpn="EDGE", lcsc="", value="EDGE",
            pads=gf_pads,
        )

    pitch = track_width_mil + track_spacing_mil
    tracks = [
        PcbTrack("t1", "SIG1", 1, 300.0, 700.0, 900.0, 700.0, track_width_mil),
        PcbTrack("t2", "SIG2", 1, 300.0, 700.0 + pitch, 900.0, 700.0 + pitch, track_width_mil),
    ]

    vias = [
        PcbVia(
            "v1", "GND", 800.0, 800.0,
            hole_d=via_drill_mm * MM_TO_MIL,
            via_d=via_od_mm * MM_TO_MIL,
            via_type=via_type,
        )
    ]
    if vip_on_signal_pad:
        vias.append(
            PcbVia(
                "v_vip", "SIG1", 430.0, 400.0,
                hole_d=via_drill_mm * MM_TO_MIL,
                via_d=via_od_mm * MM_TO_MIL,
            )
        )

    return ParsedPcb(
        title="SynthBoard",
        uuid="00001111222233334444555566667777",
        board_bbox=(0.0, 0.0, w_mil, h_mil),
        board_outline=[(0.0, 0.0), (w_mil, 0.0), (w_mil, h_mil), (0.0, h_mil)],
        cutouts=[],
        layers=layer_dict,
        nets={"VCC3V3", "GND", "SIG1", "SIG2"},
        components=components,
        tracks=tracks,
        vias=vias,
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )


def test_wave79_free_coupon_pass_on_standard_4l_board():
    pcb = _make_synthetic_pcb(width_mm=80.0, height_mm=60.0, layers=(1, 2, 15, 16))
    rep = audit_fab_cost_from_parsed(pcb, solder_mask_color="matte_black")
    assert rep["free_coupon_eligible"] is True
    assert rep["free_coupon_verdict"] == "PASS"
    assert rep["pcb_redlines"]["estimated_pcb_fab_cny_range"] == [0.0, 0.0]
    assert rep["smt_audit"]["basic_lines"] == 2
    assert rep["smt_audit"]["extended_lines"] == 0
    assert rep["assembly_sides"]["smt_sides"] == "single_sided_top"


def test_wave79_free_coupon_fails_over_100x100mm_and_reports_shrink_savings():
    pcb = _make_synthetic_pcb(width_mm=118.5, height_mm=104.0, layers=(1, 2, 15, 16))
    rep = audit_fab_cost_from_parsed(pcb)
    assert rep["free_coupon_eligible"] is False
    assert rep["free_coupon_verdict"] == "FAIL"
    assert "FREE_SIZE_LIMIT" in rep["pcb_redlines"]["free_coupon_blockers"]
    size_chk = next(c for c in rep["pcb_redlines"]["checks"] if c["code"] == "FREE_SIZE_LIMIT")
    assert size_chk["status"] == "FAIL"
    assert "18.5" in size_chk["advice"] and "4.0" in size_chk["advice"]
    assert rep["cost_estimate"]["pcb_fab_cny_range"][0] > 0.0
    assert any(a["id"] == "PCB_FREE_SIZE_LIMIT" for a in rep["savings_plan"])


def test_wave79_drill_vippo_trace_and_specialty_surcharge_rules():
    # 4L with 0.20mm drill + signal VIPPO -> BOTH FAIL on 4L
    pcb_4l_tight = _make_synthetic_pcb(
        layers=(1, 2, 15, 16), via_drill_mm=0.20, via_od_mm=0.40, vip_on_signal_pad=True
    )
    rep_4l = audit_fab_cost_from_parsed(pcb_4l_tight)
    assert rep_4l["free_coupon_eligible"] is False
    assert "MIN_DRILL_THRESHOLD" in rep_4l["pcb_redlines"]["free_coupon_blockers"]
    assert "VIA_IN_PAD_RULE" in rep_4l["pcb_redlines"]["free_coupon_blockers"]

    # 6L <=100x100mm with 0.20mm drill + signal VIPPO -> BOTH PASS under 6L free coupon!
    pcb_6l_vip = _make_synthetic_pcb(
        layers=(1, 2, 15, 16, 17, 18), via_drill_mm=0.20, via_od_mm=0.36, vip_on_signal_pad=True
    )
    rep_6l = audit_fab_cost_from_parsed(pcb_6l_vip)
    assert rep_6l["free_coupon_eligible"] is True
    assert "6L" in rep_6l["free_coupon_tier"]

    # Sub-3.5 mil trace + blind via + castellated + gold fingers -> all trigger FAIL blockers
    pcb_extreme = _make_synthetic_pcb(
        track_width_mil=3.0,
        track_spacing_mil=3.0,
        via_type="BLIND",
        castellated=True,
        gold_fingers=True,
    )
    rep_ext = audit_fab_cost_from_parsed(pcb_extreme)
    blockers = set(rep_ext["pcb_redlines"]["free_coupon_blockers"])
    assert {"NO_BLIND_BURIED_VIAS", "MIN_TRACE_WIDTH_SPACING", "SPECIALTY_TRIGGERS"} <= blockers


def test_wave79_smt_extended_basic_swap_defragmentation_and_tht_detection(tmp_path: Path):
    bom_csv = tmp_path / "BOM.csv"
    bom_csv.write_text(
        "\n".join(
            [
                "Comment,Designator,Footprint,LCSC Part Name,Quantity",
                "10k,R1 R2,R0603,C9991001,2",        # Extended -> Basic swap C25804 (0603)
                "10k,R3,R0402,C9991002,1",           # Extended -> Basic swap C25744 (0402) + multi-pkg frag with R1/R2
                "100nF,C1 C2,C0603,C14663,2",        # Basic
                "100nF,C3,C0603,C9992001,1",         # Extended duplicate SKU same pkg as C1/C2
                "4.7uF,C4,C0603,C9993001,1",         # Extended -> Basic swap C19666
                "3.92k,R4,R0603,C9994001,1",         # Extended non-basic value (first)
                "3.92k,R5,R0402,C9994002,1",         # Extended non-basic value (multi-pkg frag -> extra ¥15 defrag!)
                "AMS1117-3.3,U1,SOT-223,C9995001,1", # Extended active -> Basic swap C6186
                "HDR_2x5,J1,HDR-TH_10P-P2.54,C124375,1",  # THT hand-solder
            ]
        ),
        encoding="utf-8",
    )
    cpl_csv = tmp_path / "CPL.csv"
    cpl_csv.write_text(
        "\n".join(
            [
                "Designator,Mid X,Mid Y,Layer,Rotation",
                "R1,10mm,10mm,Top,0",
                "R2,15mm,10mm,Top,0",
                "R3,20mm,10mm,Top,0",
                "C1,25mm,10mm,Top,0",
                "C2,30mm,10mm,Top,0",
                "C3,35mm,10mm,Top,0",
                "C4,40mm,10mm,Top,0",
                "R4,45mm,10mm,Top,0",
                "R5,50mm,10mm,Bottom,0",   # 1 lonely SMT on Bottom -> double-sided trigger!
                "U1,55mm,10mm,Top,0",
            ]
        ),
        encoding="utf-8",
    )
    rep = audit_fab_cost(bom_path=bom_csv, cpl_path=cpl_csv, extended_fee_cny=15.0)
    smt = rep["smt_audit"]
    asm = rep["assembly_sides"]

    assert smt["basic_lines"] == 1
    assert smt["extended_lines"] == 7
    assert smt["hand_solder_lines"] == 1
    assert smt["estimated_extended_feeder_fee_cny"] == 105.0
    # Basic swaps found for R1/R2, R3, C3, C4, U1 (5 SKUs -> ¥75)
    assert len(smt["basic_swap_candidates"]) == 5
    # Defragmentation detects 10k (0402/0603), 100nF (duplicate C0603), 3.92k (0402/0603)
    assert len(smt["bom_defragmentations"]) == 3
    # Non-double-counted savings check: BOM_DEFRAGMENT only counts 3.92k's 1 un-claimed extended SKU (¥15)!
    defrag_act = next(a for a in rep["savings_plan"] if a["id"] == "BOM_DEFRAGMENT")
    assert defrag_act["estimated_saving_cny_min"] == 15.0
    swap_act = next(a for a in rep["savings_plan"] if a["id"] == "SMT_BASIC_SWAPS")
    assert swap_act["estimated_saving_cny_min"] == 75.0
    # Double-sided detection catches lonely Bottom part R5
    assert asm["is_double_sided"] is True
    assert asm["minority_side"] == "Bottom"
    assert asm["minority_side_refs"] == ["R5"]
    assert any(a["id"] == "SMT_SINGLE_SIDE" for a in rep["savings_plan"])


def test_wave79_gerber_zip_plus_real_fixture_cli_and_zero_cdn_html(tmp_path: Path, capsys):
    # 1. Export real Gerber.zip + BOM + CPL from Case 2 fixture and audit standalone bundle
    bundle = export_golden_fab_bundle(CASE2_FIXED, tmp_path / "fab_bundle")
    rep_gerber = audit_fab_cost(
        gerber_path=Path(bundle["gerber_zip"]),
        bom_path=Path(bundle["bom_csv"]),
        cpl_path=Path(bundle["cpl_csv"]),
    )
    assert rep_gerber["free_coupon_verdict"] == "PASS"
    assert rep_gerber["pcb_redlines"]["layer_count"] == 4
    assert rep_gerber["pcb_redlines"]["board_width_mm"] is not None
    assert rep_gerber["pcb_redlines"]["board_width_mm"] <= 100.0

    # 2. Run CLI `agent-eda fab-cost` directly on real fixture .eprj3 with `--html` & `--json`
    html_file = tmp_path / "case2_fab_cost.html"
    rc = cli_main(["fab-cost", "--path", str(CASE2_FIXED), "--html", str(html_file), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agent-eda-flow/fab-cost-audit/v1"
    assert payload["free_coupon_verdict"] == "PASS"
    assert html_file.is_file()

    html_txt = html_file.read_text(encoding="utf-8")
    # Zero external CDN links & zero thick border-left crescent hooks
    assert not re.search(
        r"https?://(fonts\.googleapis\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)",
        html_txt,
        re.IGNORECASE,
    )
    assert not re.search(r"border-left\s*:\s*[3-9]px\s+solid", html_txt, re.IGNORECASE)
    assert "100 x 100 mm FREE LIMIT" in html_txt
    assert render_fab_cost_html(payload).startswith("<!DOCTYPE html>")


def test_wave79_tapeout_signoff_lossless_fab_cost_integration():
    rep = run_tapeout_signoff_file(CASE4_AFTER, lvs_only=True)
    assert "fab_cost" in rep
    assert rep["fab_cost"]["free_coupon_verdict"] == "PASS"
    assert rep["summary"]["fab_cost_free_coupon"] == "PASS"
    assert isinstance(rep["summary"]["fab_cost_potential_savings_cny_range"], list)


def test_wave79_init_mcp_five_clients_dry_run_and_apply_with_bak(tmp_path: Path, capsys):
    # Pre-seed existing Cursor JSON and Codex TOML configs to test preservation + .bak creation
    cursor_cfg = tmp_path / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
    cursor_orig = json.dumps({"mcpServers": {"keep-me": {"command": "node", "args": ["a.js"]}}}, indent=2)
    cursor_cfg.write_text(cursor_orig, encoding="utf-8")

    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_orig = 'model = "gpt-5"\n\n[mcp_servers.keep_toml]\ncommand = "echo"\nargs = ["hi"]\n'
    codex_cfg.write_text(codex_orig, encoding="utf-8")

    # 1. Environment doctor
    doc = inspect_mcp_environment(repo_root=REPO_ROOT, probe_ports=False)
    assert doc["python"]["meets_311"] is True
    assert doc["recommended_entry"]["command"]
    assert "mcp" in doc["recommended_entry"]["args"]

    # 2. Default dry-run across all 5 clients MUST NOT modify or create any file on disk
    dry1 = init_mcp_quickstart("all", home_dir=tmp_path, repo_root=REPO_ROOT, probe_ports=False)
    dry2 = init_mcp_quickstart("all", home_dir=tmp_path, repo_root=REPO_ROOT, probe_ports=False)
    assert dry1["ok"] is True and dry1["dry_run"] is True and dry1["applied"] is False
    assert [c["client"] for c in dry1["clients"]] == list(QUICKSTART_CLIENTS)
    assert [c["snippet"] for c in dry1["clients"]] == [c["snippet"] for c in dry2["clients"]]
    assert cursor_cfg.read_text(encoding="utf-8") == cursor_orig
    assert codex_cfg.read_text(encoding="utf-8") == codex_orig
    assert not (tmp_path / ".claude.json").exists()
    assert not (tmp_path / ".gemini" / "antigravity" / "mcp_config.json").exists()
    assert not (tmp_path / ".codeium" / "windsurf" / "mcp_config.json").exists()

    # Every JSON snippet parses cleanly; Codex snippet is valid TOML block
    for cfg in dry1["clients"]:
        if cfg["format"] == "json":
            parsed_snip = json.loads(cfg["snippet"])
            assert "agent-eda-flow" in parsed_snip["mcpServers"]
        else:
            assert "[mcp_servers.agent-eda-flow]" in cfg["snippet"]

    # 3. `--apply` writes all 5 configs, creates .bak for pre-existing ones, and preserves servers
    applied = init_mcp_quickstart("all", apply=True, home_dir=tmp_path, repo_root=REPO_ROOT, probe_ports=False)
    assert applied["ok"] is True and applied["applied"] is True and applied["dry_run"] is False
    assert (tmp_path / ".cursor" / "mcp.json.bak").read_text(encoding="utf-8") == cursor_orig
    assert (tmp_path / ".codex" / "config.toml.bak").read_text(encoding="utf-8") == codex_orig

    cursor_after = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert "keep-me" in cursor_after["mcpServers"]
    assert "agent-eda-flow" in cursor_after["mcpServers"]
    assert (tmp_path / ".claude.json").is_file()
    assert (tmp_path / ".gemini" / "antigravity" / "mcp_config.json").is_file()
    assert (tmp_path / ".codeium" / "windsurf" / "mcp_config.json").is_file()

    # Re-applying Codex TOML stays idempotent (single section)
    init_mcp_quickstart("codex", apply=True, home_dir=tmp_path, repo_root=REPO_ROOT, probe_ports=False)
    codex_after = codex_cfg.read_text(encoding="utf-8")
    assert codex_after.count("[mcp_servers.agent-eda-flow]") == 1
    assert "[mcp_servers.keep_toml]" in codex_after

    # 4. CLI `init-mcp` defaults to dry-run
    rc = cli_main(["init-mcp", "--client", "windsurf", "--no-port-probe", "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["ok"] is True and cli_out["dry_run"] is True
    assert cli_out["clients"][0]["client"] == "windsurf"


def test_wave79_packaging_assets_and_frozen_hard_gates():
    import ast

    spec_p = REPO_ROOT / "packaging" / "pyinstaller_agent_eda.spec"
    entry_p = REPO_ROOT / "packaging" / "pyinstaller_entry.py"
    ps1_p = REPO_ROOT / "packaging" / "build_portable_bundle.ps1"
    assert spec_p.is_file() and entry_p.is_file() and ps1_p.is_file()
    ast.parse(spec_p.read_text(encoding="utf-8"))
    ast.parse(entry_p.read_text(encoding="utf-8"))

    # 47 MCP tools strictly frozen & AGENTS.md <= 8192 B
    assert len(mcp_server.TOOLS) == 47
    assert (REPO_ROOT / "AGENTS.md").stat().st_size <= 8192


def test_wave79_gerber_pour_outline_stroke_exclusion_and_gerber_vippo_parity(tmp_path: Path):
    """Verify RS-274X pour-border strokes (3.0mil after G37*) never trigger false fine-trace FAIL,
    and standalone Gerber+Excellon detects 4L SMD via-in-pad with exact parity to `.eprj3`."""
    import zipfile

    # Build a minimal 4-layer Gerber.zip:
    # - Outline: 50 x 40 mm
    # - TopLayer: 1 filled pour polygon (G36..G37) stroked with D10 (0.0762mm = 3.0mil) + 1 real trace D11 (0.1524mm = 6.0mil)
    #   + 1 SMD rectangular pad D12 (1.2x3.5mm) at (20,20) + 1 normal circular via ring D13 (0.60mm) at (30,20)
    # - BottomLayer: matching circular via ring D13 at (30,20) (normal via, NOT VIPPO!)
    # - Inner1/Inner2: solid pours stroked with D10 (3.0mil)
    # - Drill: 2 plated 0.305mm vias at (20,20) [VIPPO inside SMD pad!] and (30,20) [normal via]
    gko = "\n".join(
        [
            "%FSLAX45Y45*%",
            "%MOMM*%",
            "%ADD10C,0.10000*%",
            "G54D10*",
            "G01X0Y0D02*",
            "X5000000Y0D01*",
            "X5000000Y4000000D01*",
            "X0Y4000000D01*",
            "X0Y0D01*",
            "M02*",
        ]
    )
    gtl = "\n".join(
        [
            "%FSLAX45Y45*%",
            "%MOMM*%",
            "%ADD10C,0.07620*%",  # 3.0 mil pour-outline aperture
            "%ADD11C,0.15240*%",  # 6.0 mil real copper trace
            "%ADD12R,1.20000X3.50000*%",  # SMD pad
            "%ADD13C,0.60000*%",  # standard via annular ring
            "G36*",
            "G01X100000Y100000D02*",
            "X1000000Y100000D01*",
            "X1000000Y1000000D01*",
            "X100000Y1000000D01*",
            "X100000Y100000D01*",
            "G37*",
            "G54D10*",  # pour border stroke along exact G36/G37 vertices -> MUST be ignored as trace!
            "G01X100000Y100000D02*",
            "X1000000Y100000D01*",
            "X1000000Y1000000D01*",
            "G54D11*",  # real 6.0 mil routed trace
            "G01X1500000Y1500000D02*",
            "X2500000Y1500000D01*",
            "G54D12*",
            "X2000000Y2000000D03*",  # SMD pad at (20, 20)
            "G54D13*",
            "X3000000Y2000000D03*",  # Normal via ring at (30, 20)
            "M02*",
        ]
    )
    gbl = "\n".join(
        [
            "%FSLAX45Y45*%",
            "%MOMM*%",
            "%ADD13C,0.60000*%",
            "G54D13*",
            "X3000000Y2000000D03*",
            "M02*",
        ]
    )
    ginner = "\n".join(
        [
            "%FSLAX45Y45*%",
            "%MOMM*%",
            "%ADD10C,0.07620*%",
            "G36*",
            "G01X200000Y200000D02*",
            "X4800000Y200000D01*",
            "X4800000Y3800000D01*",
            "X200000Y3800000D01*",
            "X200000Y200000D01*",
            "G37*",
            "G54D10*",
            "G01X200000Y200000D02*",
            "X4800000Y200000D01*",
            "M02*",
        ]
    )
    drl = "\n".join(
        [
            "M48",
            "METRIC,TZ",
            "T01C0.305",
            "%",
            "T01",
            "X20.000Y20.000",
            "X30.000Y20.000",
            "M30",
        ]
    )
    gz = tmp_path / "Gerber_4L_PourStroke.zip"
    with zipfile.ZipFile(gz, "w") as zf:
        zf.writestr("Gerber_BoardOutlineLayer.GKO", gko)
        zf.writestr("Gerber_TopLayer.GTL", gtl)
        zf.writestr("Gerber_BottomLayer.GBL", gbl)
        zf.writestr("Gerber_InnerLayer1.G1", ginner)
        zf.writestr("Gerber_InnerLayer2.G2", ginner)
        zf.writestr("Drill_PTH_Through.DRL", drl)

    rep = audit_fab_cost(gerber_path=gz)
    pcb_r = rep["pcb_redlines"]
    assert pcb_r["layer_count"] == 4
    assert pcb_r["min_track_width_mil"] == 6.0  # 3.0 mil pour-outline strokes excluded!
    trace_chk = next(c for c in pcb_r["checks"] if c["code"] == "MIN_TRACE_WIDTH_SPACING")
    assert trace_chk["status"] == "PASS"
    assert pcb_r["vip_signal_count"] == 1  # caught via at (20,20) inside SMD pad, ignored normal via at (30,20)!
    assert pcb_r["free_coupon_verdict"] == "FAIL"
    assert pcb_r["free_coupon_blockers"] == ["VIA_IN_PAD_RULE"]


def test_wave79_6l_size_tiers_green_mask_min_size_and_standard_smt_floor():
    """Verify 6L <=50x50mm dual-region golden tier vs 50~100mm domestic tier, 6L green-only mask,
    <10mm min-size FAIL, and Standard SMT floor on 6L / 0201 boards."""
    # 1. 6L <=50x50mm green -> PASS with 6l_le_50x50mm tier
    pcb_6l_50 = _make_synthetic_pcb(
        width_mm=40.0, height_mm=30.0, layers=(1, 2, 15, 16, 17, 18), via_drill_mm=0.20, via_od_mm=0.36, double_sided=True
    )
    rep_50 = audit_fab_cost_from_parsed(pcb_6l_50, solder_mask_color="green")
    assert rep_50["free_coupon_eligible"] is True
    assert rep_50["pcb_redlines"]["free_coupon_size_tier"] == "6l_le_50x50mm"
    assert "50×50mm" in rep_50["free_coupon_tier"]
    # 6L double-sided stays Standard SMT even after single-side consolidation (saves ¥60~100, NOT ¥100~180 economic!)
    assert rep_50["assembly_sides"]["requires_standard_smt"] is True
    assert rep_50["assembly_sides"]["smt_process_tier"] == "standard_double_sided"
    assert rep_50["assembly_sides"]["double_sided_extra_cny_range"] == [60.0, 100.0]
    assert "降级为单面经济型" not in rep_50["assembly_sides"]["advice"]

    # 2. 6L 86x58mm green -> PASS with 6l_50_to_100mm domestic tier (explicitly flags exceeding global 50x50mm $2 tier)
    pcb_6l_86 = _make_synthetic_pcb(
        width_mm=86.0, height_mm=58.0, layers=(1, 2, 15, 16, 17, 18), via_drill_mm=0.20, via_od_mm=0.36
    )
    rep_86 = audit_fab_cost_from_parsed(pcb_6l_86, solder_mask_color="green")
    assert rep_86["free_coupon_eligible"] is True
    assert rep_86["pcb_redlines"]["free_coupon_size_tier"] == "6l_50_to_100mm"
    assert "超海外50×50mm" in rep_86["free_coupon_tier"]
    # 6L single-sided still uses Standard single-sided SMT floor [110, 180]
    assert rep_86["assembly_sides"]["smt_process_tier"] == "standard_single_sided"
    assert rep_86["assembly_sides"]["estimated_smt_assembly_base_cny_range"] == [110.0, 180.0]

    # 3. 6L matte_black -> FAIL FREE_LAYER_STACK (6L domestic free coupon requires green mask)
    rep_6l_blk = audit_fab_cost_from_parsed(pcb_6l_50, solder_mask_color="matte_black")
    assert rep_6l_blk["free_coupon_eligible"] is False
    assert "FREE_LAYER_STACK" in rep_6l_blk["pcb_redlines"]["free_coupon_blockers"]

    # 4. Tiny <10mm board -> FAIL FREE_SIZE_LIMIT (under_10mm)
    pcb_tiny = _make_synthetic_pcb(width_mm=8.0, height_mm=25.0, layers=(1, 2))
    rep_tiny = audit_fab_cost_from_parsed(pcb_tiny)
    assert rep_tiny["free_coupon_eligible"] is False
    assert rep_tiny["pcb_redlines"]["free_coupon_size_tier"] == "under_10mm"
    assert "FREE_SIZE_LIMIT" in rep_tiny["pcb_redlines"]["free_coupon_blockers"]


def test_wave79_dnp_mechanical_resurrection_hybrid_usbc_and_slot_thresholds(tmp_path: Path):
    """Verify mechanical/fiducial/test-point/DNP rows are NEVER resurrected as PART_N or billed ¥15,
    hybrid SMD+TH USB-C / SMD PH2.0 stay SMT, and 0.60mm plated USB-C slots (x8) pass cleanly."""
    bom_csv = tmp_path / "BOM.csv"
    bom_csv.write_text(
        "\n".join(
            [
                "Comment,Designator,Footprint,Manufacturer Part,LCSC Part Name,Quantity",
                "Mark-Point,MARK1 MARK2 MARK3,Mark-Point-1mm,Mark-Point,,3",
                "M2.5-PTH,MH1 MH2 MH3 MH4,MountingHole_2.7mm_M2.5_Pad,MountingHole-M2.5,,4",
                "TP_3V3,TP_3V3 TP_SWDIO,TestPoint_1mm,TestPoint,,2",
                "M3-Hole,H1,SMD_BD5.0-L5.0-D3.0,M3-H3.2mm,C9900022860,1",
                "10pF_DNP,C47 C48,C0603,CL10C100JB8NNNC,C1634,2",
                "0R_DNP,R18,R0402,0402WGF0000TCE,C17168,1",
                "={Manufacturer Part},J1,USB-C_SMD-TYPE-C-31-M-12_1,TYPE-C-31-M-12,C165948,1",
                "PH2.0,J8,CONN-SMD_C2842697,PH2.0 卧贴连接器 2P,C2842697,1",
                "FPC,J9,,AFC01-S20FCA-00,C262667,1",
                "RJ45,J12,RJ45-TH_HR911105A,HR911105A,C12074,1",
                "100nF,C1,C0402,CL05B104KO5NNNC,C1525,1",
            ]
        ),
        encoding="utf-8",
    )
    cpl_csv = tmp_path / "CPL.csv"
    cpl_csv.write_text(
        "\n".join(
            [
                "Designator,Footprint,Mid X,Mid Y,Layer,Rotation,SMD",
                "J1,USB-C_SMD-TYPE-C-31-M-12_1,10mm,10mm,Top,0,No",  # EasyEDA Pro marks hybrid USB-C SMD=No!
                "J8,CONN-SMD_C2842697,20mm,10mm,Top,0,Yes",
                "J9,FPC-SMD_P0.5-20P,30mm,10mm,Top,0,Yes",
                "J12,RJ45-TH_HR911105A,40mm,10mm,Top,0,No",
                "C1,C0402,50mm,10mm,Top,0,Yes",
            ]
        ),
        encoding="utf-8",
    )
    rep = audit_fab_cost(bom_path=bom_csv, cpl_path=cpl_csv)
    smt = rep["smt_audit"]
    assert smt["missing_lcsc_lines"] == 0
    assert smt["basic_lines"] == 1
    assert smt["extended_lines"] == 3  # J1, J8, J9 are ALL SMT!
    assert smt["hand_solder_lines"] == 1  # ONLY J12 is THT!
    assert smt["total_placements"] == 5
    assert all(not ln["value"].startswith("={") for ln in smt["bom_lines"])

    # Verify 8 standard 0.60mm plated USB-C shield slots PASS (no false surcharge), while 0.40mm plated slot WARNs
    usbc_slots = [
        PcbPad(str(i + 1), f"s{i}", "GND", 12, 300.0 + i * 80.0, 200.0, 40.0, 70.0, hole_d=23.62, hole_w=51.2, hole_h=23.62, hole_type="SLOT", plated=True)
        for i in range(8)
    ]
    comps = {
        "J1": PcbComponent("cj1", "J1", 1, 500.0, 200.0, 0.0, footprint_name="USB-C-SMD_TYPE-C-16PIN-2MD-073", mpn="TYPE-C", lcsc="C2765186", value="={Manufacturer Part}", pads=usbc_slots + [PcbPad("A1", "sa1", "GND", 1, 400.0, 240.0, 12.0, 35.0)]),
        "C47": PcbComponent("cc47", "C47", 1, 800.0, 400.0, 0.0, footprint_name="C0603", mpn="CL10C100JB8NNNC", lcsc="C1634", value="10pF_DNP", add_into_bom=True, pads=[PcbPad("1", "p1", "SIG1", 1, 780.0, 400.0, 30.0, 34.0)]),
        "MARK_TL": PcbComponent("cmk", "MARK_TL", 1, 200.0, 200.0, 0.0, footprint_name="Mark-Point-1mm", mpn="Mark-Point", lcsc="", value="", add_into_bom=True, pads=[PcbPad("1", "pm", "", 1, 200.0, 200.0, 39.4, 39.4)]),
    }
    pcb_slots = _make_synthetic_pcb(components=comps)
    rep_slots = audit_fab_cost_from_parsed(pcb_slots)
    spec_chk = next(c for c in rep_slots["pcb_redlines"]["checks"] if c["code"] == "SPECIALTY_TRIGGERS")
    assert spec_chk["status"] == "PASS"
    assert rep_slots["smt_audit"]["excluded_dnp_count"] == 1
    assert rep_slots["smt_audit"]["excluded_mechanical_count"] == 1
    assert rep_slots["smt_audit"]["total_placements"] == 1


def test_wave79_catalog_c21189_c21190_c0g_hv_cap_defrag_and_dda_long_diagonal_spacing(tmp_path: Path):
    """Verify C21189(0R)/C21190(1k) basic-swap accuracy, C0G/NP0 dielectric & 2kV/50V HV cap safety,
    DDA spacing on long diagonal traces (>400 AABB cells), and deduplicated rotated-pad VIPPO."""
    bom_csv = tmp_path / "BOM_Safety.csv"
    bom_csv.write_text(
        "\n".join(
            [
                "Comment,Designator,Footprint,Manufacturer Part,LCSC Part Name,Quantity",
                "0R,R1,R0603,RC0603JR-070RL,C9990001,1",          # Extended 0R 0603 -> MUST suggest C21189 (NOT C21190!)
                "1k,R2,R0603,RC0603FR-071KL,C9990002,1",          # Extended 1k 0603 -> MUST suggest C21190 (NOT C21189!)
                "15pF/C0G,C1,C0402,C0402C0G150J500NTB,C115610,1", # Extended C0G -> matches C1548 (C0G Basic!)
                "220pF/C0G,C2,C0603,CL10C221JB8NNNC,C27675,1",    # Extended C0G -> MUST NOT swap to X7R C1603!
                "BSS138,Q1,SOT-23-3,BSS138,C193019,1",            # Extended BSS138 -> matches C78284 (Basic!)
                "1nF/2kV,C10,C1206,1206B102K202NT,C9196,1",       # 2kV Ethernet isolation cap (Basic)
                "1nF/50V,C11,C0603,CL10B102KB8NNNC,C1588,1",      # 50V logic cap (Basic) -> MUST NOT merge with 2kV C9196!
                "10uF/50V,C12,C1206,CL31A106KBHNNNE,C13585,1",    # 50V bulk cap (Basic)
                "10uF/10V,C13,C0603,CL10A106KP8NNNC,C19702,1",    # 10V logic cap (Basic) -> MUST NOT merge with 50V C13585!
            ]
        ),
        encoding="utf-8",
    )
    rep = audit_fab_cost(bom_path=bom_csv)
    swaps_by_lcsc = {s["current_lcsc"]: s["suggested_basic_lcsc"] for s in rep["smt_audit"]["basic_swap_candidates"]}
    assert swaps_by_lcsc["C9990001"] == "C21189"
    assert swaps_by_lcsc["C9990002"] == "C21190"
    assert swaps_by_lcsc["C115610"] == "C1548"
    assert swaps_by_lcsc["C193019"] == "C78284"
    assert "C27675" not in swaps_by_lcsc  # C0G protected from X7R swap!
    # Neither 1nF (2kV vs 50V) nor 10uF (50V vs 10V) should appear as mergeable defrag groups!
    defrag_vals = [d["value"] for d in rep["smt_audit"]["bom_defragmentations"]]
    assert not any("1nF" in v or "10uF" in v for v in defrag_vals)

    # Long diagonal tracks (> 400 AABB cells: 1500x1500 mil = 3600 cells) separated by 3.0 mil edge-to-edge
    # Plus 2 vias inside same pad C10.2 -> deduplicated label `C10.2×2`
    pcb_diag = _make_synthetic_pcb(width_mm=80.0, height_mm=80.0, layers=(1, 2, 15, 16))
    # Parallel 45-deg lines: w=6 mil, center perp distance = 9.0 mil -> edge gap = 3.0 mil (< 3.5 mil FAIL!)
    # Perpendicular shift for 45-deg line = (9/sqrt(2), -9/sqrt(2)) = (6.364, -6.364)
    pcb_diag.tracks = [
        PcbTrack("td1", "BUS_A", 1, 100.0, 100.0, 1600.0, 1600.0, 6.0),
        PcbTrack("td2", "BUS_B", 1, 106.364, 93.636, 1606.364, 1593.636, 6.0),
    ]
    pcb_diag.components["C10"] = PcbComponent(
        "cc10", "C10", 1, 500.0, 500.0, 0.0, footprint_name="CAP-SMD", mpn="CAP", lcsc="C14663", value="47uF",
        pads=[PcbPad("2", "pc2", "GND", 1, 500.0, 500.0, 48.0, 136.0, pad_local_w=136.0, pad_local_h=48.0, pad_angle=90.0)],
    )
    pcb_diag.vias = [
        PcbVia("vv1", "GND", 490.0, 470.0, hole_d=12.0, via_d=24.0),
        PcbVia("vv2", "GND", 510.0, 470.0, hole_d=12.0, via_d=24.0),
    ]
    rep_diag = audit_fab_cost_from_parsed(pcb_diag)
    assert rep_diag["pcb_redlines"]["min_trace_spacing_mil"] == 3.0
    assert "MIN_TRACE_WIDTH_SPACING" in rep_diag["pcb_redlines"]["free_coupon_blockers"]
    vip_chk = next(c for c in rep_diag["pcb_redlines"]["checks"] if c["code"] == "VIA_IN_PAD_RULE")
    assert vip_chk["status"] == "FAIL"
    assert "C10.2×2" in vip_chk["measured"]

