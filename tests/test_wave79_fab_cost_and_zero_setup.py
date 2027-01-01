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
