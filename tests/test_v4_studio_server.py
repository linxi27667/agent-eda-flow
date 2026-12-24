"""Stage 1 tests: Studio HTTP/SSE server auth, replay, path traversal guard & plugin bridge."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agent_eda_flow.studio_server import StudioBackend, create_studio_server


def _req(
    base: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    origin: str | None = None,
) -> tuple[int, dict | str]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["X-AEF-Token"] = token
    if origin is not None:
        headers["Origin"] = origin
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def test_studio_server_full_lifecycle(tmp_path: Path) -> None:
    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": "done from mock"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>Studio OK</body></html>", encoding="utf-8")

    bk = StudioBackend(
        workspace_root=tmp_path / "work",
        config_dir=tmp_path / "cfg",
        token="test-session-token-123",
        static_dir=dist,
        transport=fake_transport,
    )
    server, bk = create_studio_server(host="127.0.0.1", port=0, backend=bk)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # 1. Static HTML injects meta token
        code, html = _req(base, "GET", "/")
        assert code == 200 and 'content="test-session-token-123"' in str(html)

        # 2. Public /api/meta carries author + GitHub + 53 MCP count
        code, meta = _req(base, "GET", "/api/meta")
        assert code == 200 and isinstance(meta, dict)
        assert meta["studio_version"] == "4.0.0"
        assert meta["github"] == "linxi27667"
        assert "Jeason Liu" in meta["author"]
        assert meta["mcp_tools_count"] == 53

        # 3. Missing token / foreign origin rejected with 403
        code, _ = _req(base, "GET", "/api/projects")
        assert code == 403
        code, _ = _req(base, "POST", "/api/projects", token="test-session-token-123", body={"name": "X"}, origin="https://evil.example")
        assert code == 403

        # 4. Save profile (key masked on read)
        code, saved = _req(
            base,
            "PUT",
            "/api/profiles",
            token="test-session-token-123",
            body={
                "architect_profile_id": "p1",
                "worker_profile_id": "p1",
                "budget_limit_cny": 5.0,
                "profiles": [{"id": "p1", "preset": "deepseek", "model": "mock", "role": "both", "api_key": "sk-secret-value-5555"}],
            },
        )
        assert code == 200 and "sk-secret-value-5555" not in json.dumps(saved)

        # 5. Create project & run synchronous chat turn
        code, created = _req(base, "POST", "/api/projects", token="test-session-token-123", body={"name": "MyBoard"})
        assert code == 201
        pid = created["project"]["project_id"]

        code, chat = _req(base, "POST", f"/api/projects/{pid}/chat", token="test-session-token-123", body={"message": "hello", "sync": True})
        assert code == 200 and chat["result"]["content"] == "done from mock"

        # 6. SSE replay works with Last-Event-ID / once=1
        code, sse = _req(base, "GET", f"/api/projects/{pid}/events?once=1&last_event_id=0", token="test-session-token-123")
        assert code == 200 and "event: assistant_message" in str(sse)

        # 7. Path traversal guard blocks escaping file reads
        outside = tmp_path / "secret.txt"
        outside.write_text("TOP_SECRET", encoding="utf-8")
        q = urllib.parse.urlencode({"path": str(outside)})
        code, _ = _req(base, "GET", f"/api/projects/{pid}/artifacts/file?{q}", token="test-session-token-123")
        assert code == 403

        # Inside project_dir succeeds
        proj_dir = Path(created["project"]["project_dir"])
        inside = proj_dir / "note.md"
        inside.write_text("OK_NOTE", encoding="utf-8")
        qi = urllib.parse.urlencode({"path": "note.md"})
        code, content = _req(base, "GET", f"/api/projects/{pid}/artifacts/file?{qi}", token="test-session-token-123")
        assert code == 200 and content == "OK_NOTE"

        # 8. Plugin bridge round-trip (context -> queue action -> poll -> result)
        code, _ = _req(base, "POST", "/api/plugin/context", token="test-session-token-123", body={"project_id": pid, "doc": "PCB1", "selected_refs": ["U1"]})
        assert code == 200
        code, queued = _req(base, "POST", "/api/plugin/actions", token="test-session-token-123", body={"action": "highlight_locate", "params": {"refs": ["U1"]}, "project_id": pid})
        assert code == 201
        aid = queued["action"]["id"]
        code, polled = _req(base, "GET", "/api/plugin/actions/poll", token="test-session-token-123")
        assert code == 200 and polled["actions"][0]["id"] == aid
        code, res = _req(base, "POST", f"/api/plugin/actions/{aid}/result", token="test-session-token-123", body={"ok": True, "focused": ["U1"]})
        assert code == 200 and res["action"]["status"] == "completed"
    finally:
        server.shutdown()
        server.server_close()


def test_studio_plugin_ping_projects_and_chat_cabin(tmp_path: Path) -> None:
    captured_prompt: dict[str, str] = {}

    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        for msg in reversed(payload.get("messages") or []):
            if msg.get("role") == "user":
                captured_prompt["text"] = str(msg.get("content") or "")
                break
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "建议检查 **U1** 旁的去耦电容 C12，并修复收费孔（<0.30mm）与倒置丝印。"
                    },
                }
            ],
            "usage": {"prompt_tokens": 80, "completion_tokens": 40},
        }

    bk = StudioBackend(
        workspace_root=tmp_path / "work",
        config_dir=tmp_path / "cfg",
        token="tok-chat-cabin-999",
        transport=fake_transport,
    )
    bk.profile_store.save_config(
        {
            "architect_profile_id": "p1",
            "worker_profile_id": "p1",
            "budget_limit_cny": 5.0,
            "profiles": [{"id": "p1", "preset": "deepseek", "model": "mock", "role": "both", "api_key": "sk-mock-0001"}],
        }
    )
    server, _bk = create_studio_server(host="127.0.0.1", port=0, backend=bk)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # Unauthenticated ping rejected
        code, _ = _req(base, "GET", "/api/plugin/ping")
        assert code == 403

        # Authenticated ping succeeds with CORS header
        req = urllib.request.Request(
            f"{base}/api/plugin/ping",
            headers={"X-AEF-Token": "tok-chat-cabin-999", "Origin": "https://pro.lceda.cn"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ping = json.loads(resp.read().decode("utf-8"))
            assert resp.headers.get("Access-Control-Allow-Origin") == "https://pro.lceda.cn"
        assert ping["ok"] is True and ping["github_handle"] == "@linxi27667"

        # Empty chat rejected with 400
        code, _ = _req(base, "POST", "/api/plugin/chat", token="tok-chat-cabin-999", body={"message": "   "})
        assert code == 400

        # Missing token rejected with 403
        code, _ = _req(base, "POST", "/api/plugin/chat", body={"message": "hi"})
        assert code == 403

        # Valid chat auto-creates project, forwards canvas + cockpit context, extracts refs & actions
        code, chat = _req(
            base,
            "POST",
            "/api/plugin/chat",
            token="tok-chat-cabin-999",
            body={
                "message": "诊断一下这块板子",
                "mode": "free",
                "canvas_snapshot": {"doc": "CtrlBoard4L", "component_count": 48, "copper_layers": 4},
                "cockpit_summary": {"score": 76, "grade": "B", "savings_rmb": 70},
            },
        )
        assert code == 200 and chat["ok"] is True
        assert chat["project_name"] == "CtrlBoard4L"
        assert "U1" in chat["refs"] and "C12" in chat["refs"]
        action_ids = {a["action"] for a in chat["suggested_actions"]}
        assert "highlight_locate" in action_ids
        assert "fix_microvias" in action_ids
        assert "fix_silkscreen" in action_ids
        assert "CtrlBoard4L" in captured_prompt["text"] and '"savings_rmb": 70' in captured_prompt["text"]

        # /api/plugin/projects lists the auto-created project
        code, projs = _req(base, "GET", "/api/plugin/projects", token="tok-chat-cabin-999")
        assert code == 200 and len(projs["projects"]) == 1 and projs["projects"][0]["name"] == "CtrlBoard4L"
    finally:
        server.shutdown()
        server.server_close()


def test_studio_plugin_llm_proxy_and_profiles(tmp_path: Path) -> None:
    captured: dict = {}

    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        captured["url"] = url
        captured["payload"] = payload
        captured["has_auth"] = headers.get("Authorization") == "Bearer sk-proxy-secret-7777"
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_board_overview", "arguments": "{}"},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 12},
        }

    bk = StudioBackend(
        workspace_root=tmp_path / "work",
        config_dir=tmp_path / "cfg",
        token="tok-proxy-123",
        transport=fake_transport,
    )
    bk.profile_store.save_config(
        {
            "architect_profile_id": "arch1",
            "worker_profile_id": "arch1",
            "budget_limit_cny": 5.0,
            "profiles": [
                {
                    "id": "arch1",
                    "preset": "deepseek",
                    "model": "deepseek-chat",
                    "role": "both",
                    "api_key": "sk-proxy-secret-7777",
                }
            ],
        }
    )
    server, _bk = create_studio_server(host="127.0.0.1", port=0, backend=bk)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # 1. GET /api/plugin/ping reports active_model without leaking secret key
        code, ping = _req(base, "GET", "/api/plugin/ping", token="tok-proxy-123")
        assert code == 200 and ping["ok"] is True
        assert ping["active_model"] == "deepseek-chat"
        assert "sk-proxy-secret-7777" not in json.dumps(ping)

        # 2. GET /api/plugin/profiles rejects unauth (403)
        code, _ = _req(base, "GET", "/api/plugin/profiles")
        assert code == 403

        # 2. Authenticated GET /api/plugin/profiles returns CORS header & masks secret key
        req = urllib.request.Request(
            f"{base}/api/plugin/profiles",
            headers={"X-AEF-Token": "tok-proxy-123", "Origin": "https://pro.lceda.cn"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            profs = json.loads(resp.read().decode("utf-8"))
            assert resp.headers.get("Access-Control-Allow-Origin") == "https://pro.lceda.cn"
        assert profs["ok"] is True and profs["architect_profile_id"] == "arch1"
        assert "sk-proxy-secret-7777" not in json.dumps(profs)

        # 3. POST /api/plugin/llm_proxy rejects unauth (403) and empty messages (400)
        code, _ = _req(base, "POST", "/api/plugin/llm_proxy", body={"messages": [{"role": "user", "content": "hi"}]})
        assert code == 403
        code, _ = _req(base, "POST", "/api/plugin/llm_proxy", token="tok-proxy-123", body={"messages": []})
        assert code == 400

        # 4. Valid proxy call forwards messages + tools, preserves tool_calls, includes CORS, never leaks key
        tools = [{"type": "function", "function": {"name": "get_board_overview", "parameters": {"type": "object"}}}]
        req2 = urllib.request.Request(
            f"{base}/api/plugin/llm_proxy",
            data=json.dumps(
                {
                    "use_studio_profile": True,
                    "messages": [{"role": "user", "content": "看看板子情况"}],
                    "tools": tools,
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-AEF-Token": "tok-proxy-123",
                "Origin": "https://pro.lceda.cn",
            },
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as resp:
            proxied = json.loads(resp.read().decode("utf-8"))
            assert resp.headers.get("Access-Control-Allow-Origin") == "https://pro.lceda.cn"
        assert proxied["ok"] is True
        assert captured["url"].endswith("/chat/completions")
        assert captured["has_auth"] is True
        assert captured["payload"]["tools"] == tools
        msg = proxied["response"]["choices"][0]["message"]
        assert msg["tool_calls"][0]["function"]["name"] == "get_board_overview"
        assert "sk-proxy-secret-7777" not in json.dumps(proxied)

        # 5. Raw TCP HTTP/1.1 Transfer-Encoding: chunked (matching Electron/EasyEDA Pro V4.1.128)
        import socket

        chunk_payload = json.dumps(
            {
                "use_studio_profile": True,
                "messages": [{"role": "user", "content": "chunked hello"}],
            }
        ).encode("utf-8")
        part1, part2 = chunk_payload[:25], chunk_payload[25:]
        chunked_body = (
            f"{len(part1):x}\r\n".encode("ascii")
            + part1
            + b"\r\n"
            + f"{len(part2):x}\r\n".encode("ascii")
            + part2
            + b"\r\n0\r\n\r\n"
        )
        raw_req = (
            b"POST /api/plugin/llm_proxy HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{port}\r\n".encode("ascii")
            + b"Origin: https://pro.lceda.cn\r\n"
            + b"Content-Type: application/json\r\n"
            + b"X-AEF-Token: tok-proxy-123\r\n"
            + b"Transfer-Encoding: chunked\r\n"
            + b"Connection: close\r\n\r\n"
            + chunked_body
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(raw_req)
            chunks_rx = []
            while True:
                buf = sock.recv(4096)
                if not buf:
                    break
                chunks_rx.append(buf)
        raw_resp = b"".join(chunks_rx).decode("utf-8", errors="replace")
        head_txt, _, body_txt = raw_resp.partition("\r\n\r\n")
        assert "200 OK" in head_txt
        assert "Access-Control-Allow-Private-Network: true" in head_txt
        parsed_chunked = json.loads(body_txt)
        assert parsed_chunked["ok"] is True
        assert captured["payload"]["messages"][0]["content"] == "chunked hello"
    finally:
        server.shutdown()
        server.server_close()


def test_studio_plugin_engine_bridge_roundtrip(tmp_path: Path) -> None:
    import base64
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("project.json", json.dumps({"name": "DemoZip"}))
    epro_bytes = buf.getvalue()
    epro_b64 = base64.b64encode(epro_bytes).decode("ascii")

    turn_calls = {"n": 0}

    def fake_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
        turn_calls["n"] += 1
        if turn_calls["n"] == 1:
            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc_gate",
                                    "function": {
                                        "name": "studio_emit_plan_gate",
                                        "arguments": json.dumps({"summary": "2L Carbon-A4 演示板方案"}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": "已完成 **U1** 审查与验证"}}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 12},
        }

    bk = StudioBackend(
        workspace_root=tmp_path / "work",
        config_dir=tmp_path / "cfg",
        token="tok-eng-42",
        transport=fake_transport,
    )
    bk.profile_store.save_config(
        {
            "architect_profile_id": "p1",
            "worker_profile_id": "p1",
            "budget_limit_cny": 5.0,
            "profiles": [{"id": "p1", "preset": "deepseek", "model": "mock-eng", "role": "both", "api_key": "sk-mock-eng-9999"}],
        }
    )
    server, _bk = create_studio_server(host="127.0.0.1", port=0, backend=bk)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # 1. Ping exposes engine_ready + mcp_tools_count
        code, ping = _req(base, "GET", "/api/plugin/ping", token="tok-eng-42")
        assert code == 200 and ping["engine_ready"] is True and ping["mcp_tools_count"] == 53

        # 2. Upload rejects non-ZIP bytes and accepts real ZIP magic
        code, _ = _req(base, "POST", "/api/plugin/epro2/upload", token="tok-eng-42", body={"base64": base64.b64encode(b"not-a-zip").decode()})
        assert code == 400
        code, up = _req(
            base,
            "POST",
            "/api/plugin/epro2/upload",
            token="tok-eng-42",
            body={"name": "DemoBoard", "base64": epro_b64, "canvas_snapshot": {"doc": "PCB1", "component_count": 8}},
        )
        assert code == 200 and up["ok"] is True and up["size_bytes"] == len(epro_bytes)
        pid = up["project_id"]

        # 3. Mode switch works
        code, mres = _req(base, "POST", "/api/plugin/engine/mode", token="tok-eng-42", body={"project_id": pid, "mode": "strict"})
        assert code == 200 and mres["copilot_mode"] == "strict"

        # 4. Sync chat pauses on plan gate
        code, chat = _req(
            base,
            "POST",
            "/api/plugin/engine/chat",
            token="tok-eng-42",
            body={"project_id": pid, "message": "先出方案", "mode": "free", "sync": True},
        )
        assert code == 200 and chat["ok"] is True
        assert chat["result"]["status"] == "WAITING_CONFIRMATION"

        # 5. Poll returns events + snapshot with exportable board
        code, polled = _req(base, "GET", f"/api/plugin/engine/poll?project_id={pid}&after_id=0", token="tok-eng-42")
        assert code == 200 and polled["ok"] is True
        assert polled["snapshot"]["has_exportable_board"] is True
        gate = polled["snapshot"]["plan_gate"]
        assert gate and gate["status"] == "WAITING_CONFIRMATION"

        # 6. Approve plan gate (without auto_continue thread race)
        code, gres = _req(
            base,
            "POST",
            "/api/plugin/engine/gate",
            token="tok-eng-42",
            body={"project_id": pid, "action": "approve", "plan_hash": gate["plan_hash"], "auto_continue": False},
        )
        assert code == 200 and gres["ok"] is True and gres["plan_gate"]["status"] == "APPROVED"

        # 7. Follow-up sync chat finishes & poll extracts refs
        code, chat2 = _req(
            base,
            "POST",
            "/api/plugin/engine/chat",
            token="tok-eng-42",
            body={"project_id": pid, "message": "继续验收", "sync": True},
        )
        assert code == 200 and chat2["ok"] is True
        code, polled2 = _req(base, "GET", f"/api/plugin/engine/poll?project_id={pid}&after_id={chat2['last_event_id']}", token="tok-eng-42")
        assert code == 200 and "U1" in polled2["refs"]

        # 8. Cancel endpoint responds cleanly
        code, cres = _req(base, "POST", "/api/plugin/engine/cancel", token="tok-eng-42", body={"project_id": pid})
        assert code == 200 and cres["ok"] is True

        # 9. Direct .epro2 export round-trip returns identical bytes
        code, exp = _req(base, "POST", "/api/plugin/engine/export_epro2", token="tok-eng-42", body={"project_id": pid})
        assert code == 200 and exp["ok"] is True and exp["source"] == "direct_epro2"
        assert base64.b64decode(exp["base64"]) == epro_bytes

        # 10. Deep audit returns honest UNMEASURED on dummy zip without crashing (and includes power_graph)
        code, aud = _req(base, "POST", "/api/plugin/engine/audit_board", token="tok-eng-42", body={"project_id": pid})
        assert code == 200 and aud["ok"] is True
        assert aud["pcb_audit"]["verdict"] == "UNMEASURED"
        assert "power_graph" in aud

        # 11. Engine projects list & unauth rejection
        code, _ = _req(base, "GET", "/api/plugin/engine/projects")
        assert code == 403
        code, projs = _req(base, "GET", "/api/plugin/engine/projects", token="tok-eng-42")
        assert code == 200 and projs["ok"] is True
        assert any(p["project_id"] == pid and p["has_exportable_board"] is True for p in projs["projects"])

        # 12. run_pcb_pipeline rejects unauth (403) and unknown project (404)
        code, _ = _req(base, "POST", "/api/plugin/engine/run_pcb_pipeline", body={"project_id": pid})
        assert code == 403
        code, _ = _req(base, "POST", "/api/plugin/engine/run_pcb_pipeline", token="tok-eng-42", body={"project_id": "missing"})
        assert code == 404
    finally:
        server.shutdown()
        server.server_close()
