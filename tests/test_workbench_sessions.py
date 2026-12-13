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
