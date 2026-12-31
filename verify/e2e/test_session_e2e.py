"""Real ConPTY multi-session & Hook state-machine E2E tests against live `spechub ui`."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from spec_hub.storage import resolve_paths
from spec_hub.workbench import create_app
from workbench_checks import cli, record_transcript


def test_real_conpty_multi_session_hooks_clear_and_verify_isolation(live_workbench) -> None:
    with httpx.Client(base_url=live_workbench.base_url, timeout=15.0) as client:
        # Create a dedicated spec for session E2E so it runs cleanly regardless of test order
        slug = "e2e-session-hooks"
        assert client.post(
            "/api/specs",
            json={
                "slug": slug,
                "project": "alpha-app",
                "title": "ConPTY 多会话与 Hook 状态机 E2E",
                "no_hooks": True,
            },
        ).status_code == 200

        # 1. Start main ConPTY session
        main_sess = client.post(f"/api/specs/{slug}/session", json={}).json()
        main_sid = main_sess["session_id"]
        assert main_sess["status"] != "exited"

        # 2. Hook state transitions + `/clear` must NOT mark live PTY as exited
        uuid_v1 = "aaaa1111-1111-1111-1111-111111111111"
        uuid_v2 = "bbbb2222-2222-2222-2222-222222222222"

        assert client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "SessionStart", "session_id": uuid_v1},
        ).json()["status"] == "idle"
        assert client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "PreToolUse", "tool_name": "Bash"},
        ).json()["status"] == "running"
        assert client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
        ).json()["status"] == "waiting"
        assert client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "Stop"},
        ).json()["status"] == "idle"

        # Simulate `/clear`
        r_clear = client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "SessionEnd", "reason": "clear", "session_id": uuid_v1},
        ).json()
        assert r_clear["status"] == "idle"

        r_restarted = client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "SessionStart", "source": "clear", "session_id": uuid_v2},
        ).json()
        assert r_restarted["status"] == "idle"
        assert r_restarted["claude_session_id"] == uuid_v2

        # dispatch-phase must reuse the same live PTY session rather than spawning a new one
        dispatched = client.post(
            f"/api/specs/{slug}/dispatch-phase",
            json={"phase": "P1"},
        ).json()
        assert dispatched["session"]["session_id"] == main_sid
        assert dispatched["status"] == "in_progress"

        # 3. Launch 2 parallel Verify sessions; verify isolation & non-overwrite of main claude_session_id
        v_resp = client.post(
            f"/api/specs/{slug}/verify-sessions",
            json={
                "changed_projects": ["alpha-app", "beta-lib"],
                "verifies": [
                    {"project": "alpha-app", "name": "ui-smoke"},
                    {"project": "beta-lib", "name": "perf-check"},
                ],
                "note": "ConPTY 多会话 E2E",
            },
        )
        assert v_resp.status_code == 200
        v1, v2 = v_resp.json()["sessions"]
        assert Path(v1["output_dir"]).is_dir()
        assert Path(v2["output_dir"]).is_dir()

        # Verify Hook updates do NOT clobber spec's main `claude_session_id`
        assert client.post(
            f"/api/sessions/{v1['session_id']}/hook",
            json={
                "hook_event_name": "UserPromptSubmit",
                "session_id": "cccc3333-3333-3333-3333-333333333333",
            },
        ).json()["status"] == "running"

        spec_now = client.get(f"/api/specs/{slug}").json()
        assert spec_now["claude_session_id"] == uuid_v2
        assert [s["session_id"] for s in spec_now["sessions"]] == [
            main_sid,
            v1["session_id"],
            v2["session_id"],
        ]

        # Wait briefly for ConPTY banner to flush into terminal.log
        tlog_path = Path(v1["terminal_log_path"])
        deadline = time.time() + 5.0
        while time.time() < deadline and (not tlog_path.is_file() or tlog_path.stat().st_size == 0):
            time.sleep(0.1)
        assert tlog_path.is_file() and tlog_path.stat().st_size > 0

        # Stop hook blocks ONCE when report.md is absent, then allows on retry
        stop1 = client.post(
            f"/api/sessions/{v1['session_id']}/hook",
            json={"hook_event_name": "Stop"},
        ).json()
        assert stop1["status"] == "running"
        assert stop1["hook_output"]["decision"] == "block"

        stop2 = client.post(
            f"/api/sessions/{v1['session_id']}/hook",
            json={"hook_event_name": "Stop"},
        ).json()
        assert stop2["status"] == "idle"
        assert "hook_output" not in stop2

        assert v1["output_dir"] != v2["output_dir"]
        for tab in (v1, v2):
            log = Path(tab["terminal_log_path"])
            assert log == Path(tab["output_dir"]) / "terminal.log"
            assert log.read_bytes().strip()
        Path(v2["report_path"]).write_text("# Fail — synthetic evidence only", encoding="utf-8")
        stop = client.post(f"/api/sessions/{v2['session_id']}/hook", json={"hook_event_name": "Stop"}).json()
        assert stop["status"] == "idle" and "hook_output" not in stop

        # 4. SubagentStart keeps main session `running` across intermediate Stop until SubagentStop
        sub_start = client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "SubagentStart", "agent_id": "e2e-sub-1"},
        ).json()
        assert sub_start["status"] == "running"
        stop_during_sub = client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "Stop", "last_assistant_message": "等待 Subagent…"},
        ).json()
        assert stop_during_sub["status"] == "running"
        client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "SubagentStop", "agent_id": "e2e-sub-1"},
        )
        stop_after_sub = client.post(
            f"/api/sessions/{main_sid}/hook",
            json={"hook_event_name": "Stop", "last_assistant_message": "[TASK:passed]"},
        ).json()
        assert stop_after_sub["status"] == "idle"

        # 5. Closing verify sessions removes them cleanly without affecting main session
        assert client.delete(f"/api/sessions/{v1['session_id']}").status_code == 200
        assert client.delete(f"/api/sessions/{v2['session_id']}").status_code == 200

        spec_after = client.get(f"/api/specs/{slug}").json()
        assert [s["session_id"] for s in spec_after["sessions"]] == [main_sid]
        assert spec_after["session"]["status"] != "exited"

        # Clean up main session as well
        assert client.delete(f"/api/sessions/{main_sid}").status_code == 200


def test_websocket_close_codes(workbench_output_dir):
    # Uvicorn maps both pre-accept closes to HTTP 403. Observe ASGI codes separately.
    with TestClient(create_app(resolve_paths(workbench_output_dir / "data"))) as client:
        for origin, code in (("https://invalid.example", 4403), ("http://testserver", 4404)):
            with pytest.raises(WebSocketDisconnect) as closed:
                with client.websocket_connect("/ws/terminal/missing", headers={"origin": origin}):
                    pytest.fail("Unexpected handshake")
            assert closed.value.code == code


def _receive(ws, kind, marker="", since=0, excluded=()):
    deadline = time.monotonic() + 60
    tail = ""
    while time.monotonic() < deadline:
        try:
            event = json.loads(ws.recv(timeout=max(0, deadline - time.monotonic())))
        except TimeoutError:
            break
        if event["type"] == "output":
            assert event["seq"] > since
            since = event["seq"]
            tail = (tail + event["data"])[-4096:]
            assert not any(token in tail for token in excluded), tail[-300:]
        if event["type"] == kind and marker in tail:
            return event
    pytest.fail(f"Missing {kind} {marker}: {tail[-300:]}")


def test_websocket_replay_and_isolation(live_workbench):
    hub = live_workbench
    base = hub.base_url.replace("http://", "ws://") + "/ws/terminal/"

    def terminal(sid, since=0, origin=hub.base_url):
        return connect(f"{base}{sid}?since={since}", origin=origin, proxy=None, max_size=4_000_000)

    with httpx.Client(base_url=hub.base_url) as client:
        client.post("/api/specs", json={"slug": "other", "project": "unrelated-proj"}).raise_for_status()
        a, b = [client.post(f"/api/specs/{slug}/session", json={}).json()["session_id"]
                for slug in (hub.spec_slug, "other")]
        for sid, origin in ((a, "https://invalid.example"), ("unknown", hub.base_url)):
            with pytest.raises(InvalidStatus) as rejected:
                terminal(sid, origin=origin)
            assert rejected.value.response.status_code == 403
        with terminal(a) as left, terminal(b) as right:
            left.send(json.dumps({"type": "resize", "cols": 112, "rows": 37}))
            left.send('{"type":"ping"}')
            assert _receive(left, "pong")["status"] in {"running", "idle"}
            sessions = {s["session_id"]: s for s in client.get("/api/sessions").json()}
            assert (sessions[a]["cols"], sessions[a]["rows"]) == (112, 37)
            left.send("rem LEFT_123\r")
            right.send(json.dumps({"type": "input", "data": "echo RIGHT_456\r"}))
            _receive(left, "output", "LEFT_123")
            _receive(right, "output", "RIGHT_456")
        for sid, excluded in ((a, "RIGHT_456"), (b, "LEFT_123")):
            with terminal(sid) as ws:
                snapshot = _receive(ws, "output")
                assert excluded not in snapshot["data"]
                if sid == a:
                    seq = snapshot["seq"]
        with terminal(a, seq) as ws:
            ws.send("rem MISSED_789\r")
            _receive(ws, "output", "MISSED_789", seq)
        with terminal(a, seq) as ws:
            replay = _receive(ws, "output", since=seq)
            assert not replay["reset"] and replay["data"].count("MISSED_789") == 1
            assert "LEFT_123" not in replay["data"] and "RIGHT_456" not in replay["data"]
            ws.send("echo NEXT_789\r")
            event = _receive(ws, "output", "NEXT_789", replay["seq"], excluded=("MISSED_789", "LEFT_123", "RIGHT_456"))
            assert not event.get("reset")
            (hub.alpha_root / "flood.txt").write_text(("x" * 100 + "\n") * 21000 + "BUFFER_END\n")
            ws.send("type flood.txt\r")
            last = _receive(ws, "output", "BUFFER_END", event["seq"])
        with terminal(a, seq) as ws:
            snapshot = _receive(ws, "output")
            assert snapshot["reset"] and "BUFFER_END" in snapshot["data"]
            assert snapshot["seq"] >= last["seq"] and "MISSED_789" not in snapshot["data"]
            ws.send("exit\r")
            assert _receive(ws, "exit")["status"] == "exited"


def test_resume_and_fresh_main(start_workbench, agent_bin):
    with start_workbench("m") as hub, httpx.Client(base_url=hub.base_url) as client:
        url = f"/api/specs/{hub.spec_slug}/session"
        main = client.post(url, json={}).raise_for_status().json()
        old = "old"
        record_transcript(hub, client, main, old)
    with start_workbench("m", restart=True, agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        resumed = client.post(url, json={}).raise_for_status().json()
        assert resumed["resumed"] and resumed["claude_session_id"] == old
        assert Path(resumed["cwd"]) == hub.alpha_root
        base = hub.base_url.replace("http://", "ws://") + "/ws/terminal/"
        with connect(base + resumed["session_id"], origin=hub.base_url, proxy=None) as ws:
            _receive(ws, "output", f"Binding --resume {old}")
        fresh = client.post(url, json={"resume": False, "reuse_existing": False}).raise_for_status().json()
        assert not fresh["resumed"] and fresh["session_id"] != resumed["session_id"]
        new = fresh["claude_session_id"]
        assert new and new != old
        with connect(base + fresh["session_id"], origin=hub.base_url, proxy=None) as ws:
            _receive(ws, "output", f"Binding --session-id {new}")
        history = cli(hub, "sessions", hub.spec_slug)
        assert {s["claude_session_id"] for s in history} == {old, new}


def test_resume_rejects_other_directory_and_chat(start_workbench, agent_bin):
    with start_workbench("x") as hub, httpx.Client(base_url=hub.base_url) as client:
        url = f"/api/specs/{hub.spec_slug}"
        main = client.post(url + "/session", json={}).raise_for_status().json()
        # The saved ID exists, but its only transcript belongs to a different project.
        record_transcript(hub, client, {**main, "cwd": str(hub.unrelated_root)}, "elsewhere")
        chat = client.post(url + "/chat-sessions", json={}).raise_for_status().json()["session"]
        assert chat["cwd"] == main["cwd"]
        record_transcript(hub, client, chat, "side")
        assert client.get(url).json()["claude_session_id"] == "elsewhere"
        prior = cli(hub, "sessions", hub.spec_slug)
        assert {(s["mode"], s["claude_session_id"]) for s in prior} == {
            ("implement", "elsewhere"), ("chat", "side"),
        }
    with start_workbench("x", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url
    ) as client:
        opened = client.post(url + "/session", json={"resume": True}).raise_for_status().json()
        fresh = opened["claude_session_id"]
        assert not opened["resumed"] and fresh and fresh not in {"elsewhere", "side"}
        assert Path(opened["cwd"]) == hub.alpha_root
        history = cli(hub, "sessions", hub.spec_slug)
        assert {s["claude_session_id"] for s in history} == {"elsewhere", "side", fresh}
