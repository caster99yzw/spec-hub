"""Business tests: dual-column workbench, concurrent multi-project Claude sessions, search-first creation."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spec_hub.config import resolve_paths
from spec_hub.app import create_app
from tests.fakes import FakePtyProcess


def _shell_cmd() -> str:
    return "cmd.exe" if sys.platform == "win32" else "/bin/sh"


class TestWorkbenchSessions(unittest.TestCase):
    def setUp(self) -> None:
        from spec_hub.core import distill as dist_mod
        from spec_hub.runtime import claude as sess_mod

        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._td.name).resolve()
        self.addCleanup(self._td.cleanup)

        # Keep legacy terminal tests independent of installed agents and network access.
        env = patch.dict("os.environ", {"SPECHUB_PTY_CMD": _shell_cmd()})
        env.start()
        self.addCleanup(env.stop)
        p1 = patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn)
        p2 = patch.object(
            dist_mod,
            "run_headless_claude_distill",
            lambda prompt, *, cwd=None, timeout=180: "NO_LESSON",
        )
        real_ensure = sess_mod._ensure_claude_workspace_trusted
        isolated_claude_json = self.tmp_path / ".test-claude.json"
        p3 = patch.object(
            sess_mod,
            "_ensure_claude_workspace_trusted",
            lambda cwd, claude_json_path=None: real_ensure(
                cwd,
                claude_json_path=claude_json_path or isolated_claude_json,
            ),
        )
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def test_multi_project_concurrent_sessions_and_search_first_creation(self) -> None:
        tmp_path = self.tmp_path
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

            # Streamlined create-spec workflow guides autonomous `spechub catalog` recall (no FTS5 pre-selection)
            cs = client.post(
                "/api/sessions/create-spec",
                json={
                    "project": "proj-a",
                    "idea": "Alpha 扩展能力",
                    "command": _shell_cmd(),
                },
            )
            assert cs.status_code == 200
            body = cs.json()
            assert body["session"]["mode"] == "create"
            assert "reference_specs" not in body
            assert "spechub catalog" in body["prompt"]
            assert "{{REFERENCE_SPECS}}" not in body["prompt"]

            # Semantic enhance session spawns an independent side tab without overwriting main session
            enh = client.post(
                "/api/specs/spec-a/enhance-session",
                json={"command": _shell_cmd()},
            )
            assert enh.status_code == 200
            enh_body = enh.json()
            assert enh_body["spec_slug"] == "spec-a"
            assert enh_body["session"]["mode"] == "chat"
            assert enh_body["session"]["label"] == "语义增强"
            assert "spechub catalog" in enh_body["prompt"]
            assert "默认禁止擅自修改当前 Spec" in enh_body["prompt"]

            # Archived / done specs reject enhance-session
            assert client.post("/api/specs/spec-b/archive", json={"no_hooks": True}).status_code == 200
            enh_archived = client.post(
                "/api/specs/spec-b/enhance-session",
                json={"command": _shell_cmd()},
            )
            assert enh_archived.status_code == 400

        # Server teardown leaves zero zombie child processes
        for sess in app.state.sessions.list_sessions():
            assert sess["status"] == "exited"

    def test_claude_hook_state_machine_and_authoritative_session_id_sync(self) -> None:
        tmp_path = self.tmp_path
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
            sess_obj.transcript_path = "prior.jsonl"
            fake_pid = sess_obj.terminal.pid
            assert fake_pid is not None

            with patch(
                "spec_hub.runtime.claude_transcript._read_claude_pid_session_file",
                return_value={"pid": fake_pid, "sessionId": switched_uuid},
            ):
                synced = app.state.sessions.sync_session_from_pid_file(sess_obj)
                assert synced == switched_uuid
                self.assertIsNone(sess_obj.transcript_path)

            spec_switched = client.get("/api/specs/hook-spec").json()
            assert spec_switched["claude_session_id"] == switched_uuid

    def test_hook_bridge_handles_utf8_chinese_stdin_without_pythonutf8(self) -> None:
        from spec_hub.runtime import hook_bridge

        received: list[dict] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return b'{"ok": true}'

        def _fake_urlopen(req, timeout=1.5):
            received.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        # Odd-byte UTF-8 Chinese text ("中" = 3 bytes) used to trigger Windows GBK surrogate errors.
        payload = json.dumps(
            {"hook_event_name": "UserPromptSubmit", "prompt": "中"}, ensure_ascii=False
        ).encode("utf-8")

        fake_stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="gbk", errors="strict")
        fake_stdout = io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors="strict")

        with (
            patch.dict(os.environ, {"SPECHUB_HOOK_URL": "http://127.0.0.1:8770/api/sessions/s1/hook"}),
            patch.object(hook_bridge.sys, "stdin", fake_stdin),
            patch.object(hook_bridge.sys, "stdout", fake_stdout),
            patch.object(hook_bridge.urllib.request, "urlopen", _fake_urlopen),
        ):
            assert hook_bridge.main() == 0
        assert len(received) == 1
        assert received[0]["hook_event_name"] == "UserPromptSubmit"
        assert received[0]["prompt"] == "中"
        assert fake_stdout.buffer.getvalue() == b""

    def test_session_end_clear_keeps_live_pty_and_dispatch_phase_reuses_session(self) -> None:
        tmp_path = self.tmp_path
        proj = tmp_path / "clear-proj"
        proj.mkdir()
        app = create_app(resolve_paths(tmp_path / "hub-data"))

        with TestClient(app) as client:
            assert client.post("/api/projects", json={"name": "clear-proj", "root_path": str(proj)}).status_code == 200
            assert client.post("/api/specs", json={"slug": "clear-spec", "project": "clear-proj", "title": "Clear 会话复用"}).status_code == 200

            app.state.service.set_status("clear-spec", "in_progress")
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

            # Append-only `spec_claude_sessions` preserves BOTH pre-/clear and post-/clear UUIDs
            linked = app.state.service.list_spec_sessions("clear-spec")
            linked_uuids = [r["claude_session_id"] for r in linked]
            assert old_uuid in linked_uuids
            assert new_uuid in linked_uuids
            # SessionEnd triggered background distiller for old_uuid (skipped cleanly since no transcript exists)
            assert app.state.distiller.wait_idle(timeout=5.0)
            linked_after = {r["claude_session_id"]: r for r in app.state.service.list_spec_sessions("clear-spec")}
            assert linked_after[old_uuid]["distill_status"] == "skipped"

    def test_sqlite_sessions_migration_adds_verify_mode_and_label_losslessly(self) -> None:
        from spec_hub.database import SQLiteStore

        tmp_path = self.tmp_path
        paths = resolve_paths(tmp_path / "legacy-data")
        conn = sqlite3.connect(str(paths.db_path))
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                root_path TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE specs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL DEFAULT 'SPEC-001',
                slug TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK(status IN ('draft', 'saved', 'in_progress', 'done', 'archived')),
                storage_mode TEXT NOT NULL CHECK(storage_mode IN ('central', 'linked')),
                file_path TEXT NOT NULL,
                phases_json TEXT NOT NULL DEFAULT '[]',
                ext_data_json TEXT NOT NULL DEFAULT '{}',
                claude_session_id TEXT,
                doc_date TEXT NOT NULL DEFAULT '',
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived_at TEXT
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                mode TEXT NOT NULL CHECK(mode IN ('create', 'implement')),
                cwd TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('running', 'waiting', 'idle', 'exited')),
                claude_session_id TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT
            );
            INSERT INTO projects(id, name, root_path, created_at) VALUES (1, 'p1', '/tmp/p1', '2026-12-01T00:00:00+00:00');
            INSERT INTO sessions(id, spec_id, project_id, mode, cwd, status, claude_session_id, started_at)
            VALUES ('legacy-s1', NULL, 1, 'implement', '/tmp/p1', 'exited', 'old-uuid', '2026-12-01T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()

        # First init migrates; second init verifies idempotency
        store = SQLiteStore(paths)
        store = SQLiteStore(paths)

        with store.connect() as c:
            legacy = c.execute("SELECT * FROM sessions WHERE id = 'legacy-s1'").fetchone()
            assert legacy is not None
            assert legacy["mode"] == "implement"
            assert legacy["label"] == ""
            assert legacy["output_dir"] is None
            assert legacy["closed_by_user"] == 0
            assert legacy["claude_session_id"] == "old-uuid"

            c.execute(
                """
                INSERT INTO sessions(id, spec_id, project_id, mode, label, cwd, status, claude_session_id, started_at)
                VALUES ('verify-s1', NULL, 1, 'verify', 'E2E 回归', '/tmp/p1', 'running', 'v-uuid', '2026-12-15T00:00:00+00:00')
                """
            )
            vrow = c.execute("SELECT * FROM sessions WHERE id = 'verify-s1'").fetchone()
            assert vrow["mode"] == "verify"
            assert vrow["label"] == "E2E 回归"

            c.execute(
                """
                INSERT INTO sessions(id, spec_id, project_id, mode, label, cwd, status, claude_session_id, started_at)
                VALUES ('chat-s1', NULL, 1, 'chat', '会话 1', '/tmp/p1', 'idle', 'c-uuid', '2026-12-16T00:00:00+00:00')
                """
            )
            crow = c.execute("SELECT * FROM sessions WHERE id = 'chat-s1'").fetchone()
            assert crow["mode"] == "chat"
            assert crow["label"] == "会话 1"

        # Upgrade from a pre-v0.3.5 DB that already has `verify` mode but lacks `output_dir`/`closed_by_user`
        v034_paths = resolve_paths(tmp_path / "v034-data")
        conn2 = sqlite3.connect(str(v034_paths.db_path))
        conn2.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                root_path TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE specs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL DEFAULT 'SPEC-001',
                slug TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK(status IN ('draft', 'saved', 'in_progress', 'done', 'archived')),
                storage_mode TEXT NOT NULL CHECK(storage_mode IN ('central', 'linked')),
                file_path TEXT NOT NULL,
                phases_json TEXT NOT NULL DEFAULT '[]',
                ext_data_json TEXT NOT NULL DEFAULT '{}',
                claude_session_id TEXT,
                doc_date TEXT NOT NULL DEFAULT '',
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived_at TEXT
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                spec_id INTEGER REFERENCES specs(id) ON DELETE SET NULL,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                mode TEXT NOT NULL CHECK(mode IN ('create', 'implement', 'verify', 'chat')),
                label TEXT NOT NULL DEFAULT '',
                cwd TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('running', 'waiting', 'idle', 'exited')),
                claude_session_id TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT
            );
            INSERT INTO projects(id, name, root_path, created_at) VALUES (1, 'p1', '/tmp/p1', '2026-12-01T00:00:00+00:00');
            INSERT INTO sessions(id, spec_id, project_id, mode, label, cwd, status, claude_session_id, started_at, ended_at)
            VALUES
                ('hist-v-exited', NULL, 1, 'verify', 'Old Verify', '/tmp/p1', 'exited', 'v-old-1', '2026-12-10T00:00:00+00:00', '2026-12-10T01:00:00+00:00'),
                ('hist-v-running', NULL, 1, 'verify', 'Active Verify', '/tmp/p1', 'running', 'v-old-2', '2026-12-11T00:00:00+00:00', NULL),
                ('hist-impl-exited', NULL, 1, 'implement', '', '/tmp/p1', 'exited', 'i-old-1', '2026-12-10T00:00:00+00:00', '2026-12-10T01:00:00+00:00');
            """
        )
        conn2.commit()
        conn2.close()

        store2 = SQLiteStore(v034_paths)
        store2 = SQLiteStore(v034_paths)
        with store2.connect() as c2:
            rows = {
                r["id"]: r["closed_by_user"]
                for r in c2.execute("SELECT id, closed_by_user FROM sessions").fetchall()
            }
            assert rows == {
                "hist-v-exited": 1,
                "hist-v-running": 0,
                "hist-impl-exited": 0,
            }

    def test_parallel_verify_sessions_isolation_logging_stop_guard_and_cleanup(self) -> None:
        tmp_path = self.tmp_path
        proj_a = tmp_path / "proj-a"
        proj_b = tmp_path / "proj-b"
        (proj_a / "verify").mkdir(parents=True)
        (proj_b / "verify").mkdir(parents=True)
        (proj_a / "verify" / "smoke.md").write_text("# Smoke 检查\n\n执行冒烟测试。\n", encoding="utf-8")
        (proj_b / "verify" / "perf.md").write_text("# 性能回归\n\n执行性能测试。\n", encoding="utf-8")

        app = create_app(resolve_paths(tmp_path / "hub-data"))

        with TestClient(app) as client:
            assert client.post("/api/projects", json={"name": "proj-a", "root_path": str(proj_a)}).status_code == 200
            assert client.post("/api/projects", json={"name": "proj-b", "root_path": str(proj_b)}).status_code == 200
            assert client.post(
                "/api/specs",
                json={"slug": "multi-tab-spec", "project": "proj-a", "title": "多页签并行验证"},
            ).status_code == 200

            # GET /api/verifies returns cases grouped by project
            grouped = client.get("/api/verifies", params={"projects": "proj-a,proj-b"})
            assert grouped.status_code == 200
            gdata = grouped.json()
            assert [g["project"] for g in gdata] == ["proj-a", "proj-b"]
            assert [v["name"] for v in gdata[0]["verifies"]] == ["smoke"]
            assert [v["name"] for v in gdata[1]["verifies"]] == ["perf"]

            # Start main session and sync its authoritative Claude session UUID
            main_sess = client.post(
                "/api/specs/multi-tab-spec/session",
                json={"command": _shell_cmd()},
            ).json()
            main_sid = main_sess["session_id"]
            main_uuid = "11111111-aaaa-bbbb-cccc-000000000001"
            assert (
                client.post(
                    f"/api/sessions/{main_sid}/hook",
                    json={"hook_event_name": "SessionStart", "session_id": main_uuid},
                ).status_code
                == 200
            )
            assert client.get("/api/specs/multi-tab-spec").json()["claude_session_id"] == main_uuid

            # Launch 2 parallel verify sessions in different project directories
            v_resp = client.post(
                "/api/specs/multi-tab-spec/verify-sessions",
                json={
                    "changed_projects": ["proj-a", "proj-b"],
                    "verifies": [
                        {"project": "proj-a", "name": "smoke"},
                        {"project": "proj-b", "name": "perf"},
                    ],
                    "note": "重点核查日志",
                    "command": _shell_cmd(),
                },
            )
            assert v_resp.status_code == 200
            v_list = v_resp.json()["sessions"]
            assert len(v_list) == 2
            v1, v2 = v_list[0], v_list[1]
            assert v1["mode"] == "verify" and v1["label"] == "Smoke 检查"
            assert v2["mode"] == "verify" and v2["label"] == "性能回归"
            assert Path(v1["cwd"]).resolve() == proj_a.resolve()
            assert Path(v2["cwd"]).resolve() == proj_b.resolve()
            assert v1["output_dir"] and Path(v1["output_dir"]).is_dir()
            assert v2["output_dir"] and Path(v2["output_dir"]).is_dir()
            assert v1["report_path"] == str(Path(v1["output_dir"]) / "report.md")
            assert v1["terminal_log_path"] == str(Path(v1["output_dir"]) / "terminal.log")

            # Spec detail & list responses include both `session` (main) and `sessions` (main + 2 verify)
            spec_detail = client.get("/api/specs/multi-tab-spec").json()
            assert spec_detail["session"]["session_id"] == main_sid
            assert [s["session_id"] for s in spec_detail["sessions"]] == [
                main_sid,
                v1["session_id"],
                v2["session_id"],
            ]
            specs_list = client.get("/api/specs").json()
            listed_item = next(s for s in specs_list if s["slug"] == "multi-tab-spec")
            assert len(listed_item["sessions"]) == 3

            # Independent Hook state updates + verify sessions NEVER overwrite specs.claude_session_id
            v1_uuid = "22222222-aaaa-bbbb-cccc-000000000002"
            v2_uuid = "33333333-aaaa-bbbb-cccc-000000000003"
            assert client.post(
                f"/api/sessions/{v1['session_id']}/hook",
                json={"hook_event_name": "SessionStart", "session_id": v1_uuid},
            ).status_code == 200
            assert client.post(
                f"/api/sessions/{v1['session_id']}/hook",
                json={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
            ).json()["status"] == "waiting"

            assert client.post(
                f"/api/sessions/{v2['session_id']}/hook",
                json={"hook_event_name": "UserPromptSubmit", "session_id": v2_uuid},
            ).json()["status"] == "running"

            assert client.post(
                f"/api/sessions/{main_sid}/hook",
                json={"hook_event_name": "Stop"},
            ).json()["status"] == "idle"

            # Even PID file snapshot on a verify session must NOT overwrite specs.claude_session_id
            v1_obj = app.state.sessions.get_session(v1["session_id"])
            assert v1_obj is not None
            with patch(
                "spec_hub.runtime.claude_transcript._read_claude_pid_session_file",
                return_value={"pid": getattr(v1_obj.terminal.pty, "pid", 0), "sessionId": "99999999-aaaa-bbbb-cccc-000000000009"},
            ):
                app.state.sessions.sync_session_from_pid_file(v1_obj, force_persist=True)

            spec_after_hooks = client.get("/api/specs/multi-tab-spec").json()
            assert spec_after_hooks["claude_session_id"] == main_uuid
            statuses = {s["session_id"]: s["status"] for s in spec_after_hooks["sessions"]}
            assert statuses == {
                main_sid: "idle",
                v1["session_id"]: "waiting",
                v2["session_id"]: "running",
            }

            # resolve_resumable_claude_session_id must ignore verify sessions in DB
            with patch(
                "spec_hub.runtime.claude_transcript._claude_session_transcript_exists",
                side_effect=lambda sid, cwd=None: sid in (v1_uuid, v2_uuid),
            ):
                assert (
                    app.state.sessions.bindings.resolve_resumable_claude_session_id(
                        spec_id=spec_after_hooks["id"],
                        saved_csid=None,
                        cwd=str(proj_a),
                    )
                    is None
                )

            # Layer 2: Verify PTY output is teed (ANSI-stripped) to <output_dir>/terminal.log
            with client.websocket_connect(f"/ws/terminal/{v1['session_id']}") as ws_v1:
                ws_v1.send_text(json.dumps({"type": "input", "data": "echo VERIFY_LOG_MARKER\r\n"}))
                seen = ""
                deadline = time.time() + 5.0
                while time.time() < deadline and "VERIFY_LOG_MARKER" not in seen:
                    msg = json.loads(ws_v1.receive_text())
                    if msg.get("type") == "output":
                        seen += msg["data"]
                assert "VERIFY_LOG_MARKER" in seen

            tlog = Path(v1["terminal_log_path"]).read_text(encoding="utf-8")
            assert "VERIFY_LOG_MARKER" in tlog

            # Layer 3: Stop hook blocks ONCE if report.md is missing, then allows on retry
            stop_v1_first = client.post(
                f"/api/sessions/{v1['session_id']}/hook",
                json={"hook_event_name": "Stop"},
            ).json()
            assert stop_v1_first["status"] == "running"
            assert stop_v1_first["hook_output"]["decision"] == "block"
            assert v1["report_path"] in stop_v1_first["hook_output"]["reason"]

            stop_v1_second = client.post(
                f"/api/sessions/{v1['session_id']}/hook",
                json={"hook_event_name": "Stop"},
            ).json()
            assert stop_v1_second["status"] == "idle"
            assert "hook_output" not in stop_v1_second

            # When report.md already exists, Stop hook allows immediately without blocking
            Path(v2["report_path"]).write_text("# 验证报告\n\n结论：Pass\n", encoding="utf-8")
            stop_v2 = client.post(
                f"/api/sessions/{v2['session_id']}/hook",
                json={"hook_event_name": "Stop"},
            ).json()
            assert stop_v2["status"] == "idle"
            assert "hook_output" not in stop_v2

            # Stopping Verify #1 removes it from spec's active sessions list without affecting main or Verify #2
            assert client.delete(f"/api/sessions/{v1['session_id']}").status_code == 200
            after_close = client.get("/api/specs/multi-tab-spec").json()
            assert [s["session_id"] for s in after_close["sessions"]] == [main_sid, v2["session_id"]]
            assert after_close["session"]["session_id"] == main_sid
            assert after_close["session"]["status"] == "idle"

        # Server teardown cleanly exits ALL sessions (main + verify) with zero live PTYs
        for sess in app.state.sessions.list_sessions():
            assert sess["status"] == "exited"
        for sess_obj in app.state.sessions._sessions.values():
            assert not sess_obj.terminal.pty.isalive()

    def test_ws_incremental_reconnect_and_health_platform_meta(self) -> None:
        tmp_path = self.tmp_path
        proj = tmp_path / "proj-ws"
        proj.mkdir()

        app = create_app(resolve_paths(tmp_path / "hub-data-ws"))

        with TestClient(app) as client:
            health = client.get("/api/health").json()
            assert health["ok"] is True
            assert health["platform"] == sys.platform
            if sys.platform == "win32":
                assert isinstance(health["windows_build"], int) and health["windows_build"] > 0

            assert client.post("/api/projects", json={"name": "proj-ws", "root_path": str(proj)}).status_code == 200
            assert client.post("/api/specs", json={"slug": "ws-spec", "project": "proj-ws", "title": "WS Reconnect"}).status_code == 200
            sess = client.post("/api/specs/ws-spec/session", json={"command": _shell_cmd()}).json()
            sid = sess["session_id"]

            # First connection receives sequenced output and responds to ping/pong
            last_seq = 0
            with client.websocket_connect(f"/ws/terminal/{sid}") as ws1:
                ws1.send_text(json.dumps({"type": "ping"}))
                ws1.send_text(json.dumps({"type": "input", "data": "echo FIRST_CHUNK_MARKER\r\n"}))
                buf1 = ""
                saw_pong = False
                deadline = time.time() + 5.0
                while time.time() < deadline and ("FIRST_CHUNK_MARKER" not in buf1 or not saw_pong):
                    msg = json.loads(ws1.receive_text())
                    if msg.get("type") == "pong":
                        saw_pong = True
                    elif msg.get("type") == "output":
                        buf1 += msg["data"]
                        last_seq = max(last_seq, int(msg.get("seq") or 0))
                assert saw_pong
                assert "FIRST_CHUNK_MARKER" in buf1
                assert last_seq > 0

            # Emit new output while disconnected
            app.state.sessions.write_input(sid, "echo SECOND_CHUNK_MARKER\r\n")
            sess_obj = app.state.sessions.get_session(sid)
            assert sess_obj is not None
            deadline = time.time() + 5.0
            while time.time() < deadline and "SECOND_CHUNK_MARKER" not in sess_obj.terminal.stream.snapshot_buffer():
                time.sleep(0.05)

            # Reconnect with `since=last_seq`: receives ONLY incremental delta (no duplicate FIRST_CHUNK_MARKER)
            with client.websocket_connect(f"/ws/terminal/{sid}?since={last_seq}") as ws2:
                delta_msg = json.loads(ws2.receive_text())
                assert delta_msg["type"] == "output"
                assert delta_msg["reset"] is False
                assert "SECOND_CHUNK_MARKER" in delta_msg["data"]
                assert "FIRST_CHUNK_MARKER" not in delta_msg["data"]
                assert int(delta_msg["seq"]) > last_seq

            # When ring buffer evicted older chunks, snapshot_since reports truncated=True
            sess_obj.terminal.stream.max_buffer_chars = 64
            sess_obj.terminal.stream.append_output("A" * 50)
            sess_obj.terminal.stream.append_output("B" * 50)
            data_trunc, latest_trunc, truncated = sess_obj.terminal.stream.snapshot_since(1)
            assert truncated is True
            assert "B" * 50 in data_trunc
            assert latest_trunc >= sess_obj.terminal.stream.output_seq
        for sess_obj in app.state.sessions._sessions.values():
            assert not sess_obj.terminal.pty.isalive()

    def test_hook_bridge_forwards_hook_output_json_in_utf8(self) -> None:
        from spec_hub.runtime import hook_bridge

        resp_bytes = json.dumps(
            {
                "ok": True,
                "status": "running",
                "hook_output": {
                    "decision": "block",
                    "reason": "请先写入 report.md 结论报告",
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return resp_bytes

        fake_stdin = io.TextIOWrapper(io.BytesIO(b'{"hook_event_name":"Stop"}'), encoding="gbk")
        fake_stdout = io.TextIOWrapper(io.BytesIO(), encoding="gbk")

        with (
            patch.dict(os.environ, {"SPECHUB_HOOK_URL": "http://127.0.0.1:8770/api/sessions/v1/hook"}),
            patch.object(hook_bridge.sys, "stdin", fake_stdin),
            patch.object(hook_bridge.sys, "stdout", fake_stdout),
            patch.object(hook_bridge.urllib.request, "urlopen", lambda req, timeout=1.5: _FakeResp()),
        ):
            assert hook_bridge.main() == 0
        forwarded = json.loads(fake_stdout.buffer.getvalue().decode("utf-8"))
        assert forwarded["decision"] == "block"
        assert "report.md" in forwarded["reason"]

    def test_side_chat_session_is_isolated_from_main_session_and_stop_guard(self) -> None:
        """`+ 会话` spawns independent chat tabs that never overwrite main claude_session_id or trigger Stop block."""
        tmp_path = self.tmp_path
        hub_data = tmp_path / "hub-data"
        proj_dir = tmp_path / "demo-app"
        proj_dir.mkdir(parents=True)

        app = create_app(resolve_paths(hub_data))

        with TestClient(app) as client:
            assert client.post("/api/projects", json={"name": "demo-app", "root_path": str(proj_dir)}).status_code == 200
            assert client.post("/api/specs", json={"slug": "chat-demo", "project": "demo-app", "title": "Chat Demo"}).status_code == 200

            # Start main session and bind authoritative claude_session_id
            main_res = client.post("/api/specs/chat-demo/session", json={"command": "claude.cmd"})
            assert main_res.status_code == 200
            main_sid = main_res.json()["session_id"]
            client.post(
                f"/api/sessions/{main_sid}/hook",
                json={"hook_event_name": "UserPromptSubmit", "session_id": "main-uuid-001"},
            )

            # Open two independent `+ 会话` tabs
            c1_res = client.post("/api/specs/chat-demo/chat-sessions", json={"command": "claude.cmd"})
            assert c1_res.status_code == 200
            c1 = c1_res.json()["session"]
            assert c1["mode"] == "chat"
            assert c1["label"] == "会话 1"
            assert c1["output_dir"] is None

            c2_res = client.post("/api/specs/chat-demo/chat-sessions", json={"command": "claude.cmd"})
            assert c2_res.status_code == 200
            c2 = c2_res.json()["session"]
            assert c2["mode"] == "chat"
            assert c2["label"] == "会话 2"

            # Chat session hooks never overwrite spec's main claude_session_id and never block Stop
            client.post(
                f"/api/sessions/{c1['session_id']}/hook",
                json={"hook_event_name": "UserPromptSubmit", "session_id": "chat-uuid-999"},
            )
            stop_res = client.post(
                f"/api/sessions/{c1['session_id']}/hook",
                json={"hook_event_name": "Stop", "session_id": "chat-uuid-999"},
            )
            assert stop_res.status_code == 200
            assert stop_res.json().get("hook_output") is None

            detail = client.get("/api/specs/chat-demo").json()
            assert detail["claude_session_id"] == "main-uuid-001"
            assert [s["session_id"] for s in detail["sessions"]] == [
                main_sid,
                c1["session_id"],
                c2["session_id"],
            ]

            # Closing one chat tab leaves main session + the other chat tab intact
            assert client.delete(f"/api/sessions/{c1['session_id']}").status_code == 200
            after_close = client.get("/api/specs/chat-demo").json()
            assert [s["session_id"] for s in after_close["sessions"]] == [main_sid, c2["session_id"]]

    def test_ensure_claude_workspace_trusted_prepopulates_and_preserves_config(self) -> None:
        from spec_hub.runtime.claude import _claude_project_config_key, _ensure_claude_workspace_trusted

        tmp_path = self.tmp_path
        cfg = tmp_path / ".claude.json"
        worktree = tmp_path / "worktrees" / "sub-repo"
        worktree.mkdir(parents=True)
        key = _claude_project_config_key(str(worktree))

        # 1. Creates ~/.claude.json when missing and marks cwd trusted
        assert _ensure_claude_workspace_trusted(str(worktree), claude_json_path=cfg) is True
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert data["projects"][key]["hasTrustDialogAccepted"] is True

        # 2. Idempotent when already trusted (no unnecessary rewrite)
        assert _ensure_claude_workspace_trusted(str(worktree), claude_json_path=cfg) is False

        # 3. Upgrades an existing False entry while preserving unrelated keys & fields
        other_key = _claude_project_config_key(str(tmp_path / "other"))
        existing = {
            "numStartups": 42,
            "projects": {
                other_key: {"hasTrustDialogAccepted": False, "allowedTools": ["Bash"]},
                key.lower() if sys.platform == "win32" else key: {
                    "hasTrustDialogAccepted": False,
                    "allowedTools": ["Read"],
                },
            },
        }
        cfg.write_text(json.dumps(existing), encoding="utf-8")

        assert _ensure_claude_workspace_trusted(str(worktree), claude_json_path=cfg) is True
        updated = json.loads(cfg.read_text(encoding="utf-8"))
        assert updated["numStartups"] == 42
        assert updated["projects"][other_key] == {
            "hasTrustDialogAccepted": False,
            "allowedTools": ["Bash"],
        }
        assert updated["projects"][key]["hasTrustDialogAccepted"] is True
        if sys.platform == "win32":
            assert updated["projects"][key.lower()]["hasTrustDialogAccepted"] is True
            assert updated["projects"][key.lower()]["allowedTools"] == ["Read"]

        # 4. Malformed JSON fails silently without raising or clobbering the file
        cfg.write_text("{corrupt-json", encoding="utf-8")
        assert _ensure_claude_workspace_trusted(str(worktree), claude_json_path=cfg) is False
        assert cfg.read_text(encoding="utf-8") == "{corrupt-json"

    def test_start_session_auto_trusts_claude_cwd_only_for_claude_binary(self) -> None:
        from spec_hub.runtime import claude as sess_mod

        tmp_path = self.tmp_path
        proj = tmp_path / "fresh-project"
        proj.mkdir()
        fake_cfg = tmp_path / "fake-claude.json"
        real_ensure = sess_mod._ensure_claude_workspace_trusted

        with patch.object(
            sess_mod,
            "_ensure_claude_workspace_trusted",
            lambda cwd, claude_json_path=None: real_ensure(cwd, claude_json_path=fake_cfg),
        ):
            app = create_app(resolve_paths(tmp_path / "hub-data"))
            with TestClient(app) as client:
                assert client.post("/api/projects", json={"name": "fresh", "root_path": str(proj)}).status_code == 200
                assert client.post("/api/specs", json={"slug": "fresh-spec", "project": "fresh", "title": "Fresh"}).status_code == 200

                # Non-Claude command should not touch ~/.claude.json
                r_shell = client.post("/api/specs/fresh-spec/session", json={"command": _shell_cmd()})
                assert r_shell.status_code == 200
                assert not fake_cfg.exists()
                assert client.delete(f"/api/sessions/{r_shell.json()['session_id']}").status_code == 200

                # Claude binary automatically marks cwd trusted before spawning
                r_claude = client.post("/api/specs/fresh-spec/session", json={"command": "claude.cmd"})
                assert r_claude.status_code == 200
                assert fake_cfg.is_file()
                data = json.loads(fake_cfg.read_text(encoding="utf-8"))
                key = sess_mod._claude_project_config_key(str(proj))
                assert data["projects"][key]["hasTrustDialogAccepted"] is True

    def test_verify_sessions_restore_after_workbench_restart_with_isolation_and_edge_cases(
        self,
    ) -> None:
        """Verify tabs survive workbench restart (`close_all`) while user-closed tabs, chat tabs,
        missing transcripts, and archived specs are never restored.
        """
        from spec_hub.runtime import claude_transcript as sess_mod

        tmp_path = self.tmp_path
        hub_data = tmp_path / "hub-data"
        proj_dir = tmp_path / "verify-restore-proj"
        (proj_dir / "verify").mkdir(parents=True)
        (proj_dir / "verify" / "v-alpha.md").write_text("# Alpha Verify\n\n- step 1\n", encoding="utf-8")
        (proj_dir / "verify" / "v-beta.md").write_text("# Beta Verify\n\n- step 2\n", encoding="utf-8")
        (proj_dir / "verify" / "v-gamma.md").write_text("# Gamma Verify\n\n- step 3\n", encoding="utf-8")

        transcripts: set[tuple[str, str]] = set()
        spawn_calls: list[list[str] | str] = []

        def _fake_transcript_exists(session_uuid: str, cwd: str | None = None) -> bool:
            if not session_uuid:
                return False
            norm_cwd = str(Path(cwd).resolve()) if cwd else ""
            return (session_uuid, norm_cwd) in transcripts

        real_spawn = FakePtyProcess.spawn

        def _recording_spawn(spawn_cmd, *, cwd, dimensions, env):
            spawn_calls.append(spawn_cmd)
            return real_spawn(spawn_cmd, cwd=cwd, dimensions=dimensions, env=env)

        with (
            patch.object(sess_mod, "_claude_session_transcript_exists", _fake_transcript_exists),
            patch("spec_hub.runtime.terminal._spawn_pty", _recording_spawn),
        ):
            # ── First workbench run: start main + 3 verify tabs + 1 chat tab ──
            app1 = create_app(resolve_paths(hub_data))
            with TestClient(app1) as client1:
                assert client1.post("/api/projects", json={"name": "vr-proj", "root_path": str(proj_dir)}).status_code == 200
                assert client1.post("/api/specs", json={"slug": "vr-spec", "project": "vr-proj", "title": "Verify Restore"}).status_code == 200
                assert client1.post("/api/specs/vr-spec/status", json={"status": "in_progress"}).status_code == 200

                main_sess = client1.post("/api/specs/vr-spec/session", json={"command": "claude.cmd"}).json()
                main_csid = main_sess["claude_session_id"]
                transcripts.add((main_csid, str(proj_dir.resolve())))

                # Start 3 verify sessions (Alpha, Beta, Gamma) + 1 chat session
                v_res = client1.post(
                    "/api/specs/vr-spec/verify-sessions",
                    json={
                        "verifies": [
                            {"project": "vr-proj", "name": "v-alpha"},
                            {"project": "vr-proj", "name": "v-beta"},
                            {"project": "vr-proj", "name": "v-gamma"},
                        ],
                        "command": "claude.cmd",
                    },
                )
                assert v_res.status_code == 200
                v_alpha, v_beta, v_gamma = v_res.json()["sessions"]
                alpha_csid = v_alpha["claude_session_id"]
                beta_csid = v_beta["claude_session_id"]
                alpha_out = v_alpha["output_dir"]

                # Only Alpha and Beta have persisted transcripts; Gamma has no transcript on disk
                transcripts.add((alpha_csid, str(proj_dir.resolve())))
                transcripts.add((beta_csid, str(proj_dir.resolve())))

                # Also open a chat tab with a transcript (must NOT be restored)
                chat_sess = client1.post("/api/specs/vr-spec/chat-sessions", json={"command": "claude.cmd"}).json()["session"]
                transcripts.add((chat_sess["claude_session_id"], str(proj_dir.resolve())))

                # User explicitly closes Beta via DELETE (× button) -> must NOT be restored after restart
                assert client1.delete(f"/api/sessions/{v_beta['session_id']}").status_code == 200

            # ── Second workbench run: restart & verify automatic restore ──
            spawn_calls.clear()
            app2 = create_app(resolve_paths(hub_data))
            with TestClient(app2) as client2:
                detail = client2.get("/api/specs/vr-spec").json()
                assert detail["resumable_verify_count"] == 1
                assert detail["sessions"] == []

                restored_res = client2.post(
                    "/api/specs/vr-spec/verify-sessions/restore",
                    json={"command": "claude.cmd"},
                )
                assert restored_res.status_code == 200
                restored_list = restored_res.json()["sessions"]
                assert len(restored_list) == 1
                r_alpha = restored_list[0]
                assert r_alpha["mode"] == "verify"
                assert r_alpha["label"] == "Alpha Verify"
                assert r_alpha["claude_session_id"] == alpha_csid
                assert r_alpha["resumed"] is True
                assert r_alpha["output_dir"] == alpha_out
                assert r_alpha["report_path"] == str(Path(alpha_out) / "report.md")
                assert ["--resume", alpha_csid] == spawn_calls[0][1:3]

                # Idempotent: calling restore again while Alpha is already live returns [] (no duplicates)
                second_restore = client2.post(
                    "/api/specs/vr-spec/verify-sessions/restore",
                    json={"command": "claude.cmd"},
                ).json()
                assert second_restore["sessions"] == []
                assert client2.get("/api/specs/vr-spec").json()["resumable_verify_count"] == 0

                # Restoring verify never overwrote spec's main claude_session_id
                assert client2.get("/api/specs/vr-spec").json()["claude_session_id"] != alpha_csid

            # ── Third workbench run: chained restart restores Alpha AGAIN ──
            spawn_calls.clear()
            app3 = create_app(resolve_paths(hub_data))
            with TestClient(app3) as client3:
                assert client3.get("/api/specs/vr-spec").json()["resumable_verify_count"] == 1
                r3 = client3.post(
                    "/api/specs/vr-spec/verify-sessions/restore",
                    json={"command": "claude.cmd"},
                ).json()["sessions"]
                assert len(r3) == 1
                assert r3[0]["claude_session_id"] == alpha_csid
                assert r3[0]["resumed"] is True

                client3.post("/api/specs/vr-spec/todos/P1/1", json={"checked": True}).raise_for_status()
                # Archiving the spec clears resumable verify sessions permanently
                assert client3.post("/api/specs/vr-spec/archive", json={}).status_code == 200
                assert client3.get("/api/specs/vr-spec").json()["resumable_verify_count"] == 0

            # ── Fourth workbench run: archived spec restores nothing ──
            app4 = create_app(resolve_paths(hub_data))
            with TestClient(app4) as client4:
                assert client4.get("/api/specs/vr-spec").json()["resumable_verify_count"] == 0
                r4 = client4.post(
                    "/api/specs/vr-spec/verify-sessions/restore",
                    json={"command": "claude.cmd"},
                ).json()["sessions"]
                assert r4 == []

    def test_verify_restore_skips_deleted_cwd_and_restores_multiple_tabs_in_order(self) -> None:
        """Restoring verify sessions preserves launch order across multiple projects and skips missing cwds."""
        from spec_hub.runtime import claude_transcript as sess_mod

        tmp_path = self.tmp_path
        hub_data = tmp_path / "hub-data"
        proj_a = tmp_path / "proj-a"
        proj_b = tmp_path / "proj-b"
        proj_gone = tmp_path / "proj-gone"
        for p, name, title in (
            (proj_a, "v-one", "First Verify"),
            (proj_b, "v-two", "Second Verify"),
            (proj_gone, "v-gone", "Gone Verify"),
        ):
            (p / "verify").mkdir(parents=True)
            (p / "verify" / f"{name}.md").write_text(f"# {title}\n\n- run\n", encoding="utf-8")

        transcripts: set[tuple[str, str]] = set()
        with patch.object(
            sess_mod,
            "_claude_session_transcript_exists",
            lambda csid, cwd=None: (csid, str(Path(cwd).resolve())) in transcripts if cwd else False,
        ):
            app1 = create_app(resolve_paths(hub_data))
            with TestClient(app1) as client1:
                for pname, pdir in (("proj-a", proj_a), ("proj-b", proj_b), ("proj-gone", proj_gone)):
                    assert client1.post("/api/projects", json={"name": pname, "root_path": str(pdir)}).status_code == 200
                assert client1.post("/api/specs", json={"slug": "multi-vr", "project": "proj-a", "title": "Multi Verify"}).status_code == 200

                res = client1.post(
                    "/api/specs/multi-vr/verify-sessions",
                    json={
                        "verifies": [
                            {"project": "proj-a", "name": "v-one"},
                            {"project": "proj-gone", "name": "v-gone"},
                            {"project": "proj-b", "name": "v-two"},
                        ],
                        "command": "claude.cmd",
                    },
                )
                assert res.status_code == 200
                s1, s_gone, s2 = res.json()["sessions"]
                transcripts.add((s1["claude_session_id"], str(proj_a.resolve())))
                transcripts.add((s_gone["claude_session_id"], str(proj_gone.resolve())))
                transcripts.add((s2["claude_session_id"], str(proj_b.resolve())))

            # Remove `proj_gone` directory before restart
            shutil.rmtree(proj_gone)

            app2 = create_app(resolve_paths(hub_data))
            with TestClient(app2) as client2:
                detail = client2.get("/api/specs/multi-vr").json()
                assert detail["resumable_verify_count"] == 2

                restored = client2.post(
                    "/api/specs/multi-vr/verify-sessions/restore",
                    json={"command": "claude.cmd"},
                ).json()["sessions"]
                assert [(s["label"], s["project"], s["resumed"]) for s in restored] == [
                    ("First Verify", "proj-a", True),
                    ("Second Verify", "proj-b", True),
                ]
                assert [s["claude_session_id"] for s in restored] == [
                    s1["claude_session_id"],
                    s2["claude_session_id"],
                ]

    def test_submit_line_retries_cr_when_hook_ack_missing_and_stops_on_ack(self) -> None:
        from spec_hub.core.spec import SpecService
        from spec_hub.runtime.agent import AgentRuntime

        tmp_path = self.tmp_path / "submit-ack"
        tmp_path.mkdir(parents=True, exist_ok=True)
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        paths = resolve_paths(tmp_path / "hub-data")
        svc = SpecService(paths)
        proj = svc.projects.register("demo", proj_dir)
        mgr = AgentRuntime(svc.store)
        fake_pty = FakePtyProcess(["claude.cmd"], cwd=str(proj_dir), dimensions=(32, 120), env={})
        try:
            with patch("spec_hub.runtime.terminal._spawn_pty", return_value=fake_pty):
                sess = mgr.start_session(
                    project_id=proj["id"],
                    project_name="demo",
                    cwd=str(proj_dir),
                    mode="implement",
                    command="claude.cmd",
                    hook_base_url="http://127.0.0.1:8770",
                )
            # Simulate Claude SessionStart -> session becomes idle & hook_driven
            mgr.handle_claude_hook(sess.session_id, {"hook_event_name": "SessionStart", "session_id": "csid-ack"})
            self.assertTrue(sess.ready_event.is_set())

            # Submit line without UserPromptSubmit ack -> should retry CR up to max_enter_retries
            mgr.submit_line(
                sess.session_id,
                "请执行 Review\r",
                enter_delay=0.01,
                retry_enter_interval=0.03,
                max_enter_retries=2,
            )
            time.sleep(0.15)
            cr_count = sum(1 for chunk in fake_pty.writes if chunk == "\r")
            self.assertEqual(cr_count, 3)  # 1 initial CR + 2 retries

            # Now simulate prompt accepted (UserPromptSubmit) -> no extra retry CRs
            fake_pty.writes.clear()
            mgr.submit_line(
                sess.session_id,
                "第二条指令\r",
                enter_delay=0.01,
                retry_enter_interval=0.05,
                max_enter_retries=2,
            )
            time.sleep(0.025)
            mgr.handle_claude_hook(sess.session_id, {"hook_event_name": "UserPromptSubmit", "session_id": "csid-ack"})
            time.sleep(0.14)
            cr_count_acked = sum(1 for chunk in fake_pty.writes if chunk == "\r")
            self.assertEqual(cr_count_acked, 1)
        finally:
            mgr.close_all()

    def test_health_and_cli_expose_version_with_release_date(self) -> None:
        import re
        from spec_hub import __release_date__, __version__, __version_display__
        from spec_hub.cli import build_parser

        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", __release_date__)
        assert __version_display__ == f"v{__version__}-{__release_date__}"

        app = create_app(resolve_paths(self.tmp_path / "hub-data"))
        with TestClient(app) as client:
            health = client.get("/api/health").json()
            assert health["ok"] is True
            assert health["version"] == __version__
            assert health["release_date"] == __release_date__
            assert health["version_display"] == __version_display__

            html = client.get("/").text
            assert 'id="app-version"' in html

        parser = build_parser()
        version_action = next(a for a in parser._actions if "--version" in a.option_strings)
        assert version_action.version == f"spechub {__version__}"


if __name__ == "__main__":
    unittest.main()
