"""Business tests: dual-column workbench, concurrent multi-project Claude sessions, search-first creation."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from spec_hub.storage import resolve_paths
from spec_hub.workbench import create_app


def _shell_cmd() -> str:
    return "cmd.exe" if sys.platform == "win32" else "/bin/sh"


def test_multi_project_concurrent_sessions_and_search_first_creation(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()

    app = create_app(resolve_paths(tmp_path / "hub-data"))

    with TestClient(app) as client:
        # Offline workbench with bundled xterm.js (zero external CDN)
        page = client.get("/")
        assert page.status_code == 200
        assert "/static/vendor/xterm/xterm.js" in page.text
        assert "cdn." not in page.text.lower()
        assert client.get("/static/vendor/xterm/xterm.js").status_code == 200

        # Register 2 projects & create 2 specs
        assert client.post("/api/projects", json={"name": "proj-a", "root_path": str(proj_a)}).status_code == 200
        assert client.post("/api/projects", json={"name": "proj-b", "root_path": str(proj_b)}).status_code == 200
        assert client.post("/api/specs", json={"slug": "spec-a", "project": "proj-a", "title": "Alpha 并发测试"}).status_code == 200
        assert client.post("/api/specs", json={"slug": "spec-b", "project": "proj-b", "title": "Beta 并发测试"}).status_code == 200

        # Start 2 concurrent sessions in isolated project working directories
        sa = client.post("/api/specs/spec-a/session", json={"command": _shell_cmd()}).json()
        sb = client.post("/api/specs/spec-b/session", json={"command": _shell_cmd()}).json()
        assert Path(sa["cwd"]).resolve() == proj_a.resolve()
        assert Path(sb["cwd"]).resolve() == proj_b.resolve()

        # Run command in Session A, switch to Session B, then switch back and verify buffer replay
        with client.websocket_connect(f"/ws/terminal/{sa['session_id']}") as ws_a:
            ws_a.send_text(json.dumps({"type": "input", "data": "echo SESSION_A_ALIVE\r\n"}))
            buf_a = ""
            deadline = time.time() + 5.0
            while time.time() < deadline and "SESSION_A_ALIVE" not in buf_a:
                msg = json.loads(ws_a.receive_text())
                if msg.get("type") == "output":
                    buf_a += msg["data"]
            assert "SESSION_A_ALIVE" in buf_a

        with client.websocket_connect(f"/ws/terminal/{sb['session_id']}") as ws_b:
            ws_b.send_text(json.dumps({"type": "input", "data": "echo SESSION_B_ALIVE\r\n"}))
            buf_b = ""
            deadline = time.time() + 5.0
            while time.time() < deadline and "SESSION_B_ALIVE" not in buf_b:
                msg = json.loads(ws_b.receive_text())
                if msg.get("type") == "output":
                    buf_b += msg["data"]
            assert "SESSION_B_ALIVE" in buf_b

        with client.websocket_connect(f"/ws/terminal/{sa['session_id']}") as ws_a_reattach:
            replayed = json.loads(ws_a_reattach.receive_text())
            assert replayed["type"] == "output"
            assert "SESSION_A_ALIVE" in replayed["data"]

        # Search-first create-spec workflow injects related historical specs
        cs = client.post(
            "/api/sessions/create-spec",
            json={
                "project": "proj-a",
                "idea": "Alpha 扩展能力",
                "reference_slugs": ["spec-a"],
                "command": _shell_cmd(),
            },
        )
        assert cs.status_code == 200
        body = cs.json()
        assert body["session"]["mode"] == "create"
        assert [r["slug"] for r in body["reference_specs"]] == ["spec-a"]
        assert "spec-a" in body["prompt"]

    # Server teardown leaves zero zombie child processes
    for sess in app.state.sessions.list_sessions():
        assert sess["status"] == "exited"


def test_claude_hook_state_machine_and_authoritative_session_id_sync(tmp_path: Path) -> None:
    proj = tmp_path / "hook-proj"
    proj.mkdir()
    app = create_app(resolve_paths(tmp_path / "hub-data"))

    with TestClient(app) as client:
        assert client.post("/api/projects", json={"name": "hook-proj", "root_path": str(proj)}).status_code == 200
        assert client.post("/api/specs", json={"slug": "hook-spec", "project": "hook-proj", "title": "Hook 状态机"}).status_code == 200

        sess = client.post("/api/specs/hook-spec/session", json={"command": _shell_cmd()}).json()
        sid = sess["session_id"]

        # 1. SessionStart reports authoritative Claude session_id + transcript_path -> status becomes idle
        real_uuid = "11111111-2222-3333-4444-555555555555"
        r1 = client.post(
            f"/api/sessions/{sid}/hook",
            json={
                "hook_event_name": "SessionStart",
                "session_id": real_uuid,
                "transcript_path": str(tmp_path / f"{real_uuid}.jsonl"),
            },
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "idle"
        assert r1.json()["claude_session_id"] == real_uuid

        # Verify DB spec record synced to authoritative Claude session_id
        spec_after = client.get("/api/specs/hook-spec").json()
        assert spec_after["claude_session_id"] == real_uuid
        assert spec_after["session"]["status"] == "idle"
        assert spec_after["session"]["hook_driven"] is True

        # 2. PreToolUse -> running with active_tool
        r2 = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "PreToolUse", "tool_name": "Bash"},
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "running"
        assert r2.json()["active_tool"] == "Bash"

        # 3. PermissionRequest -> waiting (deterministic, not heuristic)
        r3 = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        )
        assert r3.status_code == 200
        assert r3.json()["status"] == "waiting"

        # 4. Stop -> idle and clears active_tool
        r4 = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop"},
        )
        assert r4.status_code == 200
        assert r4.json()["status"] == "idle"
        assert r4.json()["active_tool"] is None

        # 5. Interactive `/resume` switches sessionId in ~/.claude/sessions/<pid>.json -> snapshot syncs DB
        switched_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        sess_obj = app.state.sessions.get_session(sid)
        assert sess_obj is not None
        fake_pid = getattr(sess_obj.pty, "pid", None)
        assert fake_pid is not None
        from unittest.mock import patch

        with patch(
            "spec_hub.workbench.sessions._read_claude_pid_session_file",
            return_value={"pid": fake_pid, "sessionId": switched_uuid},
        ):
            synced = app.state.sessions.sync_session_from_pid_file(sess_obj)
            assert synced == switched_uuid

        spec_switched = client.get("/api/specs/hook-spec").json()
        assert spec_switched["claude_session_id"] == switched_uuid


def test_hook_bridge_handles_utf8_chinese_stdin_without_pythonutf8() -> None:
    import http.server
    import os
    import subprocess
    import threading

    received: list[dict] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            received.append(json.loads(body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    bridge = Path(__file__).resolve().parent.parent / "spec_hub" / "workbench" / "hook_bridge.py"
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    env["SPECHUB_HOOK_URL"] = f"http://127.0.0.1:{port}/api/sessions/s1/hook"

    # Odd-byte UTF-8 Chinese text ("中" = 3 bytes) used to trigger Windows GBK surrogate errors.
    payload = json.dumps(
        {"hook_event_name": "UserPromptSubmit", "prompt": "中"}, ensure_ascii=False
    ).encode("utf-8")
    try:
        proc = subprocess.run(
            [sys.executable, str(bridge)],
            input=payload,
            capture_output=True,
            env=env,
            timeout=10,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert proc.returncode == 0
    assert proc.stderr == b""
    assert len(received) == 1
    assert received[0]["hook_event_name"] == "UserPromptSubmit"
    assert received[0]["prompt"] == "中"


def test_session_end_clear_keeps_live_pty_and_dispatch_phase_reuses_session(tmp_path: Path) -> None:
    proj = tmp_path / "clear-proj"
    proj.mkdir()
    app = create_app(resolve_paths(tmp_path / "hub-data"))

    with TestClient(app) as client:
        assert client.post("/api/projects", json={"name": "clear-proj", "root_path": str(proj)}).status_code == 200
        assert client.post("/api/specs", json={"slug": "clear-spec", "project": "clear-proj", "title": "Clear 会话复用"}).status_code == 200

        sess = client.post("/api/specs/clear-spec/session", json={"command": _shell_cmd()}).json()
        sid = sess["session_id"]

        # Simulate `/clear`: Claude emits SessionEnd followed immediately by SessionStart on the same live PTY
        old_uuid = "11111111-1111-1111-1111-111111111111"
        new_uuid = "22222222-2222-2222-2222-222222222222"
        r_start = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "SessionStart", "session_id": old_uuid},
        )
        assert r_start.status_code == 200

        r_end = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "SessionEnd", "reason": "clear", "session_id": old_uuid},
        )
        assert r_end.status_code == 200
        assert r_end.json()["status"] == "idle"

        r_restart = client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "SessionStart", "source": "clear", "session_id": new_uuid},
        )
        assert r_restart.status_code == 200
        assert r_restart.json()["status"] == "idle"
        assert r_restart.json()["claude_session_id"] == new_uuid

        # Dispatching P1 must reuse the live PTY session rather than spawning a second process/session
        dispatched = client.post("/api/specs/clear-spec/dispatch-phase", json={"phase": "P1"})
        assert dispatched.status_code == 200
        body = dispatched.json()
        assert body["session"]["session_id"] == sid
        assert body["session"]["claude_session_id"] == new_uuid
        assert body["status"] == "in_progress"
