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
