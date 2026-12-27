"""A display alias must never join distinct named nets or affect physical editing."""

from types import SimpleNamespace

import pytest

from agent_eda_flow import signal_trace as st


def _board(*entries):
    components = {}
    for ref, num, net in entries:
        components.setdefault(ref, SimpleNamespace(pads=[])).pads.append(
            SimpleNamespace(num=num, net=net)
        )
    return SimpleNamespace(components=components, tracks=[], vias=[])


SCHEMATIC = {"FEEDBACK": [("U1", "5"), ("R2", "1")]}
BASE = [("U1", "5", "$1N8"), ("R2", "1", "$1N8")]


def test_exact_auto_net_alias_from_both_names(monkeypatch, tmp_path):
    c = st._Circuit()
    for ref, num in SCHEMATIC["FEEDBACK"]:
        c.add(ref, num, "FEEDBACK")
        c.parts[ref] = {"assembly": "FITTED"}
    c.pcb = _board(*BASE, BASE[-1])
    c.board_names = st._board_aliases(c.nets, c.pcb)
    assert c.board_names == {"FEEDBACK": "$1N8"}
    monkeypatch.setattr(st, "_project", lambda path: c)
    for arg in ({"net": "FEEDBACK"}, {"net": "$1N8"}, {"pin": "U1.5"}):
        row = st.trace_signal(tmp_path, **arg)["nets"][0]
        assert row["net"] == "FEEDBACK"
        assert row["pcb_net"] == "$1N8"
        assert row["pcb_match"] == "inferred_from_exact_terminal_set"
        assert row["board"]["tracks"] == 0
    assert set(c.nets) == {"FEEDBACK"}
    assert c.pcb.components["U1"].pads[0].net == "$1N8"


@pytest.mark.parametrize(
    "rows",
    [
        BASE[:1],
        [*BASE, ("X1", "2", "$1N8")],
        [*BASE, ("U1", "5", "OTHER")],
        [*BASE, ("U1", "5", "")],
        [*BASE, ("R3", "1", "FEEDBACK")],
        [("R2", "1", "$1N8"), ("U1", "6", "$1N8")],
        [("U1", "5", "SUPPLY"), ("R2", "1", "SUPPLY")],
    ],
)
def test_different_or_ambiguous_sets_are_not_aliases(rows):
    assert st._board_aliases(SCHEMATIC, _board(*rows)) == {}


def test_no_singleton_or_shadowing():
    assert st._board_aliases({"A": [("U1", "5")]}, _board(*BASE[:1])) == {}
    explicit = {**SCHEMATIC, "$1N8": [("R7", "1")]}
    assert st._board_aliases(explicit, _board(*BASE)) == {}
