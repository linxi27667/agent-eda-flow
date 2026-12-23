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
