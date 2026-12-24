"""Stage 1 tests: 7-stage Agent runtime, 5-point compaction, plan gate, 4 brakes & SSE replay."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_eda_flow.agent_runtime import (
    DEFECT_CATEGORIES,
    STAGES,
    StudioProjectSession,
    classify_defect_category,
    get_tools_for_stage,
)
from agent_eda_flow.llm_gateway import ProfileStore
from agent_eda_flow.mcp_server import TOOLS as MCP_TOOLS
from agent_eda_flow.notify_webhook import WebhookNotifier
from agent_eda_flow.part_facts import PartFactsStore


def _make_session(tmp_path: Path, transport=None, **kwargs) -> StudioProjectSession:
    cfg = tmp_path / "cfg"
    pstore = ProfileStore(cfg)
    pstore.save_config(
        {
            "architect_profile_id": "arch",
            "worker_profile_id": "work",
            "budget_limit_cny": kwargs.pop("budget_limit_cny", 10.0),
            "profiles": [
                {
                    "id": "arch",
                    "preset": "deepseek",
                    "model": "mock-arch",
                    "role": "architect",
                    "api_key": "sk-mock-arch-key-0001",
                    "pricing_cny_per_1m": {"input": 4.0, "cache_read": 1.0, "cache_write": 4.0, "output": 16.0},
                },
                {
                    "id": "work",
                    "preset": "deepseek",
                    "model": "mock-work",
                    "role": "worker",
                    "api_key": "sk-mock-work-key-0002",
                    "pricing_cny_per_1m": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.0, "output": 8.0},
                },
            ],
        }
    )
    return StudioProjectSession(
        project_id="proj_test",
        name="TestBoard",
        project_dir=tmp_path / "proj",
        run_dir=tmp_path / "run",
        profile_store=pstore,
        part_facts_store=PartFactsStore(cfg / "part_facts"),
        webhook_notifier=WebhookNotifier(cfg),
        transport=transport,
        **kwargs,
    )


def test_mcp_tool_count_preserved_and_stage_scoping() -> None:
    assert len(MCP_TOOLS) == 53
    assert len(STAGES) == 7
    assert len(DEFECT_CATEGORIES) == 7
    for st in STAGES:
        tools = get_tools_for_stage(st)
        assert 4 <= len(tools) <= 12
        names = [t["name"] for t in tools]
        assert len(names) == len(set(names))
    assert classify_defect_category(code="P0_UNROUTED_NET", message="short") == "collision"
    assert classify_defect_category(code="G8_PSRAM_1P8_OVERVOLT", message="rating") == "datasheet"
    assert classify_defect_category(code="TOOL_MISSING", message="ngspice unavailable") == "env"


def test_runtime_question_plan_gate_and_approve_flow(tmp_path: Path) -> None:
    calls = []

    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        calls.append(payload["model"])
        step = len(calls)
        if step == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "先沉淀选型并确认边界。",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "function": {
                                        "name": "studio_ledger_update",
                                        "arguments": json.dumps(
                                            {"target_summary": "ESP32-S31 Core", "assumed_items": ["4-layer JLC04161H-7628"]}
                                        ),
                                    },
                                },
                                {
                                    "id": "c2",
                                    "function": {
                                        "name": "studio_selection_update",
                                        "arguments": json.dumps(
                                            {
                                                "decisions": [{"module": "mcu", "mpn": "ESP32-S31NRV16"}],
                                                "rejected_alternatives": [{"module": "amp", "mpn": "OLD_AMP", "reason": "Vmax too low"}],
                                            }
                                        ),
                                    },
                                },
                                {
                                    "id": "c3",
                                    "function": {
                                        "name": "studio_ask_user",
                                        "arguments": json.dumps(
                                            {"title": "供电输入", "question": "选择供电方式", "input_type": "single_select", "options": ["USB 5V", "DC 12V"]}
                                        ),
                                    },
                                },
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 500, "completion_tokens": 80},
            }
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "提交计划门。",
                        "tool_calls": [
                            {
                                "id": "c4",
                                "function": {
                                    "name": "studio_emit_plan_gate",
                                    "arguments": json.dumps({"summary": "四层 ESP32-S31 核心板计划", "scope": "core_board"}),
                                },
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 400, "completion_tokens": 60},
        }

    sess = _make_session(tmp_path, transport=fake_transport)
    r1 = sess.run_turn("做一个 ESP32-S31 核心板")
    assert r1["ok"] is True and r1["status"] == "WAITING_USER"
    assert sess.snapshot()["pending_question"]["options"] == ["USB 5V", "DC 12V"]

    r2 = sess.run_turn("USB 5V")
    assert r2["ok"] is True and r2["status"] == "WAITING_CONFIRMATION"
    gate = sess.snapshot()["plan_gate"]
    assert gate["plan_hash"] and Path(gate["snapshot_path"]).is_file()

    # Wrong plan_hash must fail
    with pytest.raises(ValueError, match="plan_hash mismatch"):
        sess.decide_plan_gate("approve", plan_hash="deadbeef")

    approved = sess.decide_plan_gate("approve", plan_hash=gate["plan_hash"], note="approved")
    assert approved["status"] == "APPROVED"
    assert sess.snapshot()["stage"] == "schematic"


def test_5point_compaction_and_event_replay(tmp_path: Path) -> None:
    sess = _make_session(tmp_path)
    sess.req_ledger.update(target_summary="6L DAC board", prohibitions=["禁止自动布线"])
    sess.sel_session.update(
        decisions=[{"module": "mcu", "mpn": "STM32H743ZIT6"}],
        rejected_alternatives=[{"module": "ldo", "mpn": "AMS1117", "reason": "dropout too high"}],
    )
    sess.state["messages"] = [
        {"role": "user", "content": "x" * 1200},
        {"role": "assistant", "content": "big raw output " * 200},
        {"role": "user", "content": "continue"},
    ]
    info = sess.compact_context(use_llm=False)
    assert Path(info["path"]).is_file()
    for prefix in ("1.", "2.", "3.", "4.", "5."):
        assert prefix in info["summary"]
    assert "AMS1117" in info["summary"]
    assert info["tokens_after"] < info["tokens_before"]

    all_evs = sess.events.replay_since(0)
    assert len(all_evs) >= 2
    replayed = sess.events.replay_since(all_evs[0]["id"])
    assert all(ev["id"] > all_evs[0]["id"] for ev in replayed)


def test_four_brakes(tmp_path: Path) -> None:
    # 1. no_progress brake
    sess = _make_session(tmp_path)
    assert sess.check_no_progress("fp_a") is False
    assert sess.check_no_progress("fp_a") is False
    assert sess.check_no_progress("fp_a") is True
    assert sess.state["brake_state"]["kind"] == "no_progress"

    # 2. gate_exhausted brake
    sess2 = _make_session(tmp_path / "b2", max_stage_retries=2)
    assert sess2.record_stage_retry("pcb") is False
    assert sess2.record_stage_retry("pcb") is True
    assert sess2.state["brake_state"]["kind"] == "gate_exhausted"

    # 3. budget_limit brake
    def costly_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        return {
            "choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "studio_part_fact_query", "arguments": "{\"query\":\"x\"}"}}]}}],
            "usage": {"prompt_tokens": 500_000, "completion_tokens": 50_000},
        }

    sess3 = _make_session(tmp_path / "b3", transport=costly_transport, budget_limit_cny=0.5)
    r3 = sess3.run_turn("start")
    assert r3["ok"] is False and r3["brake"]["kind"] == "budget_limit"

    # 4. runaway_guard brake
    def looping_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        return {
            "choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "studio_part_fact_query", "arguments": "{\"query\":\"x\"}"}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    sess4 = _make_session(tmp_path / "b4", transport=looping_transport, max_tool_calls_per_turn=2)
    r4 = sess4.run_turn("loop")
    assert r4["ok"] is False and r4["brake"]["kind"] == "runaway_guard"


def test_pinout_compaction_verified_live_pins_and_empty_roadmap(tmp_path: Path) -> None:
    from agent_eda_flow.agent_runtime import compact_tool_payload_for_llm
    from agent_eda_flow.eda_client_bridge import lcsc_get_pins
    from agent_eda_flow.workflow_compiler import build_agent_roadmap

    # 1. 105-pin ESP32-P4 payload must preserve ALL 105 pins in compact form without "...(+65 items)"
    pins_105 = [
        {"num": str(i), "name": "EP" if i == 105 else f"GPIO{i}", "side": "right" if i == 105 else "left"}
        for i in range(1, 106)
    ]
    raw_tool_res = {
        "ok": True,
        "result": {
            "ok": True,
            "source": "verified_sys_lib_snapshot",
            "mpn": "ESP32-P4NRW32",
            "lcsc": "C22387510",
            "symbolName": "ESP32-P4NRW32",
            "footprintName": "QFN-104_L10.0-W10.0-P0.35-TL-EP7.5",
            "pin_count": 105,
            "pins": pins_105,
        },
    }
    compacted = compact_tool_payload_for_llm(raw_tool_res)
    assert len(compacted["pins_compact"]) == 105
    assert "1:GPIO1(L)" in compacted["pins_compact"]
    assert "105:EP(R)" in compacted["pins_compact"]
    assert "truncated" not in json.dumps(compacted)
    assert "...(+" not in json.dumps(compacted)

    # 2. lcsc_get_pins(..., live=True) must prefer verified C22387510 snapshot over community C99* clones
    p4_pins = lcsc_get_pins("ESP32-P4NRW32", live=True)
    assert p4_pins["ok"] is True
    assert p4_pins["lcsc"] == "C22387510"
    assert p4_pins["pin_count"] == 105

    # 3. build_agent_roadmap on empty directory must never raise KeyError('recommended_next_command')
    empty_dir = tmp_path / "empty_ws"
    empty_dir.mkdir()
    rm = build_agent_roadmap(project_path=empty_dir)
    assert rm["entry_mode"] == "greenfield_from_zero"
    assert rm["start_at_phase"] == 0
    assert "recommended_next_command" in rm and rm["recommended_next_command"]

