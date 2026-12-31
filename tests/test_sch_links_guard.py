"""Unit tests for declarative pin-link expansion and RC/interface topology guards."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from agent_eda_flow.sch_links_guard import (
    audit_rc_and_interface_topology,
    expand_pin_links,
)


def _base_spec() -> dict:
    return {
        "schema": "agent-eda-flow/sch-compose/v1",
        "name": "LinksGuardDemo",
        "sheets": 1,
        "parts": [
            {
                "id": "U1",
                "symbol": {
                    "name": "DEMO_IC",
                    "pins": [
                        {"num": "1", "name": "AVDD", "side": "L"},
                        {"num": "2", "name": "GND", "side": "L"},
                        {"num": "3", "name": "VDD3V3", "side": "R"},
                    ],
                },
                "footprint": "QFN-16",
                "lcsc": "C12345",
                "value": "DEMO_IC",
                "pins": {
                    "1": "3V3_ANA_RAW",
                    "2": "GND",
                    "3": "3V3_SYS",
                },
            }
        ],
        "blocks": [
            {
                "sheet": 1,
                "title": "01_Core",
                "items": [
                    {
                        "type": "ic_fanout",
                        "ref": "U1",
                        "attachments": [],
                    }
                ],
            }
        ],
    }


def _comp(ref: str, value: str, pins: dict[str, dict[str, str]], *, mpn: str = "", fp: str = "") -> dict:
    return {"ref": ref, "value": value, "mpn": mpn, "footprint": fp, "pins": pins}


# ---------------------------------------------------------------------------
# expand_pin_links tests
# ---------------------------------------------------------------------------


def test_expand_pin_links_backward_compat_and_non_mutation() -> None:
    spec = _base_spec()
    snapshot = copy.deepcopy(spec)

    expanded_missing = expand_pin_links(spec)
    assert spec == snapshot
    assert expanded_missing["parts"] == snapshot["parts"]
    assert expanded_missing["blocks"] == snapshot["blocks"]
    assert expanded_missing["_links_expansion"]["added_parts"] == 0
    assert expanded_missing["_links_expansion"]["link_rows"] == 0

    spec_empty = _base_spec()
    spec_empty["links"] = []
    snapshot_empty = copy.deepcopy(spec_empty)
    expanded_empty = expand_pin_links(spec_empty)
    assert spec_empty == snapshot_empty
    assert expanded_empty["parts"] == snapshot_empty["parts"]
    assert expanded_empty["_links_expansion"]["added_parts"] == 0

    # Mutating expanded output must not leak back into input spec
    expanded_missing["parts"][0]["pins"]["3"] = "MUTATED"
    assert spec["parts"][0]["pins"]["3"] == "3V3_SYS"


def test_expand_pin_links_parallel_shunt_caps_and_dict_form() -> None:
    spec = _base_spec()
    spec["links"] = [
        ["U1.3", ["C5", "C1525", "100nF", "GND"]],
        ["U1.3", ["C6", "C15849", "1uF", "GND", "2"]],
        {"pin": "U1.3", "ref": "C7", "lcsc": "C1779", "value": "4.7uF", "to": "GND", "near_pin": "1"},
    ]
    orig = copy.deepcopy(spec)

    expanded = expand_pin_links(spec)
    assert spec == orig
    assert "links" not in expanded

    parts_by_id = {p["id"]: p for p in expanded["parts"]}
    assert parts_by_id["C5"]["pins"] == {"1": "3V3_SYS", "2": "GND"}
    assert parts_by_id["C5"]["lcsc"] == "C1525"
    assert parts_by_id["C5"]["symbol"] == "CAP"
    assert parts_by_id["C5"]["displayValue"] is True

    assert parts_by_id["C6"]["pins"] == {"2": "3V3_SYS", "1": "GND"}
    assert parts_by_id["C7"]["pins"] == {"1": "3V3_SYS", "2": "GND"}

    atts = expanded["blocks"][0]["items"][0]["attachments"]
    assert [a["ref"] for a in atts] == ["C5", "C6", "C7"]
    assert all(a["kind"] == "shunt" and a["pin"] == "3" and a["dir"] == "down" for a in atts)
    assert expanded["_links_expansion"]["added_parts"] == 3

    # Idempotent when called a second time
    second = expand_pin_links(expanded)
    assert second["_links_expansion"]["added_parts"] == 0
    assert len(second["parts"]) == len(expanded["parts"])


def test_expand_pin_links_series_bead_chain_and_auto_series_net() -> None:
    spec = _base_spec()
    spec["links"] = [
        ["U1.1", ["FB1", "C1015", "600R", "3V3_ANA"], ["C2", "C1525", "100nF", "GND"]],
        ["U1.3", ["R1", "C25804", "1k", ""], ["LED1", "C2286", "GREEN", "GND"]],
    ]

    expanded = expand_pin_links(spec)
    parts_by_id = {p["id"]: p for p in expanded["parts"]}

    # Explicit intermediate net chain
    assert parts_by_id["FB1"]["pins"] == {"1": "3V3_ANA_RAW", "2": "3V3_ANA"}
    assert parts_by_id["C2"]["pins"] == {"1": "3V3_ANA", "2": "GND"}
    assert parts_by_id["FB1"]["symbol"] == "IND"

    # Auto-generated intermediate series net
    mid_net = parts_by_id["R1"]["pins"]["2"]
    assert mid_net.startswith("LINK_U1_3_")
    assert parts_by_id["R1"]["pins"]["1"] == "3V3_SYS"
    assert parts_by_id["LED1"]["pins"] == {"1": mid_net, "2": "GND"}
    assert parts_by_id["LED1"]["symbol"] == "LED"

    # Placed as series + shunt attachments on owner ic_fanout
    atts = expanded["blocks"][0]["items"][0]["attachments"]
    assert len(atts) == 2
    assert atts[0] == {
        "kind": "series",
        "pin": "1",
        "ref": "FB1",
        "out_net": "3V3_ANA",
        "shunts": [{"ref": "C2", "to": "GND", "dir": "down"}],
    }
    assert atts[1]["kind"] == "series"
    assert atts[1]["ref"] == "R1"
    assert atts[1]["out_net"] == mid_net
    assert atts[1]["shunts"] == [{"ref": "LED1", "to": "GND", "dir": "down"}]
    assert mid_net in expanded["_links_expansion"]["created_nets"]


def test_expand_pin_links_synthesizes_root_net_when_absent_and_places_in_modules() -> None:
    spec = {
        "schema": "agent-eda-flow/sch-compose/v1",
        "parts": [
            {"id": "U2", "pins": {}},
        ],
        "modules": [
            {
                "sheet": 1,
                "title": "01_Mod",
                "parts": ["U2"],
                "items": [{"type": "place", "ref": "U2"}],
                "connect": [],
            }
        ],
        "links": [
            ["U2.4", ["R10", "C25804", "10k", "3V3"]],
        ],
    }
    expanded = expand_pin_links(spec)
    parts_by_id = {p["id"]: p for p in expanded["parts"]}
    assert parts_by_id["U2"]["pins"]["4"] == "LINK_U2_4"
    assert parts_by_id["R10"]["pins"] == {"1": "LINK_U2_4", "2": "3V3"}
    assert "R10" in expanded["modules"][0]["parts"]
    assert {"type": "place", "ref": "R10"} in expanded["modules"][0]["items"]
    assert ["U2.4", "R10.1"] in expanded["modules"][0]["connect"]


@pytest.mark.parametrize(
    ("bad_links", "err_pat"),
    [
        ([["U1.3", ["U1", "C1525", "100nF", "GND"]]], "Duplicate component ref"),
        (
            [
                ["U1.3", ["C5", "C1525", "100nF", "GND"]],
                ["U1.1", ["C5", "C1525", "100nF", "GND"]],
            ],
            "Duplicate component ref",
        ),
        (
            [["U1.1", ["C5", "C1525", "100nF", "GND"], ["C6", "C1525", "100nF", "GND"]]],
            "Cannot chain a series component off ground/NC",
        ),
        (
            [["U1.1", ["FB1", "C1015", "600R", "NC"], ["C6", "C1525", "100nF", "GND"]]],
            "Cannot chain a series component off ground/NC",
        ),
        ([["BADPIN", ["C5", "C1525", "100nF", "GND"]]], "invalid ROOT.PIN"),
        ([["U1.3", ["C5", "", "100nF", "GND"]]], "empty LCSC"),
        ([["U1.3", ["C5", "C1525", "100nF", ""]]], "non-empty far net"),
    ],
)
def test_expand_pin_links_rejections(bad_links: list, err_pat: str) -> None:
    spec = _base_spec()
    spec["links"] = bad_links
    with pytest.raises(ValueError, match=err_pat):
        expand_pin_links(spec)


# ---------------------------------------------------------------------------
# audit_rc_and_interface_topology tests
# ---------------------------------------------------------------------------


def test_filter_order_catches_missing_load_cap_and_passes_filtered_rail() -> None:
    bad_reversed = {
        "components": [
            _comp(
                "U1",
                "ADC",
                {
                    "1": {"net": "3V3_ANA", "name": "AVDD"},
                    "2": {"net": "GND", "name": "GND"},
                    "3": {"net": "SIG_OUT", "name": "OUT"},
                },
            ),
            _comp("FB1", "600R", {"1": {"net": "3V3_SYS", "name": "1"}, "2": {"net": "3V3_ANA", "name": "2"}}),
            # Cap sits only upstream!
            _comp("C1", "100nF", {"1": {"net": "3V3_SYS", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
        ]
    }
    res_bad = audit_rc_and_interface_topology(bad_reversed)
    assert res_bad["ok"] is False
    assert res_bad["error_count"] == 1
    assert res_bad["findings"][0]["rule"] == "G_SCH_TOPO_FILTER_ORDER"
    assert res_bad["findings"][0]["severity"] == "ERROR"
    assert res_bad["findings"][0]["net"] == "3V3_ANA"

    # Bead with NO cap on either side -> WARN
    no_caps = {
        "components": [
            _comp(
                "U1",
                "RF_IC",
                {
                    "1": {"net": "VDD_RF_F", "name": "VDD_RF"},
                    "2": {"net": "GND", "name": "GND"},
                    "3": {"net": "ANT", "name": "ANT"},
                },
            ),
            _comp("L1", "10nH", {"1": {"net": "3V3_SYS", "name": "1"}, "2": {"net": "VDD_RF_F", "name": "2"}}),
        ]
    }
    res_warn = audit_rc_and_interface_topology(no_caps)
    assert res_warn["ok"] is True
    assert any(f["rule"] == "G_SCH_TOPO_FILTER_ORDER" and f["severity"] == "WARN" for f in res_warn["findings"])

    # Proper IC-side decoupling cap -> clean pass
    good = copy.deepcopy(bad_reversed)
    good["components"].append(
        _comp("C2", "100nF", {"1": {"net": "3V3_ANA", "name": "1"}, "2": {"net": "GND", "name": "2"}})
    )
    res_good = audit_rc_and_interface_topology(good)
    assert res_good["ok"] is True
    assert res_good["findings"] == []


def test_typec_cc_short_missing_pulldown_and_clean_dual_5k1() -> None:
    shorted = {
        "components": [
            _comp(
                "J1",
                "TYPE-C-16P",
                {
                    "A5": {"net": "USB_CC", "name": "CC1"},
                    "B5": {"net": "USB_CC", "name": "CC2"},
                    "A4": {"net": "VBUS", "name": "VBUS"},
                },
                fp="USB-C-16P",
            ),
            _comp("R1", "5.1k", {"1": {"net": "USB_CC", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
            _comp("C1", "1uF", {"1": {"net": "VBUS", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
        ]
    }
    res_short = audit_rc_and_interface_topology(shorted)
    assert res_short["ok"] is False
    assert any(f["rule"] == "G_SCH_TOPO_TYPEC_CC_SHORT" and f["severity"] == "ERROR" for f in res_short["findings"])

    missing_pd = {
        "components": [
            _comp(
                "J1",
                "TYPE-C-16P",
                {
                    "A5": {"net": "CC1", "name": "CC1"},
                    "B5": {"net": "CC2", "name": "CC2"},
                    "A4": {"net": "VBUS", "name": "VBUS"},
                },
                fp="USB-C-16P",
            ),
            _comp("R1", "5.1k", {"1": {"net": "CC1", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
            _comp("R2", "10k", {"1": {"net": "CC2", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
            _comp("C1", "1uF", {"1": {"net": "VBUS", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
        ]
    }
    res_miss = audit_rc_and_interface_topology(missing_pd)
    assert res_miss["ok"] is True
    cc_warns = [f for f in res_miss["findings"] if f["rule"] == "G_SCH_TOPO_TYPEC_CC_MISSING_PULLDOWN"]
    assert len(cc_warns) == 1
    assert cc_warns[0]["net"] == "CC2"

    # Clean dual independent 5.1k resistors -> zero CC findings
    good = copy.deepcopy(missing_pd)
    good["components"][2]["value"] = "5.1k"
    res_good = audit_rc_and_interface_topology(good)
    assert res_good["ok"] is True
    assert not any(f["rule"].startswith("G_SCH_TOPO_TYPEC_") for f in res_good["findings"])

    # PD controller attached -> suppresses MISSING_PULLDOWN warning
    with_pd = {
        "components": [
            _comp(
                "J1",
                "TYPE-C-16P",
                {
                    "A5": {"net": "CC1", "name": "CC1"},
                    "B5": {"net": "CC2", "name": "CC2"},
                },
                fp="USB-C-16P",
            ),
            _comp(
                "U9",
                "CH224K",
                {
                    "1": {"net": "CC1", "name": "CC1"},
                    "2": {"net": "CC2", "name": "CC2"},
                    "3": {"net": "GND", "name": "GND"},
                },
                mpn="CH224K",
            ),
        ]
    }
    res_pd = audit_rc_and_interface_topology(with_pd)
    assert res_pd["ok"] is True
    assert not any(f["rule"].startswith("G_SCH_TOPO_TYPEC_") for f in res_pd["findings"])


def test_usb_vbus_cap_missing_surge_and_fs_pullup_info() -> None:
    missing_cap = {
        "components": [
            _comp(
                "J2",
                "MICRO-USB",
                {
                    "1": {"net": "USB_VBUS", "name": "VBUS"},
                    "2": {"net": "USB_DM", "name": "D-"},
                    "3": {"net": "USB_DP", "name": "D+"},
                    "4": {"net": "GND", "name": "GND"},
                },
                fp="USB-MICRO-B",
            ),
        ]
    }
    res_miss = audit_rc_and_interface_topology(missing_cap)
    assert res_miss["ok"] is True
    assert any(
        f["rule"] == "G_SCH_TOPO_USB_VBUS_CAP" and f["severity"] == "WARN" and "no bypass" in f["message"]
        for f in res_miss["findings"]
    )
    assert any(
        f["rule"] == "G_SCH_TOPO_USB_FS_PULLUP" and f["severity"] == "INFO" and f["net"] == "USB_DP"
        for f in res_miss["findings"]
    )

    surge = copy.deepcopy(missing_cap)
    surge["components"].extend(
        [
            _comp("C1", "10uF", {"1": {"net": "USB_VBUS", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
            _comp("C2", "4.7uF", {"1": {"net": "USB_VBUS", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
            _comp("R1", "1.5k", {"1": {"net": "USB_DP", "name": "1"}, "2": {"net": "3V3", "name": "2"}}),
        ]
    )
    res_surge = audit_rc_and_interface_topology(surge)
    assert any(
        f["rule"] == "G_SCH_TOPO_USB_VBUS_CAP" and f["severity"] == "WARN" and "exceeds 10uF" in f["message"]
        for f in res_surge["findings"]
    )
    assert not any(f["rule"] == "G_SCH_TOPO_USB_FS_PULLUP" for f in res_surge["findings"])


def test_xtal_load_missing_mismatch_and_matched_pass() -> None:
    missing = {
        "components": [
            _comp(
                "Y1",
                "8MHz",
                {
                    "1": {"net": "OSC_IN", "name": "X1"},
                    "2": {"net": "GND", "name": "GND"},
                    "3": {"net": "OSC_OUT", "name": "X2"},
                    "4": {"net": "GND", "name": "GND"},
                },
                fp="XTAL-3225-4P",
            ),
            _comp("C1", "18pF", {"1": {"net": "OSC_IN", "name": "1"}, "2": {"net": "GND", "name": "2"}}),
        ]
    }
    res_miss = audit_rc_and_interface_topology(missing)
    assert res_miss["ok"] is True
    assert any(
        f["rule"] == "G_SCH_TOPO_XTAL_LOAD" and f["severity"] == "WARN" and f["net"] == "OSC_OUT"
        for f in res_miss["findings"]
    )

    mismatched = copy.deepcopy(missing)
    mismatched["components"][1]["value"] = "12pF"
    mismatched["components"].append(
        _comp("C2", "22pF", {"1": {"net": "OSC_OUT", "name": "1"}, "2": {"net": "GND", "name": "2"}})
    )
    res_mis = audit_rc_and_interface_topology(mismatched)
    assert any(
        f["rule"] == "G_SCH_TOPO_XTAL_LOAD" and f["severity"] == "WARN" and "mismatched" in f["message"]
        for f in res_mis["findings"]
    )

    matched = copy.deepcopy(mismatched)
    matched["components"][1]["value"] = "18pF"
    matched["components"][2]["value"] = "18pF"
    res_ok = audit_rc_and_interface_topology(matched)
    assert res_ok["findings"] == []


def test_audit_accepts_sch_compose_enet_and_object_sources() -> None:
    # 1. sch-compose/v1 dict
    sch_spec = {
        "parts": [
            {
                "id": "Y2",
                "value": "32.768kHz",
                "footprint": "XTAL-3215",
                "pins": {"1": "LSE_IN", "2": "LSE_OUT"},
            },
            {"id": "C10", "value": "12pF", "pins": {"1": "LSE_IN", "2": "GND"}},
            {"id": "C11", "value": "22pF", "pins": {"1": "LSE_OUT", "2": "GND"}},
        ]
    }
    res_sch = audit_rc_and_interface_topology(sch_spec)
    assert any(f["rule"] == "G_SCH_TOPO_XTAL_LOAD" for f in res_sch["findings"])

    # 2. EasyEDA .enet dict
    enet = {
        "components": {
            "e1": {
                "props": {"Designator": "J3", "Manufacturer Part": "TYPE-C-6P", "FootprintName": "TYPE-C"},
                "pinInfoMap": {
                    "A5": {"net": "CC_SHORT", "name": "CC1"},
                    "B5": {"net": "CC_SHORT", "name": "CC2"},
                },
            }
        }
    }
    res_enet = audit_rc_and_interface_topology(enet)
    assert res_enet["ok"] is False
    assert res_enet["findings"][0]["rule"] == "G_SCH_TOPO_TYPEC_CC_SHORT"

    # 3. Object with .components (ParsedPcb-like pads)
    obj = SimpleNamespace(
        components=[
            SimpleNamespace(
                designator="Y1",
                value="25MHz",
                mpn="",
                footprint_name="XTAL_2P",
                pads=[
                    SimpleNamespace(num="1", net="XI"),
                    SimpleNamespace(num="2", net="XO"),
                ],
            ),
            SimpleNamespace(
                designator="C1",
                value="15pF",
                mpn="",
                footprint_name="C0402",
                pads=[
                    SimpleNamespace(num="1", net="XI"),
                    SimpleNamespace(num="2", net="GND"),
                ],
            ),
            SimpleNamespace(
                designator="C2",
                value="15pF",
                mpn="",
                footprint_name="C0402",
                pads=[
                    SimpleNamespace(num="1", net="XO"),
                    SimpleNamespace(num="2", net="GND"),
                ],
            ),
        ],
        nets={},
    )
    res_obj = audit_rc_and_interface_topology(obj)
    assert res_obj["ok"] is True
    assert res_obj["findings"] == []
