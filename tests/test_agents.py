import io
import datetime as dt
import uuid
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spec_hub.agents import codex
from spec_hub.agents.settings import Profile, load_settings
from spec_hub.storage import resolve_paths
from spec_hub.storage.paths import get_builtin_preferences_dir
from spec_hub.workbench.app import create_app
from spec_hub.workbench.distiller import clean_claude_transcript
from tests.fakes import FakeRpc, FakePtyProcess


class TestAgentSessions(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ))
        os.environ["CODEX_HOME"] = str(tmp_path)
        self.enterContext(patch("spec_hub.workbench.sessions._spawn_pty", FakePtyProcess.spawn))
        self.enterContext(patch("spec_hub.workbench.sessions.SessionManager._follow_codex",
                                lambda *_: None))
        os.environ.pop("SPECHUB_PTY_CMD", None)
        self.enterContext(patch.object(codex, "Rpc", FakeRpc))
        app = create_app(resolve_paths(tmp_path / "hub", preferences_dir=get_builtin_preferences_dir()))
        self.state = app.state
        self.state.workflow_engine.inject_delay = 0
        self.client = self.enterContext(TestClient(app))
        self.enterContext(patch("shutil.which", return_value="codex"))
        project = tmp_path / "repo"
        project.mkdir()
        self.client.post("/api/projects", json={"name": "proj", "root_path": str(project)}).raise_for_status()
        self.client.post("/api/specs", json={"slug": "one", "project": "proj", "title": "Spec"}).raise_for_status()
        self.client.put("/api/agents", json={"default": {"agent": "codex", "effort": "ultra"}}).raise_for_status()

    def test_child_inherits_workbench_review_preferences(self):
        sess = self.client.post("/api/specs/one/session", json={}).raise_for_status().json()
        env = self.state.sessions.get_session(sess["session_id"]).pty.env
        with patch.dict(os.environ, env, clear=True):
            child = resolve_paths()
        self.assertEqual(child.data_dir, self.state.paths.data_dir)
        self.assertEqual(child.preferences_dir, get_builtin_preferences_dir())

    def test_role_settings_and_independent_defaults(self):
        client, state = self.client, self.state
        assert client.get("/api/agents/codex/models").json()[0]["efforts"] == ["ultra"]
        data = {"default": {"agent": "codex", "model": "test", "effort": "high"},
                "overrides": {"lesson": {"agent": "claude"}, "verify": {"effort": "low"}}}
        assert client.put("/api/agents", json=data).is_success
        saved = load_settings(state.service.store)
        assert saved.resolve("lesson") == Profile(agent="claude")
        assert saved.resolve("main").effort == "high"
        assert saved.resolve("verify").model == "test"
        assert saved.resolve("verify").effort == "low"
        for overrides in [{"review": {}}, {"chat": {"agent": "bad"}}, {"main": {"model": "--arg"}}]:
            assert client.put("/api/agents", json={**data, "overrides": overrides}).status_code == 422
        assert load_settings(state.service.store) == saved
        assert Profile(agent="claude", model="opus", effort="high").cli_args() == [
            "--model", "opus", "--effort", "high"
        ]

    def record(self, session, kind, **data):
        if not hasattr(session.pty, "rollout"):
            session.pty.rollout = codex.Rollout(session.pty.env, session.session_id)
        rollout = session.pty.rollout
        root = rollout.root / dt.date.today().strftime("%Y/%m/%d")
        root.mkdir(parents=True, exist_ok=True)
        if not rollout.path:
            thread = str(uuid.uuid4())
            path = root / f"rollout-test-{thread}.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {
                "originator": rollout.origin, "source": "cli", "id": thread}}) + "\n")
        else:
            path = rollout.path
        with path.open("a") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": kind, **data}}) + "\n")
        for event, payload in rollout.events():
            self.state.sessions._codex_event(session, event, payload)

    def main_session(self):
        info = self.client.post("/api/specs/one/session", json={}).raise_for_status().json()
        return self.state.sessions.get_session(info["session_id"])

    def test_codex_review_and_resume_keep_original_session(self):
        session = self.main_session()
        self.assertIsNone(session.thread_id)
        self.assertIn('model_reasoning_effort="ultra"', session.pty.spawn_cmd)
        self.record(session, "task_started", turn_id="first")
        self.client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        assert self.main_session() is session
        self.record(session, "patch_apply_end", success=True)
        self.record(session, "task_complete", turn_id="first")
        self.record(session, "task_complete", turn_id="first")
        assert sum("review" in x.lower() for x in session.pty.writes) == 1
        self.record(session, "task_started", turn_id="review")
        with Path(session.transcript_path).open("a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "[TASK:passed]"}]}}) + "\n")
        self.record(session, "task_complete", turn_id="review", last_agent_message="[TASK:passed]")
        spec = self.client.get("/api/specs/one").json()
        assert spec["workflow"]["task"] == "passed"
        assert spec["codex_thread_id"] == session.thread_id and not spec["claude_session_id"]
        assert clean_claude_transcript(session.transcript_path).assistant_turns == 1
        self.client.delete("/api/sessions/" + session.session_id).raise_for_status()
        restored = self.main_session()
        assert restored.resumed and restored.profile == session.profile
        assert restored.pty.spawn_cmd[2:4] == ["resume", session.thread_id]
        assert not list(codex.Rollout(restored.pty.env, restored.session_id, restored.thread_id).events())

    def test_native_terminal_and_side_tab_isolation(self):
        main = self.main_session()
        info = self.client.post("/api/specs/one/chat-sessions", json={}).raise_for_status().json()["session"]
        sid = info["session_id"]
        chat = self.state.sessions.get_session(sid)
        self.state.sessions.write_input(sid, "/model")
        self.state.sessions.resize(sid, 100, 25)
        assert chat.pty.cols == 100 and chat.pty.rows == 25
        self.record(chat, "task_started", turn_id="chat")
        self.record(chat, "task_complete", turn_id="chat", last_agent_message="[TASK:passed]")
        assert chat.pty.writes == ["/model"]
        assert not list(codex.Rollout(main.pty.env, main.session_id).events())
        assert not self.client.get("/api/specs/one").json()["codex_thread_id"]

    def test_empty_codex_tab_has_no_resumable_rollout(self):
        client, state = self.client, self.state
        info = client.post("/api/specs/one/session", json={}).raise_for_status().json()
        client.delete("/api/sessions/" + info["session_id"]).raise_for_status()
        assert not client.get("/api/specs/one").json()["codex_thread_id"]
        assert not client.post("/api/specs/one/session", json={}).json()["resumed"]

    def test_verify_restore_keeps_codex_and_profile(self):
        client, state = self.client, self.state
        spec = client.get("/api/specs/one").json()
        args = {"project_id": spec["project_id"], "project_name": "proj",
                "cwd": spec["project_root_path"], "spec_id": spec["id"], "spec_slug": "one"}
        sess = state.sessions.start_session(**args, mode="verify")
        self.record(sess, "task_started", turn_id="v1")
        state.sessions.stop_session(sess.session_id, closed_by_user=False)
        client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        restored = state.sessions.restore_verify_sessions_for_spec(spec_id=spec["id"], spec_slug="one")
        assert len(restored) == 1
        assert restored[0].thread_id == sess.thread_id and restored[0].resumed
        assert restored[0].profile == sess.profile
        assert not state.sessions.list_resumable_verify_sessions(spec["id"])

    def test_codex_cli_uses_native_binary_for_multiline_prompts(self):
        from spec_hub.cli import _launch_agent_cli
        root = Path(os.environ["CODEX_HOME"])
        exe = root / "node_modules/@openai/codex/vendor/bin/codex.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        prompt = "--help\nA & B"
        with patch("shutil.which", return_value=str(root / "codex.CMD")), patch("subprocess.run") as run:
            _launch_agent_cli(str(root), prompt, profile=Profile(agent="codex"))
        self.assertEqual(run.call_args.args[0], [str(exe), "--", prompt])

    def test_codex_cli_and_lesson_config(self):
        from spec_hub.cli import main
        client, state = self.client, self.state
        cfg = {"default": {"agent": "codex", "effort": "high"},
               "overrides": {"lesson": {"effort": "low"}}}
        client.put("/api/agents", json=cfg).raise_for_status()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--data-dir", str(state.paths.data_dir), "agent", "one", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["profile"]["effort"], "high")
        with patch("spec_hub.workbench.distiller.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "NO_LESSON"
            assert state.distiller._run_headless("sample", None) == "NO_LESSON"
            assert "read-only" in run.call_args.args[0]
            assert 'model_reasoning_effort="low"' in run.call_args.args[0]
            assert run.call_args.kwargs["input"] == "sample"

    def test_codex_interruption_does_not_inject_review(self):
        session = self.main_session()
        self.record(session, "task_started", turn_id="edit")
        self.record(session, "patch_apply_end", success=True)
        self.record(session, "turn_aborted", turn_id="edit")
        assert self.client.get("/api/specs/one").json()["workflow"]["task"] == "interrupted"
        assert not session.pty.writes

    def test_shell_edit_to_central_spec_triggers_same_thread_review(self):
        session = self.main_session()
        self.record(session, "task_started", turn_id="shell")
        with session.document.open("a", encoding="utf-8") as file:
            file.write("Edited by shell")
        self.record(session, "task_complete", turn_id="shell")
        assert "review" in session.pty.writes[0].lower()

    def test_batch_listing_separates_main_threads_from_verify(self):
        client, state = self.client, self.state
        client.post("/api/specs", json={"slug": "two", "project": "proj", "title": "Two"}).raise_for_status()
        info = client.post("/api/specs/one/session", json={}).raise_for_status().json()
        session = state.sessions.get_session(info["session_id"])
        self.record(session, "task_started", turn_id="turn1")
        with patch.object(state.workflow, "get_state", side_effect=AssertionError("per-row query")):
            rows = {r["slug"]: r for r in client.get("/api/specs").raise_for_status().json()}
        self.assertEqual(rows["one"]["codex_thread_id"], session.thread_id)
        self.assertIsNone(rows["two"]["codex_thread_id"])
        self.assertEqual(rows["two"]["workflow"]["slug"], "two")
        self.assertEqual(rows["one"]["resumable_verify_count"], 0)
