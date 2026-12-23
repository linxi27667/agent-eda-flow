"""Stage 1 tests: llm_gateway, part_facts, notify_webhook & studio_meta (zero network)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_eda_flow.llm_gateway import (
    VENDOR_PRESETS,
    ProfileStore,
    UsageLedger,
    chat_completion,
    mask_secret,
    probe_profile,
)
from agent_eda_flow.notify_webhook import WebhookNotifier, format_webhook_payload
from agent_eda_flow.part_facts import (
    PartFactsStore,
    RequirementsLedger,
    SelectionSession,
    slice_local_datasheet,
)
from agent_eda_flow.studio_meta import (
    AUTHOR_GITHUB,
    AUTHOR_NAME,
    STUDIO_VERSION,
    format_report_footer,
    get_studio_metadata,
)


def test_studio_meta_branding() -> None:
    meta = get_studio_metadata()
    assert meta["studio_version"] == STUDIO_VERSION == "4.0.0"
    assert meta["author"] == AUTHOR_NAME
    assert "Jeason Liu" in meta["author"]
    assert meta["github"] == AUTHOR_GITHUB == "linxi27667"
    assert meta["repo_url"] == "https://github.com/linxi27667/agent-eda-flow"
    assert meta["mcp_tools_count"] == 53
    assert meta["zero_runtime_deps"] is True
    footer = format_report_footer()
    assert "linxi27667" in footer and "#嘉立创EDA AI生态热身赛" in footer


def test_profile_store_masks_secrets_and_routes_roles(tmp_path: Path) -> None:
    store = ProfileStore(config_dir=tmp_path)
    assert len(VENDOR_PRESETS) >= 9
    saved = store.save_config(
        {
            "architect_profile_id": "arch",
            "worker_profile_id": "work",
            "budget_limit_cny": 12.5,
            "profiles": [
                {
                    "id": "arch",
                    "name": "Strong Relay",
                    "preset": "deepseek",
                    "base_url": "https://relay.example.invalid/v1",
                    "model": "deepseek-reasoner",
                    "role": "architect",
                    "api_key": "sk-test-super-secret-9876",
                },
                {
                    "id": "work",
                    "name": "Fast Worker",
                    "preset": "qwen",
                    "model": "qwen-turbo",
                    "role": "worker",
                    "api_key": "sk-worker-secret-1234",
                },
            ],
        }
    )
    raw_public = str(saved)
    assert "sk-test-super-secret-9876" not in raw_public
    assert "sk-worker-secret-1234" not in raw_public
    assert saved["profiles"][0]["api_key_masked"] == mask_secret("sk-test-super-secret-9876")
    assert saved["profiles"][0]["has_api_key"] is True
    # Re-saving with masked placeholder must keep existing secret
    store.save_config(saved)
    assert store.resolve_api_key(store.get_profile("arch")) == "sk-test-super-secret-9876"
    assert store.select_profile_for_role("architect")["id"] == "arch"
    assert store.select_profile_for_role("worker")["id"] == "work"


def test_usage_ledger_4d_and_budget_brake() -> None:
    ledger = UsageLedger(budget_limit_cny=1.0)
    pricing = {"input": 10.0, "cache_read": 2.0, "cache_write": 12.0, "output": 40.0}
    c1 = ledger.record(
        model="m1",
        role="architect",
        usage={"input_tokens": 20_000, "cache_read_tokens": 50_000, "cache_write_tokens": 10_000, "output_tokens": 10_000},
        pricing_cny_per_1m=pricing,
    )
    # 0.2 + 0.1 + 0.12 + 0.4 = 0.82 CNY -> warning (>=80%)
    assert c1 == pytest.approx(0.82, rel=1e-4)
    assert ledger.check_budget() == "warning"
    ledger.record(
        model="m1",
        role="worker",
        usage={"input_tokens": 20_000, "output_tokens": 0},
        pricing_cny_per_1m=pricing,
    )
    assert ledger.check_budget() == "exceeded"
    snap = ledger.to_dict()
    assert snap["cache_read_tokens"] == 50_000
    assert snap["cache_write_tokens"] == 10_000
    assert snap["total_tokens"] == 110_000


def test_chat_completion_and_probe_all_three_protocols() -> None:
    def fake_oai(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
        assert url.endswith("/chat/completions")
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "checking",
                        "tool_calls": [
                            {"id": "tc1", "function": {"name": "eda_detect_env", "arguments": "{}"}}
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 40}},
        }

    r_oai = chat_completion(
        {"id": "p1", "protocol": "openai", "base_url": "https://x.invalid/v1", "model": "deepseek-chat"},
        api_key="sk-abc123456789",
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"name": "eda_detect_env", "description": "env", "inputSchema": {"type": "object", "properties": {}}}],
        transport=fake_oai,
    )
    assert r_oai["usage"]["input_tokens"] == 60
    assert r_oai["usage"]["cache_read_tokens"] == 40
    assert r_oai["tool_calls"][0]["name"] == "eda_detect_env"

    def fake_ant(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
        assert url.endswith("/v1/messages")
        return {
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "a1", "name": "eda_detect_env", "input": {}}],
            "usage": {"input_tokens": 30, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 5, "output_tokens": 12},
        }

    r_ant = chat_completion(
        {"id": "p2", "protocol": "anthropic", "base_url": "https://a.invalid", "model": "claude-test"},
        api_key="sk-ant123456789",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=[{"name": "eda_detect_env", "description": "env", "inputSchema": {"type": "object", "properties": {}}}],
        transport=fake_ant,
    )
    assert r_ant["usage"]["cache_write_tokens"] == 5
    assert r_ant["tool_calls"][0]["name"] == "eda_detect_env"

    def fake_gem(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
        assert ":generateContent" in url
        return {
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "pong"}]}}],
            "usageMetadata": {"promptTokenCount": 50, "cachedContentTokenCount": 20, "candidatesTokenCount": 5},
        }

    p_res = probe_profile(
        {"id": "p3", "protocol": "gemini", "base_url": "https://g.invalid", "model": "gemini-test"},
        api_key="AIzaTestKey1234567890",
        transport=fake_gem,
    )
    assert p_res["ok"] is True and p_res["status"] == "PASS"

    def fake_fail(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
        raise RuntimeError("bad auth AIzaTestKey1234567890")

    p_fail = probe_profile(
        {"id": "p3", "protocol": "gemini", "base_url": "https://g.invalid", "model": "gemini-test"},
        api_key="AIzaTestKey1234567890",
        transport=fake_fail,
    )
    assert p_fail["ok"] is False and "AIzaTestKey1234567890" not in str(p_fail["error"])


def test_ledgers_part_facts_and_datasheet_slicer(tmp_path: Path) -> None:
    req = RequirementsLedger(tmp_path / "run")
    d1 = req.update(target_summary="6L audio board", assumed_items=["4-layer default"], confirmed_items=[])
    assert d1["rev"] == 1 and "4-layer default" in d1["assumed_items"]
    d2 = req.update(confirmed_items=["4-layer default"])
    assert d2["rev"] == 2 and "4-layer default" not in d2["assumed_items"]

    sel = SelectionSession(tmp_path / "run")
    s1 = sel.update(
        decisions=[{"module": "amp", "mpn": "TPA3116", "lcsc": "C99999"}],
        rejected_alternatives=[{"module": "amp", "mpn": "NS4150B", "reason": "VDD max 5.0V < 5.25V USB"}],
    )
    assert s1["rev"] == 1 and s1["rejected_alternatives"][0]["mpn"] == "NS4150B"

    facts = PartFactsStore(tmp_path / "facts")
    facts.save_fact(
        {
            "mpn": "NS4150B",
            "lcsc": "C123456",
            "category": "audio_amp",
            "voltage_limits": "VDD 2.5V–5.0V max",
            "source_ref": "datasheet p.3",
        }
    )
    hits = facts.query_facts("NS4150B")
    assert len(hits) == 1 and hits[0]["voltage_limits"] == "VDD 2.5V–5.0V max"

    md = tmp_path / "ds.md"
    md.write_text("Intro paragraph\n\nAbsolute Max Ratings: VDD_MAX = 5.0V on pin 6.\n\nOther notes.", encoding="utf-8")
    sl = slice_local_datasheet(md, ["VDD_MAX"])
    assert sl["verdict"] == "PASS" and "5.0V" in sl["matches"][0]["excerpt"]

    # Binary/PDF without extractor must return honest UNMEASURED when unreadable
    fake_pdf = tmp_path / "sample.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\nnot-a-valid-pdf")
    sl_pdf = slice_local_datasheet(fake_pdf, ["VDD"])
    assert sl_pdf["verdict"] == "UNMEASURED"


def test_webhook_notifier_cooldown_and_redaction(tmp_path: Path) -> None:
    notifier = WebhookNotifier(config_dir=tmp_path, cooldown_s=60.0)
    notifier.save_config(
        {
            "enabled": True,
            "channel": "feishu",
            "url": "https://hook.example.invalid/robot/1234567890abcdef",
            "events": ["waiting_confirmation", "brake_triggered"],
            "cooldown_s": 60.0,
        }
    )
    sent: list[dict] = []

    def fake_send(url: str, payload: dict, timeout: float) -> dict:
        sent.append(payload)
        return {"ok": True, "status_code": 200}

    r1 = notifier.notify(
        project_id="p1",
        project_name="DemoBoard",
        event_type="waiting_confirmation",
        summary="Key leak guard sk-abcdef1234567890999",
        stage="plan",
        now=100.0,
        sender=fake_send,
    )
    assert r1["ok"] is True and r1["skipped"] is False
    assert "sk-abcdef1234567890999" not in str(sent[0])
    assert "[REDACTED_SECRET]" in str(sent[0])

    # Cooldown suppresses duplicate within 60s
    r2 = notifier.notify(
        project_id="p1",
        project_name="DemoBoard",
        event_type="waiting_confirmation",
        summary="dup",
        now=120.0,
        sender=fake_send,
    )
    assert r2["skipped"] is True and r2["reason"] == "COOLDOWN_ACTIVE"
    assert len(sent) == 1

    # WeCom payload shape
    wc = format_webhook_payload("wecom", event_type="phase_completed", project_name="B", summary="done")
    assert wc["msgtype"] == "text"
