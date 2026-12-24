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


def test_transient_http_502_retry_and_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import urllib.error
    import urllib.request

    from agent_eda_flow import llm_gateway

    monkeypatch.setattr(llm_gateway, "_RETRY_BACKOFF_S", (0.0, 0.0))

    class _FakeResp:
        def __init__(self, data: bytes, ctype: str = "application/json") -> None:
            self._buf = io.BytesIO(data)
            self.headers = {"Content-Type": ctype}

        def read(self) -> bytes:
            return self._buf.read()

        def __iter__(self):
            return iter(self._buf)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # 1. _default_http_json: 2x HTTP 502 then 200 JSON succeeds on attempt 3
    calls = {"n": 0}

    def fake_open_json(req, timeout=0):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"error code: 502"))
        return _FakeResp(json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_open_json)
    res_json = llm_gateway._default_http_json("https://x.invalid/v1/chat/completions", {}, {"model": "m"}, 10.0)
    assert calls["n"] == 3 and res_json["choices"][0]["message"]["content"] == "ok"

    # 2. _http_post_openai_stream: 2x HTTP 502 then 200 SSE succeeds on attempt 3
    calls["n"] = 0
    sse_payload = (
        b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":1}}\n\n'
        b"data: [DONE]\n\n"
    )

    def fake_open_sse(req, timeout=0):
        calls["n"] += 1
        if calls["n"] < 3:
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"error code: 502"))
        return _FakeResp(sse_payload, ctype="text/event-stream")

    monkeypatch.setattr(urllib.request, "urlopen", fake_open_sse)
    chunks: list[str] = []
    res_sse = llm_gateway._http_post_openai_stream(
        "https://x.invalid/v1/chat/completions", {}, {"model": "m"}, timeout_s=10.0, stream_callback=chunks.append
    )
    assert calls["n"] == 3
    assert res_sse["choices"][0]["message"]["content"] == "hi"
    assert chunks == ["hi"]

    # 3. 3x HTTP 502 exhausts retries and raises RuntimeError mentioning HTTP 502
    calls["n"] = 0

    def fake_open_always_502(req, timeout=0):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"error code: 502"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_open_always_502)
    with pytest.raises(RuntimeError, match="HTTP 502"):
        llm_gateway._default_http_json("https://x.invalid/v1/chat/completions", {}, {"model": "m"}, 10.0)
    assert calls["n"] == 3

    # 4. Non-retryable HTTP 401 fails immediately on attempt 1
    calls["n"] = 0

    def fake_open_401(req, timeout=0):
        calls["n"] += 1
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_open_401)
    with pytest.raises(RuntimeError, match="HTTP 401"):
        llm_gateway._default_http_json("https://x.invalid/v1/chat/completions", {}, {"model": "m"}, 10.0)
    assert calls["n"] == 1


def test_openai_sse_streams_reasoning_content_and_inline_think_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.request

    from agent_eda_flow import llm_gateway

    class _FakeSseResp:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)
            self.headers = {"Content-Type": "text/event-stream"}

        def __iter__(self):
            return iter(self._buf)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    # Case 1: delta.reasoning_content streaming
    sse_rc = (
        b'data: {"choices":[{"delta":{"reasoning_content":"check D1 "},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"reasoning_content":"pin 5 +5V"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"All clear."},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":8}}\n\n'
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _FakeSseResp(sse_rc))
    r_chunks: list[str] = []
    c_chunks: list[str] = []
    res1 = llm_gateway._http_post_openai_stream(
        "https://x.invalid/v1/chat/completions",
        {},
        {"model": "deepseek-v4.1-flash-1214"},
        timeout_s=10.0,
        stream_callback=c_chunks.append,
        reasoning_callback=r_chunks.append,
    )
    assert "".join(r_chunks) == "check D1 pin 5 +5V"
    assert "".join(c_chunks) == "All clear."
    assert res1["choices"][0]["message"]["content"] == "All clear."

    # Case 2: inline <think>...</think> split out of delta.content
    sse_inline = (
        b'data: {"choices":[{"delta":{"content":"<think>step A "},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"step B</think>Final answer."},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":6}}\n\n'
        b"data: [DONE]\n\n"
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _FakeSseResp(sse_inline))
    r2: list[str] = []
    c2: list[str] = []
    res2 = llm_gateway._http_post_openai_stream(
        "https://x.invalid/v1/chat/completions",
        {},
        {"model": "deepseek-r1"},
        timeout_s=10.0,
        stream_callback=c2.append,
        reasoning_callback=r2.append,
    )
    assert "".join(r2) == "step A step B"
    assert "<think>" not in "".join(c2) and "</think>" not in "".join(c2)
    assert "".join(c2) == "Final answer."
    assert res2["choices"][0]["message"]["content"] == "Final answer."
