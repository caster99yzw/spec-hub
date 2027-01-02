import io
import datetime as dt
import uuid
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

from fastapi.testclient import TestClient

from spec_hub.runtime import codex_models as codex
from spec_hub.runtime.claude_transcript import _claude_project_slug, locate_claude_transcript
from spec_hub.runtime.codex_rollout import Rollout
from spec_hub.runtime.settings import Profile, load_settings
from spec_hub.core.archive import ArchiveService
from spec_hub.config import resolve_paths
from spec_hub.config import get_builtin_preferences_dir
from spec_hub.core.verify_run import VerifyRun
from spec_hub.app import create_app
from spec_hub.core.distill import clean_claude_transcript
from tests.fakes import FakeRpc, FakePtyProcess


class TestTranscriptLookup(unittest.TestCase):
    def test_long_filename_still_requires_matching_project(self):
        with tempfile.TemporaryDirectory() as td, patch.object(Path, "home", return_value=Path(td)):
            projects = Path(td) / ".claude" / "projects"
            # Keep the directory below MAX_PATH and cross it with the UUID filename.
            cwd = (Path(td).anchor + "project").ljust(230 - len(str(projects)) - 1, "x")
            project = projects / _claude_project_slug(cwd)
            project.mkdir(parents=True)
            sid = str(uuid.uuid4())
            path = project / f"{sid}.jsonl"
            self.assertGreaterEqual(len(str(path)), 260)
            # Use an independent writer so the lookup must handle a plain path.
            target = Path("\\\\?\\" + str(path)) if os.name == "nt" else path
            target.write_text("probe", encoding="utf-8")
            try:
                for kwargs in ({"cwd": cwd, "strict_cwd": True}, {"transcript_path": str(path)}, {}):
                    found = locate_claude_transcript(sid, **kwargs)
                    self.assertIsNotNone(found)
                    self.assertEqual(found.read_text(encoding="utf-8"), "probe")
                self.assertIsNone(locate_claude_transcript(sid, cwd=td, strict_cwd=True))
                self.assertIsNone(locate_claude_transcript(
                    sid, transcript_path=str(path), cwd=td, strict_cwd=True,
                ))
                # Distillation may see an old binding saved before Hook validation.
                self.assertIsNone(locate_claude_transcript(sid, transcript_path=str(path), cwd=td))
            finally:
                target.unlink()


class TestAgentSessions(unittest.TestCase):
    def setUp(self):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ))
        os.environ["CODEX_HOME"] = str(tmp_path)
        self.enterContext(patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn))
        self.enterContext(patch("spec_hub.runtime.agent.AgentRuntime._follow_codex",
                                lambda *_: None))
        os.environ.pop("SPECHUB_PTY_CMD", None)
        self.enterContext(patch.object(codex, "Rpc", FakeRpc))
        app = create_app(resolve_paths(tmp_path / "hub", preferences_dir=get_builtin_preferences_dir()))
        self.state = app.state
        self.state.coordinator.inject_delay = 0
        self.client = self.enterContext(TestClient(app))
        self.enterContext(patch("shutil.which", return_value="codex"))
        project = tmp_path / "repo"
        project.mkdir()
        self.client.post("/api/projects", json={"name": "proj", "root_path": str(project)}).raise_for_status()
        self.client.post("/api/specs", json={"slug": "one", "project": "proj", "title": "Spec"}).raise_for_status()
        self.client.put("/api/agents", json={"default": {"agent": "codex", "effort": "ultra"}}).raise_for_status()

    def test_draft_blank_title(self):
        result = self.client.post("/api/sessions/create-spec", json={
            "project": "proj", "title": "   ", "idea": "备选标题",
        }).raise_for_status().json()
        self.assertEqual(result["spec"]["title"], "备选标题")

    def test_draft_slug(self):
        name = "示例 Project"
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.client.post("/api/projects", json={"name": name, "root_path": root}).raise_for_status()
        result = self.client.post("/api/sessions/create-spec", json={"project": name}).raise_for_status().json()
        slug = result["spec"]["slug"]
        self.assertEqual(result["session"]["spec_slug"], slug)
        self.assertTrue(self.state.workflow.list_events(slug))

    def test_order_slug(self):
        name = "示例 Project"
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.client.post("/api/projects", json={"name": name, "root_path": root}).raise_for_status()
        drafting = self.state.drafting
        with patch.object(drafting.repo, "bind_spec_slug", return_value={}) as bind, patch.object(
            drafting.dispatcher, "dispatch"
        ):
            result = drafting.launch_order(dict(id=7, project_name=name, title="订单",
                                                plugin_name="demo", external_id="order"))
        slug = result["spec"]["slug"]
        bind.assert_called_once_with(7, slug)
        self.assertEqual(result["session"]["spec_slug"], slug)
        self.assertEqual(result["spec"]["ext_data"]["intake_order_id"], 7)

    def test_publish_cleanup_failure(self):
        sessions, recovery, distiller = Mock(), Mock(), Mock()
        sessions.list_sessions_for_spec.return_value = [
            {"session_id": "bad", "status": "idle"},
            {"session_id": "busy", "status": "running"},
            {"session_id": "ok", "status": "exited"},
        ]
        sessions.stop_session.side_effect = [OSError("stop failed"), True]
        with self.assertLogs("spec_hub.core.archive", level="ERROR"):
            ArchiveService(self.state.service, sessions, recovery, distiller).after_publish({"slug": "one", "id": 1})
        self.assertEqual(sessions.stop_session.call_args_list, [call("bad"), call("ok")])
        recovery.mark_spec_verify_sessions_closed.assert_called_once_with(1)
        distiller.enqueue_pending_for_spec.assert_called_once_with(1)

    def test_child_inherits_workbench_review_preferences(self):
        sess = self.client.post("/api/specs/one/session", json={}).raise_for_status().json()
        env = self.state.sessions.get_session(sess["session_id"]).terminal.pty.env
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
        if not hasattr(session.terminal.pty, "rollout"):
            session.terminal.pty.rollout = Rollout(session.terminal.pty.env, session.session_id)
        rollout = session.terminal.pty.rollout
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

    def test_draft_save_rechecks_content_version_and_write_failure(self):
        url = "/api/specs/one"
        draft = self.client.get(url).raise_for_status().json()
        path = Path(draft["file_path"])
        original = path.read_bytes()
        save = dict(status="saved", content=draft["content"], version=draft["workflow"]["version"])
        for change in (dict(content="旧正文"), dict(version=save["version"] + 1)):
            self.assertEqual(self.client.post(url + "/status", json=save | change).status_code, 409)
            self.assertEqual(path.read_bytes(), original)
        with patch("spec_hub.core.spec.update_status_in_file", side_effect=OSError("写入失败")):
            self.assertEqual(self.client.post(url + "/status", json=save).status_code, 409)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.client.get(url).json()["status"], "draft")
        self.assertEqual(self.client.post(url + "/status", json=save).json()["status"], "saved")

    def test_draft_handoff_and_late_turn(self):
        draft = self.main_session()
        self.record(draft, "task_started", turn_id="partial")
        self.record(draft, "patch_apply_end", success=True)
        self.record(draft, "task_complete", turn_id="partial", last_agent_message="待确认\n[TASK:pending]")
        assert not draft.terminal.pty.writes
        self.state.service.set_status("one", "saved")
        runtime = self.state.sessions
        url = "/api/specs/one/dispatch-phase"
        runtime.write_input(draft.session_id, "尚未发送")
        assert self.client.post(url, json={"phase": "P1"}).status_code == 409
        runtime.write_input(draft.session_id, "\x15")
        self.client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        self.client.post(url, json={"phase": "P1"}).raise_for_status()
        main = runtime.get_session_for_spec("one")
        assert main.profile == draft.profile and main.mode == "implement"
        assert not main.resumed and "developer_instructions" not in str(main.terminal.pty.spawn_cmd)
        assert draft.draft_history and len(main.terminal.pty.writes) == 2
        before = self.state.workflow.list_events("one")
        self.record(draft, "task_started", turn_id="late")
        self.record(draft, "patch_apply_end", success=True)
        self.record(draft, "task_complete", turn_id="late")
        assert self.state.workflow.list_events("one") == before
        self.record(main, "task_started", turn_id="blocked")
        assert main.thread_id and main.thread_id != draft.thread_id
        self.record(main, "patch_apply_end", success=True)
        self.record(main, "task_complete", turn_id="blocked", last_agent_message="无法开工\n[TASK:pending]")
        assert self.state.workflow.get_state("one").task == "exec"
        assert self.main_session() is main
        assert len(main.terminal.pty.writes) == 2

    def test_restart_preserves_guard_until_dispatch(self):
        draft = self.main_session()
        self.record(draft, "task_started", turn_id="draft")
        self.record(draft, "task_complete", turn_id="draft")
        self.state.service.set_status("one", "in_progress")
        self.client.delete("/api/sessions/" + draft.session_id).raise_for_status()
        reopened = self.main_session()
        assert reopened.mode == "create" and reopened.thread_id == draft.thread_id
        assert "developer_instructions" in str(reopened.terminal.pty.spawn_cmd)
        self.client.post("/api/specs/one/dispatch-phase", json={"phase": "P1"}).raise_for_status()
        main = self.main_session()
        assert main.mode == "implement" and not main.resumed
        self.record(main, "task_started", turn_id="refusal")
        self.record(main, "patch_apply_end", success=True)
        self.record(main, "task_complete", turn_id="refusal", last_agent_message="无法开工。")
        assert self.state.workflow.get_state("one").task == "exec"

    def test_typing_during_phase_paste_cancels_automatic_enter(self):
        self.state.service.set_status("one", "in_progress")
        main = self.main_session()
        runtime = self.state.sessions
        url = "/api/specs/one/dispatch-phase"

        def type_before_enter(delay):
            runtime.write_input(main.session_id, "未发送的补充")
            return False

        with patch.object(main.terminal.stop_event, "wait", side_effect=type_before_enter):
            result = self.client.post(url, json={"phase": "P1"})
        assert result.status_code == 409 and "送达未知" in result.text
        assert main.pending_input and main.terminal.pty.writes[-1] == "未发送的补充"
        assert "\r" not in main.terminal.pty.writes
        assert self.client.post(url, json={"phase": "P1"}).status_code == 409
        assert len(main.terminal.pty.writes) == 2

    def test_codex_color_replies_do_not_reach_prompt(self):
        main = self.main_session()
        write = self.state.sessions.write_input
        fg = "\x1b]10;rgb:2020/2929/3838\x1b\\"
        bg = "\x1b]11;rgb:f6f6/f8f8/fcfc\x07"
        for reply in (fg, bg, fg + bg):
            write(main.session_id, reply)
        self.assertEqual(main.terminal.pty.writes, [])
        self.assertFalse(main.pending_input)
        for text in ("\x1b", fg[1:-2], "\x1b[200~" + bg + "\x1b[201~"):
            write(main.session_id, text)
            self.assertEqual(main.terminal.pty.writes[-1], text)
        self.assertTrue(main.pending_input)

    def test_history_key_cancels_enter_but_terminal_reports_do_not(self):
        main = self.main_session()
        runtime = self.state.sessions
        sid = main.session_id
        reports = "\x1b[?2004;1$y\x1b[?9001;0$y\x1b[12;40R\x1b[?1;2c"

        def report_before_enter(delay):
            runtime.write_input(sid, reports + "\x1b]11;rgb:ffff/ffff/ffff\x1b\\")
            return False

        with patch.object(main.terminal.stop_event, "wait", side_effect=report_before_enter):
            runtime.submit_line(sid, "first\r", wait_for_enter=True)
        assert main.terminal.pty.writes == ["first", reports, "\r"]
        assert not main.pending_input

        def recall_before_enter(delay):
            runtime.write_input(sid, "\x1b[A")
            return False

        with patch.object(main.terminal.stop_event, "wait", side_effect=recall_before_enter):
            with self.assertRaisesRegex(RuntimeError, "取消自动提交"):
                runtime.submit_line(sid, "next\r", wait_for_enter=True)
        assert main.terminal.pty.writes[-2:] == ["next", "\x1b[A"]
        assert main.pending_input

    def test_clearing_during_paste_also_cancels_enter(self):
        main = self.main_session()
        runtime = self.state.sessions

        def clear_before_enter(delay):
            runtime.write_input(main.session_id, "\x15")
            return False

        with patch.object(main.terminal.stop_event, "wait", side_effect=clear_before_enter):
            with self.assertRaisesRegex(RuntimeError, "取消自动提交"):
                runtime.submit_line(main.session_id, "phase\r", wait_for_enter=True)
        assert not main.pending_input
        assert main.terminal.pty.writes == ["phase", "\x15"]

    def test_saved_history_requires_progress_check(self):
        self.state.service.set_status("one", "saved")
        url = "/api/specs/one"
        self.client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status()
        self.state.service.set_status("one", "saved")
        summary = self.client.get(url).raise_for_status().json()
        assert summary["prior_dispatch"] == "P1"
        request = {"phase": "P1", "version": summary["workflow"]["version"]}
        assert self.client.post(url + "/dispatch-phase", json=request).status_code == 409
        assert self.client.post(url + "/dispatch-phase", json=dict(request, repeat=True, content="old")).status_code == 409
        assert len(self.main_session().terminal.pty.writes) == 2

    def test_cold_start_does_not_dispatch_until_ready(self):
        self.state.service.set_status("one", "saved")
        draft = self.main_session()
        assert draft.mode == "create" and draft.ready_event.wait(1)
        runtime = self.state.sessions
        start = runtime.start_session

        def cold(**kwargs):
            session = start(**kwargs)
            assert session.ready_event.wait(1)
            session.ready_event.clear()
            self.enterContext(patch.object(session.ready_event, "wait", side_effect=lambda timeout: session.ready_event.is_set()))
            return session

        url = "/api/specs/one/dispatch-phase"
        with patch.object(runtime, "start_session", side_effect=cold):
            response = self.client.post(url, json={"phase": "P1"})
        assert response.status_code == 409 and "尚未开始" in response.text
        main = runtime.get_session_for_spec("one")
        assert main is not draft and main.mode == "implement"
        assert not main.terminal.pty.writes and not draft.terminal.pty.writes
        main.observe_output("› ")
        self.client.post(url, json={"phase": "P1"}).raise_for_status()
        assert len(main.terminal.pty.writes) == 2

    def test_recover_misrouted_phase_after_confirmation(self):
        from spec_hub.core.workflow import WorkflowEvent
        draft = self.main_session()
        self.state.service.set_status("one", "in_progress")
        wf = self.state.workflow
        wf.dispatch("one", WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}), status="in_progress")
        state, _ = wf.dispatch("one", WorkflowEvent("AgentTurnFinished", {
            "turn_id": "misreported", "mutated": True}), status="in_progress")
        assert state.task == "review"
        url = "/api/specs/one/dispatch-phase"
        body = {"phase": "P1", "version": state.version}
        assert self.client.post(url, json=body).status_code == 409
        body["repeat"] = True
        assert self.client.post(url, json=body).status_code == 409
        body["recover_session_id"] = draft.session_id
        runtime = self.state.sessions
        start = runtime.start_session

        def delayed(**args):
            session = start(**args)
            assert session.ready_event.wait(1)
            session.ready_event.clear()
            self.enterContext(patch.object(session.ready_event, "wait", side_effect=lambda timeout: session.ready_event.is_set()))
            return session

        with patch.object(runtime, "start_session", side_effect=delayed):
            response = self.client.post(url, json=body)
        assert response.status_code == 409 and "尚未开始" in response.text
        new = runtime.get_session_for_spec("one")
        assert not new.terminal.pty.writes and new.recovery_version == state.version
        new.observe_output("› ")
        assert self.client.post(url, json=body).status_code == 409
        assert not new.terminal.pty.writes
        body["recover_session_id"] = new.session_id
        self.client.post(url, json=body).raise_for_status()
        assert runtime.get_session_for_spec("one") is new
        assert self.client.post(url, json=body).status_code == 409
        assert not draft.terminal.pty.writes
        assert self.main_session().mode == "implement"

    def test_between_turn_document_change_is_not_coding(self):
        self.state.service.set_status("one", "in_progress")
        session = self.main_session()
        self.client.post("/api/specs/one/dispatch-phase", json={"phase": "P1"}).raise_for_status()
        with session.document.open("a", encoding="utf8") as f:
            f.write("\n外部保存\n")
        self.record(session, "task_started", turn_id="read")
        self.record(session, "task_complete", turn_id="read")
        assert self.state.workflow.get_state("one").task == "exec"
        assert len(session.terminal.pty.writes) == 2

    def test_dispatch_once_across_slug_code_and_concurrent_clicks(self):
        doc = self.state.service.set_status("one", "saved")
        runtime = self.state.sessions
        url = "/api/specs/one/dispatch-phase"
        def send(ref):
            return self.client.post(f"/api/specs/{ref}/dispatch-phase", json={"phase": "P1"})

        with patch.object(self.state.service, "set_status", wraps=self.state.service.set_status) as transition:
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(send, ("one", doc["code"])))
            self.assertEqual(sorted(r.status_code for r in results), [200, 409])
            transition.assert_called_once_with("one", "in_progress")
        events = self.state.workflow.list_events("one")
        self.assertEqual(sum(e["event_type"] == "PhaseDispatched" for e in events), 1)
        session = runtime.get_session_for_spec("one")
        self.assertEqual(len(runtime.live_summaries()), 1)
        self.assertEqual(len(session.terminal.pty.writes), 2)
        self.assertEqual(session.terminal.pty.writes[-1], "\r")
        version = self.state.workflow.get_state("one").version
        stale = self.client.post(url, json={"phase": "P1", "version": version - 1, "repeat": True})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.state.workflow.list_events("one"), events)

    def test_changed_goal_before_delayed_advance_requires_new_dispatch(self):
        from spec_hub.core.workflow import WorkflowEvent

        self.state.service.set_status("one", "in_progress")
        session = self.main_session()
        workflow = self.state.workflow
        coordinator = self.state.coordinator
        doc = self.state.service.show_spec("one")
        path = Path(doc["file_path"])
        path.write_text("# 工作\n### P1：开发\n- [x] 开发\n### P2：检查\n- [ ] 验收\n", encoding="utf-8")
        plan = coordinator._plan(self.state.service.show_spec("one"), "P1", session)
        assert plan["phase"] == "P2"
        for event in (
            WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}),
            WorkflowEvent("PhaseScheduled", {"plan": plan}),
            WorkflowEvent("AgentTurnFinished", {"verdict": "review", "turn_id": "first"}),
            WorkflowEvent("AgentTurnFinished", {"verdict": "passed", "turn_id": "second",
                "explicit_delivery": True, "next_phase_id": "P2", "authorization": plan}),
        ):
            state, effects = workflow.dispatch("one", event)
        assert state.wf == "P2"
        path.write_text(path.read_text(encoding="utf-8") + "\n目标已改变\n", encoding="utf-8")
        coordinator._execute_effects(session, effects, state.version)
        stopped = workflow.get_state("one")
        assert (stopped.wf, stopped.task, stopped.review_round) == ("P1", "passed", 1)
        assert not stopped.scheduled
        assert workflow.dispatch("one", WorkflowEvent("WorkflowResumed", {"action": "resume"})) == (stopped, [])

    def test_failed_phase_start_and_uncertain_input(self):
        service, runtime = self.state.service, self.state.sessions
        service.set_status("one", "saved")
        url = "/api/specs/one/dispatch-phase"
        request = {"phase": "P1"}
        with patch.object(service, "set_status", wraps=service.set_status) as change:
            with patch.object(runtime, "start_session", side_effect=FileNotFoundError("missing")):
                self.assertEqual(self.client.post(url, json=request).status_code, 400)
            self.assertFalse(any(e["event_type"] == "PhaseDispatched"
                                 for e in self.state.workflow.list_events("one")))
            with patch.object(runtime, "submit_line", side_effect=OSError("interrupted")) as submit:
                self.assertEqual(self.client.post(url, json=request).status_code, 409)
                self.assertEqual(self.client.post(url, json=request).status_code, 409)
                submit.assert_called_once()
            change.assert_called_once()
        events = self.state.workflow.list_events("one")
        self.assertEqual(sum(e["event_type"] == "PhaseDispatched" for e in events), 1)
        self.assertFalse(runtime.get_session_for_spec("one").terminal.pty.writes)

    def test_invalid_or_busy_phase_does_not_change_saved_spec(self):
        service = self.state.service
        doc = service.set_status("one", "saved")
        url = "/api/specs/one/dispatch-phase"
        self.assertEqual(self.client.post(url, json={"phase": "P9"}).status_code, 409)
        self.assertEqual(self.state.sessions.live_summaries(), [])
        session = self.main_session()
        self.record(session, "task_started", turn_id="busy")
        self.assertEqual(self.client.post(url, json={"phase": "P1"}).status_code, 409)
        self.assertFalse(session.terminal.pty.writes)
        self.assertEqual(service.show_spec(doc["slug"])["status"], "saved")

    def test_codex_review_and_resume_keep_original_session(self):
        session = self.main_session()
        self.assertIsNone(session.thread_id)
        self.assertIn('model_reasoning_effort="ultra"', session.terminal.pty.spawn_cmd)
        self.record(session, "task_started", turn_id="first")
        self.client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        assert self.main_session() is session
        self.record(session, "patch_apply_end", success=True)
        self.record(session, "task_complete", turn_id="first", last_agent_message="[TASK:review]")
        self.record(session, "task_complete", turn_id="first", last_agent_message="[TASK:review]")
        assert sum("review" in x.lower() for x in session.terminal.pty.writes) == 1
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
        assert restored.terminal.pty.spawn_cmd[2:4] == ["resume", session.thread_id]
        assert not list(Rollout(restored.terminal.pty.env, restored.session_id, restored.thread_id).events())

    def test_superseded_turn_cannot_advance_current_session(self):
        stale = self.main_session()
        self.record(stale, "task_started", turn_id="old")
        current = self.client.post("/api/specs/one/session", json={
            "resume": False, "reuse_existing": False,
        }).raise_for_status().json()
        with patch.object(self.state.sessions, "on_session_stop") as stop:
            self.record(stale, "task_complete", turn_id="old", last_agent_message="[TASK:passed]")
            stop.assert_not_called()
        self.assertEqual(self.main_session().session_id, current["session_id"])

    def test_shutdown_continues_after_one_terminal_fails_to_stop(self):
        main = self.main_session()
        runtime = self.state.sessions
        info = self.client.post("/api/specs/one/chat-sessions", json={}).raise_for_status().json()["session"]
        chat = runtime.get_session(info["session_id"])
        with patch.object(main.terminal, "stop", side_effect=OSError("still running")):
            with self.assertLogs("spec_hub.runtime.agent", level="ERROR"):
                runtime.close_all()
        self.assertNotEqual(main.compute_live_status(), "exited")
        self.assertFalse(chat.terminal.pty.isalive())
        runtime.stop_session(main.session_id)
        self.assertFalse(main.terminal.pty.isalive())

    def test_registration_failure_releases_terminal(self):
        spawned = []

        def spawn(*args, **kwargs):
            spawned.append(FakePtyProcess.spawn(*args, **kwargs))
            return spawned[-1]

        runtime = self.state.sessions
        with patch("spec_hub.runtime.terminal._spawn_pty", spawn), patch.object(
            runtime.bindings, "record_start", side_effect=RuntimeError("storage failure")
        ):
            with self.assertRaisesRegex(RuntimeError, "storage failure"):
                runtime.start_session(project_id=None, project_name="test", cwd=str(Path.cwd()), command="cmd.exe")
        self.assertFalse(spawned[0].isalive())
        self.assertEqual(runtime.list_sessions(), [])

    def test_native_terminal_and_side_tab_isolation(self):
        main = self.main_session()
        info = self.client.post("/api/specs/one/chat-sessions", json={}).raise_for_status().json()["session"]
        sid = info["session_id"]
        chat = self.state.sessions.get_session(sid)
        self.state.sessions.write_input(sid, "/model")
        self.state.sessions.resize(sid, 100, 25)
        assert chat.terminal.pty.cols == 100 and chat.terminal.pty.rows == 25
        self.record(chat, "task_started", turn_id="chat")
        self.record(chat, "task_complete", turn_id="chat", last_agent_message="[TASK:passed]")
        assert chat.terminal.pty.writes == ["/model"]
        assert not list(Rollout(main.terminal.pty.env, main.session_id).events())
        assert not self.client.get("/api/specs/one").json()["codex_thread_id"]

    def test_empty_codex_tab_has_no_resumable_rollout(self):
        client, state = self.client, self.state
        info = client.post("/api/specs/one/session", json={}).raise_for_status().json()
        client.delete("/api/sessions/" + info["session_id"]).raise_for_status()
        assert not client.get("/api/specs/one").json()["codex_thread_id"]
        assert not client.post("/api/specs/one/session", json={}).json()["resumed"]

    def test_missing_codex_rollout_is_not_offered_for_verify_restore(self):
        spec = self.client.get("/api/specs/one").json()
        runtime = self.state.sessions
        tab = runtime.start_session(
            project_id=spec["project_id"], project_name="proj", cwd=spec["project_root_path"],
            spec_id=spec["id"], spec_slug="one", mode="verify",
        )
        self.record(tab, "task_started", turn_id="verify")
        runtime.stop_session(tab.session_id, closed_by_user=False)
        self.assertEqual(self.client.get("/api/specs/one").json()["resumable_verify_count"], 1)
        with patch.object(Path, "glob", side_effect=AssertionError("history rescan")):
            rows = self.client.get("/api/specs").raise_for_status().json()
            self.assertEqual(rows[0]["resumable_verify_count"], 1)
        Path(tab.transcript_path).unlink()
        self.assertEqual(self.client.get("/api/specs/one").json()["resumable_verify_count"], 0)

    def test_verify_restore_keeps_codex_and_profile(self):
        client, state = self.client, self.state
        spec = client.get("/api/specs/one").json()
        args = {"project_id": spec["project_id"], "project_name": "proj",
                "cwd": spec["project_root_path"], "spec_id": spec["id"], "spec_slug": "one"}
        sess = state.sessions.start_session(**args, mode="verify")
        self.record(sess, "task_started", turn_id="v1")
        state.sessions.stop_session(sess.session_id, closed_by_user=False)
        client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        restored = state.verify_recovery.restore_verify_sessions_for_spec(spec_id=spec["id"], spec_slug="one")
        assert len(restored) == 1
        assert restored[0].thread_id == sess.thread_id and restored[0].resumed
        assert restored[0].profile == sess.profile
        assert not state.verify_recovery.list_resumable_verify_sessions(spec["id"])

    def test_codex_cli_uses_native_binary_for_multiline_prompts(self):
        from spec_hub.cli.agents import _launch_agent_cli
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
        with patch("spec_hub.core.distill.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "NO_LESSON"
            assert state.distiller._run_headless("sample", None) == "NO_LESSON"
            assert "read-only" in run.call_args.args[0]
            assert 'model_reasoning_effort="low"' in run.call_args.args[0]
            assert run.call_args.kwargs["input"] == "sample"

    def test_codex_interruption_preserves_first_verify_report_reminder(self):
        spec = self.client.get("/api/specs/one").json()
        output = VerifyRun(Path(spec["project_root_path"]) / "run")
        session = self.state.sessions.start_session(
            project_id=spec["project_id"], project_name="proj", cwd=spec["project_root_path"],
            spec_id=spec["id"], spec_slug="one", mode="verify", output=output,
        )
        self.record(session, "task_started", turn_id="cancel")
        self.record(session, "turn_aborted", turn_id="cancel")
        self.assertEqual(session.compute_live_status(), "idle")
        self.assertFalse(session.terminal.pty.writes)
        with patch.object(self.state.sessions, "submit_line") as submit:
            for turn in ("finish", "retry"):
                self.record(session, "task_started", turn_id=turn)
                self.record(session, "task_complete", turn_id=turn)
                submit.assert_called_once()
            self.assertIn(output.report_path, submit.call_args.args[1])
        self.assertEqual(session.compute_live_status(), "idle")

    def test_completed_file_changes_cannot_self_pass(self):
        from spec_hub.core.workflow import WorkflowEvent, initial_workflow_state, reduce_workflow

        # Preserve event order, item kinds and outcomes without user content or identifiers.
        turns = json.loads((Path(__file__).parent / "fixtures/missed_turns.json").read_text("utf8"))
        assert len(turns) == 12 and sum(map(len, turns)) == 748
        main = self.main_session()
        for i, events in enumerate(turns):
            with self.subTest(case=i):
                turn_id = f"change-{i}"
                assert events[0] == "task_started"
                for record in events:
                    kind, *fields = record.split(":")
                    data = {}
                    if fields:
                        data["item"] = dict(zip(("type", "status"), fields))
                    elif kind in {"task_started", "task_complete", "turn_aborted"}:
                        data["turn_id"] = turn_id
                    self.record(main, kind, **data)
                event = self.state.workflow.list_events("one")[-1]["payload"]
                assert event["turn_id"] == turn_id and event["mutated"]
                assert not main.terminal.pty.writes
                state = initial_workflow_state("one", kind="spec", status="in_progress")
                state, _ = reduce_workflow(state, WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}))
                state, _ = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", {"verdict": "review"}))
                state, _ = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", dict(event, verdict="passed")))
                if events[-1] == "turn_aborted":
                    assert event["interrupted"] and state.task == "interrupted"
                    # The next historical sample is independent of this interrupted turn.
                    self.state.coordinator.handle_user_prompt(main, {"prompt": "继续"})
                    assert self.state.workflow.get_state("one").task == "exec"
                else:
                    assert (state.task, state.review_round) == ("review", 2)
        self.record(main, "task_started", turn_id="failed")
        self.record(main, "item_completed", item={"type": "FileChange", "status": "failed"})
        self.record(main, "task_complete", turn_id="failed")
        assert not self.state.workflow.list_events("one")[-1]["payload"]["mutated"]

    def test_review_question_pause_and_explicit_resume(self):
        session = self.main_session()
        def turn(name, text="", answer=""):
            self.record(session, "task_started", turn_id=name)
            self.record(session, "user_message", message=text)
            self.record(session, "task_complete", turn_id=name, last_agent_message=answer)

        turn("deliver", answer="[TASK:review]")
        turn("review", answer="[TASK:review]\n[NEXT_CMD] 复核交接")
        wf = self.state.workflow
        before = wf.get_state("one")
        assert before.review_round == 2
        writes = list(session.terminal.pty.writes)
        turn("question", "为什么又跑这个？", "需要验证边界")
        assert wf.get_state("one").review_round == 2
        turn("stop", "今天先到这里")
        paused = wf.get_state("one")
        assert paused.task == "interrupted"
        turn("status", "刚才改了什么？")
        assert wf.get_state("one") == paused and session.terminal.pty.writes == writes
        turn("question2", "继续吧？")
        assert wf.get_state("one") == paused
        turn("continue", "继续吧")
        resumed = wf.get_state("one")
        assert resumed.task == "review" and resumed.review_round == 2
        assert resumed.review_cycle == before.review_cycle
        assert wf.replay("one") == resumed

    def test_typed_resume_reconciles_changed_workspace_without_extra_enter(self):
        from spec_hub.cli import main
        session = self.main_session()
        coordinator = self.state.coordinator
        with patch.object(coordinator, "_checkpoint", side_effect=["before", "after"]):
            self.record(session, "task_started", turn_id="pause")
            self.record(session, "item_completed", item={"type": "UserMessage",
                        "content": [{"type": "text", "text": "暂停"}]})
            assert self.state.workflow.get_state("one").checkpoint == "before"
            self.record(session, "task_complete", turn_id="pause")
            self.record(session, "task_started", turn_id="resume")
            self.record(session, "item_completed", item={"type": "UserMessage",
                        "content": [{"type": "text", "text": "继续"}]})
        state = self.state.workflow.get_state("one")
        assert state.task == "exec" and "暂停期间工作区已变化" in state.gate_reason
        assert self.state.workflow.replay("one") == state
        with redirect_stdout(io.StringIO()) as out:
            assert main(["--data-dir", str(self.state.paths.data_dir), "pref", "context",
                         "one", "--scope", "spec"]) == 0
        assert "暂停期间工作区已变化" in out.getvalue() and "保留用户修改" in out.getvalue()
        assert not session.terminal.pty.writes

    def test_resume_hook_supplies_context_without_terminal_input(self):
        self.client.put("/api/agents", json={"default": {"agent": "claude"}}).raise_for_status()
        session = self.main_session()
        runtime = self.state.sessions
        with patch.object(self.state.coordinator, "_checkpoint", side_effect=["before", "after"]):
            for prompt in ("暂停", "继续"):
                result = runtime.handle_claude_hook(session.session_id, {
                    "hook_event_name": "UserPromptSubmit", "prompt": prompt})
        context = result["hook_output"]["hookSpecificOutput"]["additionalContext"]
        assert "暂停期间工作区已变化" in context and "保留用户修改" in context
        assert "pref context" in context and not session.terminal.pty.writes

    def test_late_prompt_ack_preserves_new_draft(self):
        main = self.main_session()
        runtime = self.state.sessions
        runtime.write_input(main.session_id, "上一条\r")
        runtime.write_input(main.session_id, "还在编辑")
        self.record(main, "task_started", turn_id="previous")
        assert main.pending_input
        self.record(main, "task_complete", turn_id="previous", last_agent_message="[TASK:review]")
        assert self.state.workflow.get_state("one").task == "interrupted"
        assert main.terminal.pty.writes == ["上一条\r", "还在编辑"]
        runtime.write_input(main.session_id, "\r")
        self.record(main, "task_started", turn_id="current")
        assert not main.pending_input

    def test_pause_between_paste_and_enter(self):
        main = self.main_session()
        self.record(main, "task_started", turn_id="delivery")

        def pause(delay):
            state = self.state.workflow.get_state("one")
            def checkpoint(doc):
                assert self.state.workflow.get_state("one").task == "interrupted"
                return "paused-files"

            with patch.object(self.state.coordinator, "_checkpoint", side_effect=checkpoint):
                self.state.coordinator.control("one", "pause", state.version, main.session_id)
            return False

        with patch.object(main.terminal.stop_event, "wait", side_effect=pause):
            self.record(main, "task_complete", turn_id="delivery", last_agent_message="[TASK:review]")
        assert self.state.workflow.get_state("one").task == "interrupted"
        assert "review prompt" in main.terminal.pty.writes[0]
        assert "\r" not in main.terminal.pty.writes

        paused = self.state.workflow.get_state("one")
        assert paused.checkpoint == "paused-files" and self.state.workflow.replay("one") == paused
        assert main.pending_input
        with self.assertRaisesRegex(RuntimeError, "未发输入"):
            self.state.coordinator.control("one", "resume", paused.version, main.session_id)
        assert len(main.terminal.pty.writes) == 1

    def test_input_changes_during_resume_snapshot(self):
        main = self.main_session()
        coordinator = self.state.coordinator
        self.record(main, "task_started", turn_id="edit")
        self.record(main, "turn_aborted", turn_id="edit")
        paused = self.state.workflow.get_state("one")

        def checkpoint(doc):
            self.state.sessions.write_input(main.session_id, "\x15")
            return "new"

        with patch.object(coordinator, "_checkpoint", side_effect=checkpoint):
            with self.assertRaisesRegex(RuntimeError, "输入已变化"):
                coordinator.control("one", "resume", paused.version, main.session_id)
        assert main.terminal.pty.writes == ["\x15"]
        assert self.state.workflow.get_state("one") == paused

    def test_unsent_text_defers_review_without_automatic_enter(self):
        main = self.main_session()
        self.record(main, "task_started", turn_id="delivery")
        self.state.sessions.write_input(main.session_id, "尚未发送")
        self.record(main, "task_complete", turn_id="delivery", last_agent_message="[TASK:review]")
        assert main.terminal.pty.writes == ["尚未发送"]
        state = self.state.workflow.get_state("one")
        assert state.task == "interrupted" and state.review_round == 1
        response = self.client.post("/api/specs/one/workflow/control", json={
            "action": "resume", "version": state.version, "session_id": main.session_id,
        })
        assert response.status_code == 409
        assert self.state.workflow.get_state("one") == state

    def test_codex_interruption_does_not_inject_review(self):
        session = self.main_session()
        self.record(session, "task_started", turn_id="edit")
        self.record(session, "patch_apply_end", success=True)
        self.record(session, "turn_aborted", turn_id="edit")
        assert self.client.get("/api/specs/one").json()["workflow"]["task"] == "interrupted"
        assert not session.terminal.pty.writes

    def test_shell_edit_to_central_spec_waits_for_delivery(self):
        session = self.main_session()
        self.record(session, "task_started", turn_id="shell")
        with session.document.open("a", encoding="utf-8") as file:
            file.write("Edited by shell")
        self.record(session, "task_complete", turn_id="shell")
        assert not session.terminal.pty.writes
        assert self.state.workflow.list_events("one")[-1]["payload"]["mutated"]
        self.record(session, "task_started", turn_id="deliver")
        self.record(session, "task_complete", turn_id="deliver", last_agent_message="[TASK:review]")
        assert "review" in session.terminal.pty.writes[0].lower()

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
