"""The manual editor compares component identity across SYS_LIB imports."""

import json
from types import SimpleNamespace

import pytest

from agent_eda_flow import manual_design as md


def footprint(uuid="a", *, width=12, ticket=1):
    return SimpleNamespace(
        uuid=uuid,
        doc_type="FOOTPRINT",
        records={
            "META": (ticket, "META", {"title": "TestPackage", "source": "SYS_LIB/test"}),
            "P1": (ticket + 1, "PAD", {"num": "1", "centerX": 5, "width": width}),
        },
    )


def identity(key, *docs):
    return md._bom_for_comparison(
        {"Designator": "C1", "FootprintName": key}, *md._library_footprints(docs)
    )


def test_reimported_document_uuid_is_not_a_package():
    a = identity("a", footprint())
    b = identity("b", footprint("b", ticket=9))
    assert a == b == identity("TestPackage", footprint())
    assert identity("unresolved", footprint()) != a
    assert a["FootprintName"] == "TestPackage"
    assert a != identity("a", footprint(width=11))
    with pytest.raises(ValueError, match="Ambiguous footprint"):
        identity("TestPackage", footprint(), footprint("b", width=11))


def test_failed_erc_reports_the_exact_pin_without_returning_a_candidate(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text('{"parts": []}', encoding="utf8")

    def fail(_name, args):
        report = md.Path(args[args.index("--report") + 1])
        error = {"id": "E001", "ref": "U7", "pin": "2", "msg": "unconnected pin U7.2"}
        report.write_text(json.dumps({"erc": {"errors": [error]}}), encoding="utf8")
        return {"ok": False, "stderr": "build failed", "stdout": ""}

    monkeypatch.setattr(md, "run_eprj3_script", fail)
    with pytest.raises(ValueError, match=r"E001.*U7\.2"):
        md.draw_schematic(source, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_authored_inner_pour_does_not_mutate_native_rule_records() -> None:
    """PcbPatch(authored_only=True) with inner-layer pour must keep RULE records 100% untouched."""
    from agent_eda_flow.pcb_writer import PcbPatch, PourSpec, apply_patch_to_container_text

    rule_safe = '{"safeSpacing":[{"content":[[8.0,8.0],[8.0,8.0]]}]}'
    rule_cu = '{"sglPad":{"content":[{"layerId":1,"connType":"DIRECT"}]},"mulPad":{"content":[{"layerId":1,"connType":"DIRECT"}]}}'
    epcb_text = "\n".join(
        [
            '{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"pcb1"}|',
            '{"type":"LAYER","ticket":1,"id":"[\\"LAYER\\",1]"}||{"layerId":1,"use":true,"show":true}|',
            '{"type":"LAYER","ticket":2,"id":"[\\"LAYER\\",2]"}||{"layerId":2,"use":true,"show":true}|',
            '{"type":"LAYER","ticket":3,"id":"[\\"LAYER\\",15]"}||{"layerId":15,"use":true,"show":true}|',
            '{"type":"NET","ticket":4,"id":"[\\"NET\\",\\"\\"]"}|||',
            '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"GND\\"]"}||{"specialColor":null}|',
            f'{{"type":"RULE","ticket":6,"id":"[\\"RULE\\",\\"SAFE\\",\\"copperThickness1oz\\"]"}}||{{"ruleContext":{rule_safe}}}|',
            f'{{"type":"RULE","ticket":7,"id":"[\\"RULE\\",\\"COPPER\\",\\"copperRegion\\"]"}}||{{"ruleContext":{rule_cu}}}|',
        ]
    )
    patch = PcbPatch(
        authored_only=True,
        pours=[
            PourSpec(
                net="GND",
                layer_id=15,
                polygon=[(0.0, 0.0), (200.0, 0.0), (200.0, 200.0), (0.0, 200.0)],
                name="POUR_L15_GND",
            )
        ],
    )
    out = apply_patch_to_container_text(epcb_text, patch, target_pcb_uuid="pcb1")
    assert '"POUR_L15_GND"' in out
    assert rule_safe in out
    assert rule_cu in out
