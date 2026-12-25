"""Real ConPTY multi-session & Hook state-machine E2E tests against live `spechub ui`."""

from __future__ import annotations

import time
from pathlib import Path

import httpx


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
