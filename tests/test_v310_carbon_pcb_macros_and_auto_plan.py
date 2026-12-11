"""v3.1 Carbon Hierarchical PCB Macro Layout, Auto-Net Relay HV Isolation, Keepout Idempotency & Auto-Plan Tests."""

from __future__ import annotations

import json
from pathlib import Path

from agent_eda_flow.board_plan import load_board_plan
from agent_eda_flow.eprj3_parser import (
    ParsedPcb,
    PcbComponent,
    PcbPad,
    load_project_docs,
    parse_container_text,
    parse_pcb_from_docs,
)
from agent_eda_flow.pcb_macros import (
    classify_relay_pads,
    collect_true_hv_nets_and_refs,
    score_pcb_layout,
    synthesize_carbon_board_plan,
)
from agent_eda_flow.pcb_placer import run_keepout_gen_file, run_pcb_place_file
from agent_eda_flow.pcb_writer import (
    CutoutSlotSpec,
    PcbPatch,
    RegionSpec,
    apply_patch_to_container_text,
)
from agent_eda_flow.sch_builder import build_schematic_from_spec


def _mock_comp(ref: str, mpn: str, x: float, y: float, pads: list[tuple[str, str, float, float]]) -> PcbComponent:
    p_objs = [PcbPad(num, f"p{i}", net, 1, x + dx, y + dy, 30.0, 30.0) for i, (num, net, dx, dy) in enumerate(pads)]
    xs = [p.x - 15.0 for p in p_objs] + [p.x + 15.0 for p in p_objs]
    ys = [p.y - 15.0 for p in p_objs] + [p.y + 15.0 for p in p_objs]
    return PcbComponent(
        comp_id=f"c_{ref}",
        designator=ref,
        layer_id=1,
        x=x,
        y=y,
        angle=0.0,
        mpn=mpn,
        pads=p_objs,
        bbox=(min(xs), min(ys), max(xs), max(ys)),
    )


def test_v310_relay_coil_vs_contact_immune_to_client_autonets() -> None:
    """EasyEDA Pro client auto-nets (`$2N14` coil sink vs `$2N15/$2N16` 220VAC contacts) must classify cleanly."""
    rly = _mock_comp(
        "RLY1", "HF32F-G/005-HS", 1000.0, 500.0,
        [("1", "VCC5V", -180.0, 80.0), ("2", "$2N14", -180.0, -80.0), ("3", "$2N15", 180.0, 80.0), ("4", "$2N16", 180.0, -80.0)],
    )
    uln = _mock_comp(
        "U19", "ULN2003", 500.0, 500.0,
        [("1", "MCU_RLY0", -100.0, 0.0), ("16", "$2N14", 100.0, 0.0), ("8", "GND", 0.0, -100.0), ("9", "VCC5V", 0.0, 100.0)],
    )
    cn = _mock_comp(
        "CN4", "WJ2EDGVC-5.08-02P", 1500.0, 500.0,
        [("1", "$2N15", 0.0, 100.0), ("2", "$2N16", 0.0, -100.0)],
    )
    pcb = ParsedPcb(
        title="PCB1",
        uuid="u1",
        board_bbox=(0.0, 0.0, 2000.0, 1000.0),
        board_outline=[(0.0, 0.0), (2000.0, 0.0), (2000.0, 1000.0), (0.0, 1000.0)],
        cutouts=[],
        layers={1: {"layerType": "TOP"}, 2: {"layerType": "BOTTOM"}, 15: {"layerType": "SIGNAL"}, 16: {"layerType": "SIGNAL"}},
        nets={"VCC5V", "GND", "$2N14", "$2N15", "$2N16", "MCU_RLY0"},
        components={"RLY1": rly, "U19": uln, "CN4": cn},
        tracks=[],
        vias=[],
        regions=[],
        pours=[],
        poured_count=0,
        silk_texts=[],
    )
    info = classify_relay_pads(pcb, "RLY1")
    assert info["coil_nets"] == {"VCC5V", "$2N14"}
    assert info["hv_nets"] == {"$2N15", "$2N16"}
    assert info["terminal"] == "CN4"
    assert info["drivers"] == ["U19"]

    hv_nets, hv_refs, rly_map = collect_true_hv_nets_and_refs(pcb)
    assert "$2N14" not in hv_nets
    assert {"$2N15", "$2N16"} <= hv_nets
    assert hv_refs == {"RLY1", "CN4"}
    assert "U19" not in hv_refs
    assert rly_map == {"RLY1": "CN4"}


def test_v310_pcb_writer_deduplicates_locked_auto_keepouts_and_slots() -> None:
    """Re-running keepout/slot generation replaces locked agent-eda regions/slots while preserving user-locked ones."""
    def _row(kind: str, rid: str, body: dict) -> str:
        return json.dumps({"type": kind, "id": rid, "ticket": 1}) + "||" + json.dumps(body) + "|\n"

    text = _row("DOCHEAD", "", {"docType": "PCB", "uuid": "pcb1"})
    text += _row("REGION", "r_auto", {"layerId": 1, "name": "XTAL_AN2867_L1_X1", "locked": True, "path": [], "prohibitType": ["COPPER"]})
    text += _row("REGION", "r_user", {"layerId": 1, "name": "USER_CUSTOM_ZONE", "locked": True, "path": [], "prohibitType": ["COPPER"]})
    text += _row("FILL", "s_auto", {"layerId": 12, "name": "HV_SLOT_MAIN", "locked": True, "path": []})

    patch = PcbPatch(
        clear_existing_regions=True,
        clear_existing_cutouts=True,
        regions=[RegionSpec(layer_id=1, polygon=[(0, 0), (10, 0), (10, 10), (0, 10)], prohibit_types=["COPPER"], name="XTAL_AN2867_L1_X1")],
        cutouts=[CutoutSlotSpec(polygon=[(0, 0), (63, 0), (63, 200), (0, 200)], name="HV_SLOT_MAIN")],
    )
    out = apply_patch_to_container_text(text, patch)
    recs = parse_container_text(out)[0].records
    regions = [body for _, kind, body in recs.values() if kind == "REGION"]
    slots = [body for _, kind, body in recs.values() if kind == "FILL" and body.get("layerId") == 12]
    assert sorted(r["name"] for r in regions) == ["USER_CUSTOM_ZONE", "XTAL_AN2867_L1_X1"]
    assert len(slots) == 1 and slots[0]["name"] == "HV_SLOT_MAIN"


def test_v310_carbon_hierarchical_layout_auto_plan_and_idempotent_keepouts(tmp_path: Path) -> None:
    """Multi-module industrial board reaches CARBON layout_score >= 92 with HV slots, 0 overlap & valid --auto-plan."""
    board_dir = tmp_path / "ind_v31_carbon"
    spec = {
        "schema": "agent-eda-flow/sch-spec/v1",
        "board_name": "IndCtrl_V31_Test",
        "preset": "carbon-a3",
        "board": {"width_mil": 6200, "height_mil": 4600, "layers": 4, "stackup": "JLC04161H-7628"},
        "sheets": ["01_Power", "02_MCU", "03_DI_DO_RLY"],
        "block_instances": [
            {"block_id": "ind.power.24v_surge_entry", "sheet": 1, "port_bindings": {"PROTECTED_24V": "VDD24V"}},
            {"block_id": "ind.power.buck_24v_5v_tps54360", "sheet": 1, "port_bindings": {"VIN_24V": "VDD24V", "VOUT_5V": "VCC5V"}},
            {"block_id": "ind.power.ldo_5v_3v3_1a_tlv1117lv", "sheet": 1, "port_bindings": {"VIN_5V": "VCC5V", "VOUT_3V3": "VDD3V3"}},
            {
                "block_id": "mcu.stm32h750vbt6_core_qspi",
                "sheet": 2,
                "unused_ports_nc": True,
                "pin_overrides": {
                    "STM32H750VBT6": {
                        "81": "MCU_DI0",
                        "82": "MCU_DI1",
                        "83": "MCU_DI2",
                        "84": "MCU_DI3",
                        "86": "MCU_RELAY0_EN",
                        "87": "MCU_RELAY1_EN",
                    }
                },
            },
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 0, "sheet": 3, "port_bindings": {"MCU_DI": "MCU_DI0"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 1, "sheet": 3, "port_bindings": {"MCU_DI": "MCU_DI1"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 2, "sheet": 3, "port_bindings": {"MCU_DI": "MCU_DI2"}},
            {"block_id": "ind.io.di_24v_opto_el357n", "instance": 3, "sheet": 3, "port_bindings": {"MCU_DI": "MCU_DI3"}},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 0, "sheet": 3},
            {"block_id": "ind.io.relay_220vac_uln2003", "instance": 1, "sheet": 3},
        ],
    }
    sb = build_schematic_from_spec(spec, board_dir, use_client_lib=False)
    assert sb["ok"] is True

    # Auto-plan + compact resize succeeds with 0 overlap, 0 offboard, HV milled slots & CARBON layout score!
    pl = run_pcb_place_file(board_dir, seed=1, auto_resize_board=True, auto_plan=True)
    assert pl["ok"] is True, pl
    assert pl["layout_failures"] == []
    assert pl["violated_proximity"] == []
    assert Path(pl["auto_board_plan_path"]).is_file()
    bp = load_board_plan(Path(pl["auto_board_plan_path"]))
    assert len(bp.anchors) >= 3 and len(bp.proximity) >= 1

    sc = pl["layout_score"]
    assert sc["grade"] == "CARBON" and sc["score"] >= 92, sc
    assert sc["overlaps"] == 0 and sc["offboard"] == 0
    assert sc["hv_slots"] >= 1

    # Re-running keepout-gen must be 100% idempotent (zero region duplication!)
    pcb_after_place = parse_pcb_from_docs(load_project_docs(board_dir))
    reg_before = len(pcb_after_place.regions)
    ko = run_keepout_gen_file(board_dir)
    assert ko["ok"] is True
    pcb_after_ko = parse_pcb_from_docs(load_project_docs(board_dir))
    assert len(pcb_after_ko.regions) == reg_before
    assert score_pcb_layout(pcb_after_ko)["score"] >= 92
    assert len(synthesize_carbon_board_plan(pcb_after_ko)["anchors"]) >= 3


def test_v310_quality_gate_pcb_pin_net_accepts_strict_client_autonet_bijection(tmp_path: Path) -> None:
    """Verify quality_gate.py accepts strict 1-to-1 `$1N...` local auto-nets on PCB while rejecting collisions."""
    import hashlib

    from agent_eda_flow.quality_gate import audit_project_quality

    doc = tmp_path / "src.pdf"
    doc.write_bytes(b"%PDF-1.4\nfixture\n")
    sha = hashlib.sha256(doc.read_bytes()).hexdigest()
    fp = {
        "name": "RES_0603_FIXTURE",
        "pads": [[1, -32, 0, 24, 28], [2, 32, 0, 24, 28]],
        "outline": [-45, -18, 45, 18],
        "silks": [{"path": [-20, 25, "L", 20, 25], "width": 5}],
    }
    spec = {
        "board_name": "AutoNetBijection",
        "board": {"width_mil": 1600, "height_mil": 1200, "layers": 2},
        "sheets": ["01_Main"],
        "parts": [
            {"id": "R1", "mpn": "0603WAF1002T5E", "value": "10k", "lcsc": "C25804", "footprint": fp, "pins": {"1": "VCC3V3", "2": "LOCAL_A"}},
            {"id": "R2", "mpn": "0603WAF1002T5E", "value": "10k", "lcsc": "C25804", "footprint": fp, "pins": {"1": "LOCAL_A", "2": "LOCAL_B"}},
            {"id": "R3", "mpn": "0603WAF1002T5E", "value": "10k", "lcsc": "C25804", "footprint": fp, "pins": {"1": "LOCAL_B", "2": "GND"}},
            {"id": "C1", "mpn": "CC0603KRX7R9BB104", "value": "100nF", "lcsc": "C14663", "footprint": {**fp, "name": "CAP_0603_FIXTURE"}, "pins": {"1": "VCC3V3", "2": "GND"}},
        ],
        "quality": {
            "profile": "datasheet-v1",
            "sources": {"s": {"document": "Spec", "revision": "1", "url": "https://example.org/s.pdf", "file": str(doc), "sha256": sha}},
            "devices": {"R1": {"source": "s", "locator": "T1", "mpn": "0603WAF1002T5E", "pins": {"2": "LOCAL_A"}}},
            "direct_links": [["R1.2", "R2.1"]],
        },
    }
    proj = tmp_path / "proj"
    assert build_schematic_from_spec(spec, proj, use_client_lib=False, auto_hydrate=False)["ok"]
    pcb_file = next(proj.glob("pcb/*.epcb2"))
    orig = pcb_file.read_text(encoding="utf-8")

    # 1) Valid 1-to-1 client auto-net renaming (`LOCAL_A -> $1N24`, `LOCAL_B -> $1N25`) MUST PASS!
    pcb_file.write_text(orig.replace('"LOCAL_A"', '"$1N24"').replace('"LOCAL_B"', '"$1N25"'), encoding="utf-8")
    ok_rep = audit_project_quality(proj, require=True)
    assert ok_rep["ok"] is True, ok_rep["findings"]

    # 2) Colliding client auto-net (`LOCAL_A` AND `LOCAL_B` both mapped to `$1N24`) MUST FAIL!
    pcb_file.write_text(orig.replace('"LOCAL_A"', '"$1N24"').replace('"LOCAL_B"', '"$1N24"'), encoding="utf-8")
    bad_rep = audit_project_quality(proj, require=True)
    assert bad_rep["ok"] is False
    assert any(f["code"] == "PCB_PIN_NET" for f in bad_rep["findings"])


def test_v310_edge_connector_outward_angles_and_f407zet6_pinout() -> None:
    """Verify Carbon-PCB2 outward connector angles, diode SMA non-misclassification, and C36869 144-pin lookup."""
    from agent_eda_flow.eda_client_bridge import lcsc_get_pins
    from agent_eda_flow.pcb_macros import _edge_connector_angle, _is_connector_comp

    # 1. WJ2EDGVC-5.08 plug-in terminal: mating hood protrudes +Y at angle=0 -> NORTH=0, WEST=90, SOUTH=180, EAST=270
    wj = PcbComponent(
        comp_id="c_wj",
        designator="CN15",
        layer_id=1,
        x=0.0,
        y=0.0,
        angle=0.0,
        mpn="WJ2EDGVC-5.08-02P-14-00A",
        pads=[PcbPad("1", "p1", "N1", 12, -100.0, 0.0, 80.0, 80.0), PcbPad("2", "p2", "N2", 12, 100.0, 0.0, 80.0, 80.0)],
        bbox=(-237.4, -153.5, 240.0, 165.0),
    )
    assert _edge_connector_angle(wj, "NORTH") == 0.0
    assert _edge_connector_angle(wj, "WEST") == 90.0
    assert _edge_connector_angle(wj, "SOUTH") == 180.0
    assert _edge_connector_angle(wj, "EAST") == 270.0

    # 2. KH-SMA-K513-G48 RF SMA barrel protrudes +X at angle=0 -> WEST=180, EAST=0
    sma = PcbComponent(
        comp_id="c_sma",
        designator="JP2",
        layer_id=1,
        x=0.0,
        y=0.0,
        angle=0.0,
        mpn="KH-SMA-K513-G48",
        pads=[PcbPad("1", "p1", "RF", 12, 0.0, 0.0, 60.0, 60.0)],
        bbox=(-143.7, -143.7, 457.9, 143.7),
    )
    assert _edge_connector_angle(sma, "WEST") == 180.0
    assert _edge_connector_angle(sma, "EAST") == 0.0

    # 3. SS310SMA Schottky diode (DO-214AC/SMA package) MUST NOT be misclassified as an RF SMA connector!
    diode = _mock_comp("D7", "SS310SMA", 0.0, 0.0, [("1", "N1", -60.0, 0.0), ("2", "GND", 60.0, 0.0)])
    assert _is_connector_comp("D7", diode) is False

    # 4. STM32F407ZET6 (C36869) full 144-pin authoritative offline snapshot lookup
    f4 = lcsc_get_pins("C36869", live=False)
    assert f4["ok"] is True
    assert f4["mpn"] == "STM32F407ZET6"
    assert f4["pin_count"] == 144
