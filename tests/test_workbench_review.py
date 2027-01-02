"""L3 integration tests: WorkflowCoordinator, Hook translation, Subagent guard, Lesson & Reviewer workspace."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from spec_hub.config import resolve_paths
from spec_hub.app import create_app
from spec_hub.runtime.claude_transcript import inspect_transcript_tail
from spec_hub.core.task_protocol import parse_terminal_task_outcome
from tests.fakes import FakePtyProcess


def _shell_cmd() -> str:
    return "cmd.exe" if sys.platform == "win32" else "/bin/sh"


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def _write_pref(prefs_dir: Path, filename: str, *, pref_id: str, title: str, scope: str) -> None:
    prefs_dir.mkdir(parents=True, exist_ok=True)
    (prefs_dir / filename).write_text(
        f"---\nid: {pref_id}\ntitle: {title}\nscope: {scope}\ndefault_severity: important\n---\n\n"
        f"## 规范\n- **红线**：{title}。\n",
        encoding="utf-8",
    )


class TestWorkbenchWorkflowIntegration(unittest.TestCase):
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

    def test_new_prompt_excludes_previous_verdict_before_last_message_is_flushed(self):
        path = _write_jsonl(self.tmp_path / "turn.jsonl", [
            {"type": "assistant", "uuid": "old", "content": "[TASK:passed]"},
            {"type": "user", "uuid": "new", "content": "复查最新改动"},
        ])
        current = inspect_transcript_tail(path, fallback_assistant_text="[TASK:escalated]")
        self.assertEqual(current.last_assistant_text, "[TASK:escalated]")
        self.assertNotEqual(current.turn_id, "old")
        self.assertEqual(inspect_transcript_tail(path).last_assistant_text, "")

    def test_stop_after_tool_result_uses_current_reply_and_keeps_prompt(self):
        path = _write_jsonl(self.tmp_path / "after-edit.jsonl", [
            {"type": "user", "uuid": "u1", "content": "复审"},
            {"type": "assistant", "uuid": "progress", "content": [
                {"type": "text", "text": "正在修改文件"},
                {"type": "tool_use", "name": "Edit", "id": "edit-1"},
            ]},
            {"type": "user", "uuid": "result", "content": [
                {"type": "tool_result", "tool_use_id": "edit-1", "content": "OK"},
            ]},
        ])
        turn = inspect_transcript_tail(path, fallback_assistant_text="[TASK:review]")
        self.assertEqual(turn.last_assistant_text, "[TASK:review]")
        self.assertEqual(turn.turn_id, "prompt:u1")
        self.assertTrue(turn.mutated_in_turn)
        self.assertFalse(turn.user_interrupted)

    def test_identical_stop_text_on_distinct_unflushed_turns(self):
        path = self.tmp_path / "partial.jsonl"

        def stop(prompt_id):
            _write_jsonl(path, [{"type": "user", "uuid": prompt_id, "content": "复审"}])
            return inspect_transcript_tail(path, fallback_assistant_text="[TASK:review]").turn_id

        first = stop("u1")
        self.assertEqual(first, stop("u1"))
        self.assertNotEqual(first, stop("u2"))

    def test_inspect_transcript_tail_strict_last_line_mutation_and_interrupt(self) -> None:
        tp = self.tmp_path / "t1.jsonl"
        # 1) Exact last line `[TASK:passed]` matches and detects zero mutations
        _write_jsonl(
            tp,
            [
                {"type": "user", "uuid": "u-1", "message": {"role": "user", "content": "请复审"}},
                {
                    "type": "assistant",
                    "uuid": "a-1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "零缺陷未改文件。\n[TASK:passed]"}],
                    },
                },
            ],
        )
        tail = inspect_transcript_tail(tp)
        self.assertEqual(parse_terminal_task_outcome(tail.last_assistant_text)[0], "passed")
        self.assertFalse(tail.mutated_in_turn)
        self.assertEqual(tail.turn_id, "a-1")
        self.assertFalse(tail.user_interrupted)

        # 2) Inline mention of `[TASK:passed]` in prose MUST NOT be falsely matched as passed
        _write_jsonl(
            tp,
            [
                {"type": "user", "uuid": "u-2", "message": {"role": "user", "content": "请复审"}},
                {
                    "type": "assistant",
                    "uuid": "a-2",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}},
                            {"type": "text", "text": "本轮改了代码，故不输出 [TASK:passed]，请继续复审。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        tail_mut = inspect_transcript_tail(tp)
        self.assertEqual(parse_terminal_task_outcome(tail_mut.last_assistant_text)[0], "review")
        self.assertTrue(tail_mut.mutated_in_turn)

        # 3) Prose mentioning `[TASK:passed]` without standalone last line -> verdict is None
        _write_jsonl(
            tp,
            [
                {
                    "type": "assistant",
                    "uuid": "a-3",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "说明：不能随便输出 [TASK:passed] 标记。"}],
                    },
                },
            ],
        )
        self.assertIsNone(parse_terminal_task_outcome(inspect_transcript_tail(tp).last_assistant_text)[0])

        # 4) User interrupt detection (real user text interrupt -> True)
        _write_jsonl(
            tp,
            [
                {"type": "user", "uuid": "u-3", "message": {"role": "user", "content": "[Request interrupted by user]"}},
            ],
        )
        tail_int = inspect_transcript_tail(tp)
        self.assertTrue(tail_int.user_interrupted)
        self.assertEqual(tail_int.turn_id, "u-3")

        # 5) Regression for LESSON-008: normal tool_result reading source/transcript mentioning
        #    `[Request interrupted by user` MUST NOT falsely trip `user_interrupted`
        _write_jsonl(
            tp,
            [
                {"type": "user", "uuid": "u-4", "message": {"role": "user", "content": "提炼 LESSON-008"}},
                {
                    "type": "user",
                    "uuid": "u-tool",
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t-read",
                                "content": '31\tUSER_INTERRUPT_MARKER = "[Request interrupted by user"',
                            }
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "uuid": "a-4",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": "已完成整改。\n[TASK:review]\n[NEXT_CMD] 运行 python -m unittest tests.test_workflow 并复查",
                            }
                        ],
                    },
                },
            ],
        )
        tail_cmd = inspect_transcript_tail(tp)
        self.assertFalse(tail_cmd.user_interrupted)
        self.assertEqual(parse_terminal_task_outcome(tail_cmd.last_assistant_text)[0], "review")
        self.assertEqual(parse_terminal_task_outcome(tail_cmd.last_assistant_text)[1], "运行 python -m unittest tests.test_workflow 并复查")
        self.assertEqual(tail_cmd.turn_id, "a-4")

    def test_spec_and_coding_workflow_with_all_todos_checked_still_reviews_phase(self) -> None:
        """Regression test for Bug 1: checking all TODOs during P2 must NOT skip P2's Review."""
        proj_dir = self.tmp_path / "proj"
        proj_dir.mkdir()
        paths = resolve_paths(self.tmp_path / "hub-data")
        app = create_app(paths)
        app.state.coordinator.inject_delay = 0.0

        injected: list[tuple[str, str]] = []
        orig_submit = app.state.sessions.submit_line

        def _capture_submit(sid: str, text: str, *, enter_delay: float = 0.15, **options) -> None:
            injected.append((sid, text))
            orig_submit(sid, text, enter_delay=enter_delay, **options)

        with patch.object(app.state.sessions, "submit_line", side_effect=_capture_submit):
            with TestClient(app) as client:
                client.post("/api/projects", json={"name": "proj", "root_path": str(proj_dir)})
                client.post(
                    "/api/specs",
                    json={"slug": "wf-spec", "project": "proj", "title": "Workflow SSOT Spec"},
                )
                # Manual /review endpoint is physically removed
                self.assertEqual(client.post("/api/specs/wf-spec/review", json={}).status_code, 404)

                sess = client.post(
                    "/api/specs/wf-spec/session",
                    json={"command": _shell_cmd()},
                ).json()
                sid = sess["session_id"]

                # Spec draft: pure clarifying turn (no file mutation) MUST stay in exec without premature review
                tp = self.tmp_path / "wf.jsonl"
                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "s-0", "message": {"role": "assistant", "content": "请先确认 3 个边界问题"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 0)

                # Once draft is actually written (Edit/Write tool_use), Stop triggers review(1/2)
                _write_jsonl(
                    tp,
                    [
                        {"type": "user", "uuid": "u-1", "message": {"role": "user", "content": "按方案 A 写"}},
                        {
                            "type": "assistant",
                            "uuid": "s-1",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "name": "Write", "input": {"file_path": "wf-spec.md"}},
                                    {"type": "text", "text": "草稿写完\n[TASK:review]"},
                                ],
                            },
                        },
                    ],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)
                self.assertIn("spechub review prompt spec wf-spec", injected[0][1])
                self.assertIn("1/2", injected[0][1])

                _write_jsonl(
                    tp,
                    [
                        {"type": "user", "uuid": "u-rev", "message": {"role": "user", "content": "Review"}},
                        {"type": "assistant", "uuid": "s-2", "message": {"role": "assistant", "content": "OK\n[TASK:passed]"}},
                    ],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)
                wf_spec = client.get("/api/specs/wf-spec/workflow?include_events=true").json()
                self.assertEqual((wf_spec["wf"], wf_spec["task"]), ("S1", "passed"))
                self.assertGreaterEqual(len(wf_spec["events"]), 2)

                # Dispatch P1, check off ALL TODOs across ALL phases, then trigger Stop:
                # P1 MUST still enter review(1/3) (TODO check never bypasses Review)!
                injected.clear()
                disp = client.post("/api/specs/wf-spec/dispatch-phase", json={"phase": "P1"})
                self.assertEqual(disp.status_code, 200)
                self.assertNotEqual(sid, disp.json()["session"]["session_id"])
                sid = disp.json()["session"]["session_id"]
                tp = self.tmp_path / "implementation.jsonl"
                self.assertEqual((disp.json()["workflow"]["wf"], disp.json()["workflow"]["task"]), ("P1", "exec"))
                injected.clear()

                phases = client.get("/api/specs/wf-spec/phases").json()["phases"]
                for ph in phases:
                    for t in ph["todos"]:
                        client.post(
                            f"/api/specs/wf-spec/todos/{ph['id']}/{t['index']}",
                            json={"checked": True, "no_hooks": True},
                        )

                _write_jsonl(
                    tp,
                    [
                        {
                            "type": "assistant",
                            "uuid": "p1-1",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "app.py"}},
                                    {"type": "text", "text": "P1 已全部勾完\n[TASK:review]"},
                                ],
                            },
                        }
                    ],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)
                self.assertIn("spechub review prompt coding wf-spec --phase P1", injected[0][1])
                self.assertIn("1/3", injected[0][1])

                # Once P1 receives [TASK:passed] (with zero edits), casual follow-up Stop turns stay silent
                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "p1-2", "message": {"role": "assistant", "content": "[TASK:passed]"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "p1-3", "message": {"role": "assistant", "content": "人工 review 小修完成"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-1", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)
                wf_after = client.get("/api/specs/wf-spec").json()["workflow"]
                self.assertEqual((wf_after["wf"], wf_after["task"]), ("P1", "passed"))

    def test_subagent_active_defers_stop_hook_and_side_tabs_are_ignored(self) -> None:
        proj_dir = self.tmp_path / "proj-sub"
        proj_dir.mkdir()
        paths = resolve_paths(self.tmp_path / "hub-data-sub")
        app = create_app(paths)
        app.state.coordinator.inject_delay = 0.0

        injected: list[str] = []
        with patch.object(
            app.state.sessions,
            "submit_line",
            side_effect=lambda sid, text, **kw: injected.append(text),
        ):
            with TestClient(app) as client:
                client.post("/api/projects", json={"name": "proj-sub", "root_path": str(proj_dir)})
                client.post(
                    "/api/specs",
                    json={"slug": "sub-spec", "project": "proj-sub", "title": "Subagent Guard"},
                )
                sess = client.post(
                    "/api/specs/sub-spec/session",
                    json={"command": _shell_cmd()},
                ).json()
                sid = sess["session_id"]

                # Side-tab Stop hook never triggers workflow
                chat = client.post(
                    "/api/specs/sub-spec/chat-sessions",
                    json={"label": "临时会话", "command": _shell_cmd()},
                ).json()["session"]
                client.post(
                    f"/api/sessions/{chat['session_id']}/hook",
                    json={"hook_event_name": "Stop", "last_assistant_message": "侧页签回复"},
                )
                self.assertEqual(injected, [])

                # Background subagent keeps main session `running` across intermediate Stop
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "SubagentStart", "agent_id": "agent-1"},
                )
                r_mid = client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "last_assistant_message": "等待 Subagent…"},
                )
                self.assertEqual(r_mid.json()["status"], "running")
                self.assertEqual(injected, [])

                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "SubagentStop", "agent_id": "agent-1"},
                )
                tp_sub = self.tmp_path / "sub.jsonl"
                _write_jsonl(
                    tp_sub,
                    [
                        {
                            "type": "assistant",
                            "uuid": "sub-done",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "name": "Write", "input": {"file_path": "sub.md"}},
                                    {"type": "text", "text": "完成初稿。\n[TASK:review]"},
                                ],
                            },
                        }
                    ],
                )
                r_done = client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "transcript_path": str(tp_sub)},
                )
                self.assertEqual(r_done.json()["status"], "idle")
                self.assertEqual(len(injected), 1)

    @patch.dict("os.environ", SPECHUB_PREFERENCES_DIR="")
    def test_lesson_two_round_review_and_reviewer_profile_isolation(self) -> None:
        from spec_hub.config import get_repo_root

        proj_dir = self.tmp_path / "proj-les"
        proj_dir.mkdir()
        paths = resolve_paths(self.tmp_path / "hub-data-les")
        _write_pref(
            paths.preferences_dir,
            "pref-architecture.md",
            pref_id="pref-architecture",
            title="架构第一性原理",
            scope="spec, coding, lesson",
        )
        app = create_app(paths)
        app.state.coordinator.inject_delay = 0.0

        injected: list[str] = []
        with patch.object(
            app.state.sessions,
            "submit_line",
            side_effect=lambda sid, text, **kw: injected.append(text),
        ):
            with TestClient(app) as client:
                client.post("/api/projects", json={"name": "proj-les", "root_path": str(proj_dir)})
                client.post(
                    "/api/projects",
                    json={"name": "spec-hub", "root_path": str(get_repo_root())},
                )
                lesson = app.state.service.lessons.create(
                    project_name="proj-les",
                    title="不要硬编码黑名单",
                    status="draft",
                    redlines="- 严禁硬编码关键词黑名单。",
                    pitfalls="- 容易误报。",
                )
                sess = client.post(
                    f"/api/specs/{lesson['slug']}/session",
                    json={"command": _shell_cmd()},
                ).json()
                sid = sess["session_id"]

                # Lesson gets 2 review rounds (round 1 allows L1 polish, round 2 zero-edit verification)
                tp = self.tmp_path / "les.jsonl"
                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "l-1", "message": {"role": "assistant", "content": "初稿"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-les", "transcript_path": str(tp)},
                )
                self.assertEqual(injected, [])
                _write_jsonl(tp, [{"type": "assistant", "uuid": "l-ready", "message": {
                    "role": "assistant", "content": "提炼完成。\n[TASK:review]",
                }}])
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-les", "transcript_path": str(tp)},
                ).raise_for_status()
                self.assertEqual(len(injected), 1)
                self.assertIn("1/2", injected[0])

                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "l-2", "message": {"role": "assistant", "content": "建议上提\n[TASK:escalated]"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-les", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)
                les_wf = client.get(f"/api/specs/{lesson['slug']}/workflow").json()
                self.assertEqual((les_wf["wf"], les_wf["task"]), ("L1", "escalated"))

                # Reviewer Persona session runs isolated with standalone data/reviewer_state.json
                sresp = client.post("/api/reviewer/session", json={"command": _shell_cmd()})
                self.assertEqual(sresp.status_code, 200)
                sdata = sresp.json()
                self.assertEqual(Path(sdata["session"]["cwd"]).resolve(), get_repo_root().resolve())
                self.assertEqual(sdata["session"]["mode"], "reviewer")
                self.assertLess(len(sdata["prompt"]), 1000)

                injected.clear()
                client.post(
                    f"/api/sessions/{sdata['session']['session_id']}/hook",
                    json={"hook_event_name": "Stop", "last_assistant_message": "已修改偏好文件。"},
                )
                self.assertEqual(injected, [])

                client.post(
                    f"/api/sessions/{sdata['session']['session_id']}/hook",
                    json={"hook_event_name": "UserPromptSubmit", "session_id": "rev-uuid-123"},
                )
                self.assertEqual(app.state.sessions.bindings.get_saved_reviewer_session_id(), "rev-uuid-123")

    def test_visible_lesson_distill_card_auto_review_promote_and_active_work_api(self) -> None:
        proj_dir = self.tmp_path / "proj-vdis"
        proj_dir.mkdir()
        paths = resolve_paths(self.tmp_path / "hub-data-vdis")
        app = create_app(paths)
        app.state.sessions.server_base_url = "http://127.0.0.1:8770"
        app.state.coordinator.inject_delay = 0.0

        injected: list[str] = []
        with patch.object(
            app.state.sessions,
            "submit_line",
            side_effect=lambda sid, text, **kw: injected.append(text),
        ):
            with TestClient(app) as client:
                client.post("/api/projects", json={"name": "proj-vdis", "root_path": str(proj_dir)})
                spec = client.post(
                    "/api/specs",
                    json={"slug": "src-spec", "project": "proj-vdis", "title": "Source Spec"},
                ).json()
                # Initially no active in_progress or distilling work
                aw0 = client.get("/api/active-work").json()
                self.assertFalse(aw0["has_active"])

                # Launch visible lesson distill -> creates draft LESSON card ('提炼中') + visible session
                launched = app.state.distiller.visible_distill_launcher(
                    spec=spec,
                    claude_session_id="src-csid-1",
                    transcript_path=str(self.tmp_path / "src.jsonl"),
                    command=_shell_cmd(),
                )
                self.assertIsNotNone(launched)
                lesson = launched["lesson"]
                les_sid = launched["session"]["session_id"]
                self.assertEqual(lesson["status"], "draft")
                wf_dis = client.get(f"/api/specs/{lesson['slug']}/workflow").json()
                self.assertEqual((wf_dis["wf"], wf_dis["task"]), ("L1", "exec"))

                # /api/active-work reports the distilling lesson (for close-window confirmation)
                aw1 = client.get("/api/active-work").json()
                self.assertTrue(aw1["has_active"])
                self.assertEqual([x["slug"] for x in aw1["distilling"]], [lesson["slug"]])

                # Stop #1 (distill finished) -> auto-injects 1/2 Lesson Review
                client.post(
                    f"/api/sessions/{les_sid}/hook",
                    json={"hook_event_name": "Stop", "last_assistant_message": "已完成提炼并写入文档。\n[TASK:review]"},
                )
                self.assertTrue(any("spechub review prompt lesson" in txt for txt in injected))
                wf_rev = client.get(f"/api/specs/{lesson['slug']}/workflow").json()
                self.assertEqual((wf_rev["wf"], wf_rev["task"]), ("L1", "review"))

                # Stop #2 ([TASK:passed]) -> auto-promotes lesson from draft ('提炼中') to saved ('教训')
                client.post(
                    f"/api/sessions/{les_sid}/hook",
                    json={"hook_event_name": "Stop", "last_assistant_message": "精简完成。\n[TASK:passed]"},
                )
                les_after = client.get(f"/api/specs/{lesson['slug']}").json()
                self.assertEqual(les_after["status"], "saved")
                self.assertFalse(client.get("/api/active-work").json()["has_active"])

                # Saved LESSON assets ('教训') are read-only: starting main or chat Claude sessions must be rejected
                self.assertEqual(
                    client.post(f"/api/specs/{lesson['slug']}/session", json={"command": _shell_cmd()}).status_code,
                    400,
                )
                self.assertEqual(
                    client.post(f"/api/specs/{lesson['slug']}/chat-sessions", json={"command": _shell_cmd()}).status_code,
                    400,
                )

                # Force-archive with exclude_from_search=True moves to archived and excludes from FTS5 & catalog
                arch = client.post(
                    f"/api/specs/{spec['slug']}/archive",
                    json={"no_hooks": True, "exclude_from_search": True},
                )
                self.assertEqual(arch.status_code, 200)
                self.assertTrue(arch.json()["ext_data"]["exclude_from_search"])
                self.assertEqual(
                    app.state.service.search_specs("Source Spec", project="proj-vdis"),
                    [],
                )
                self.assertNotIn(
                    spec["slug"],
                    [c["slug"] for c in app.state.service.catalog(project="proj-vdis")],
                )

                # Discarding a distilling LESSON via DELETE physically removes file & DB rows,
                # marks source session skipped, and refuses deleting non-lesson specs.
                self.assertEqual(client.delete(f"/api/specs/{spec['slug']}").status_code, 400)
                app.state.service.specs.record_spec_claude_session(
                    spec_id=spec["id"],
                    claude_session_id="src-csid-discard",
                    mode="implement",
                    cwd=str(proj_dir),
                )
                les2 = app.state.service.lessons.create(
                    project_name="proj-vdis",
                    title="Discard Me",
                    status="draft",
                    source_spec_slug=spec["slug"],
                    source_session_id="src-csid-discard",
                    trigger_scene="test",
                    redlines="- x",
                    pitfalls="- y",
                )
                les2_path = Path(les2["file_path"])
                self.assertTrue(les2_path.is_file())
                del_resp = client.delete(f"/api/specs/{les2['slug']}")
                self.assertEqual(del_resp.status_code, 200)
                self.assertFalse(les2_path.exists())
                self.assertEqual(client.get(f"/api/specs/{les2['slug']}").status_code, 404)
                link = app.state.service.specs.get_spec_claude_session(spec["id"], "src-csid-discard")
                self.assertIsNotNone(link)
                self.assertEqual(link["distill_status"], "skipped")
                self.assertIsNone(link["lesson_id"])

    def test_human_prompt_rearms_escalated_spec_and_ignores_auto_injected_prompt(self) -> None:
        """Human UserPromptSubmit re-arms escalated/max_rounds/interrupted, while auto-injected prompts do not."""
        proj_dir = self.tmp_path / "proj-rearm"
        proj_dir.mkdir()
        paths = resolve_paths(self.tmp_path / "hub-data-rearm")
        app = create_app(paths)
        app.state.coordinator.inject_delay = 0.0

        injected: list[str] = []
        with patch.object(
            app.state.sessions,
            "submit_line",
            side_effect=lambda sid, text, **kw: injected.append(text),
        ):
            with TestClient(app) as client:
                client.post("/api/projects", json={"name": "proj-rearm", "root_path": str(proj_dir)})
                client.post(
                    "/api/specs",
                    json={"slug": "rearm-spec", "project": "proj-rearm", "title": "Rearm Spec"},
                )
                sess = client.post(
                    "/api/specs/rearm-spec/session",
                    json={"command": _shell_cmd()},
                ).json()
                sid = sess["session_id"]
                tp = self.tmp_path / "rearm.jsonl"

                # Write draft -> enters review(1/2) (consumes 1 pending auto-inject on next UserPromptSubmit)
                _write_jsonl(
                    tp,
                    [
                        {
                            "type": "assistant",
                            "uuid": "r-1",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "name": "Write", "input": {"file_path": "rearm.md"}},
                                    {"type": "text", "text": "初稿写完\n[TASK:review]"},
                                ],
                            },
                        }
                    ],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-rearm", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 1)

                # Immediate UserPromptSubmit caused by auto-injected review kickstart MUST NOT reset review -> exec
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "UserPromptSubmit", "session_id": "csid-rearm"},
                )
                wf_rev = client.get("/api/specs/rearm-spec/workflow").json()
                self.assertEqual((wf_rev["wf"], wf_rev["task"], wf_rev["review_round"]), ("S1", "review", 1))

                # Review escalates -> terminal escalated
                _write_jsonl(
                    tp,
                    [{"type": "assistant", "uuid": "r-2", "message": {"role": "assistant", "content": "请确认\n[TASK:escalated]"}}],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-rearm", "transcript_path": str(tp)},
                )
                wf_esc = client.get("/api/specs/rearm-spec/workflow").json()
                self.assertEqual((wf_esc["wf"], wf_esc["task"]), ("S1", "escalated"))

                client.post(f"/api/sessions/{sid}/hook", json={
                    "hook_event_name": "UserPromptSubmit", "session_id": "csid-rearm", "prompt": "进度如何？",
                })
                assert client.get("/api/specs/rearm-spec/workflow").json() == wf_esc
                # Only a request for another correction cycle re-arms execution.
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "UserPromptSubmit", "session_id": "csid-rearm", "prompt": "继续整改"},
                )
                wf_rearmed = client.get("/api/specs/rearm-spec/workflow").json()
                self.assertEqual((wf_rearmed["wf"], wf_rearmed["task"], wf_rearmed["review_round"]), ("S1", "exec", 0))

                # Next draft mutation triggers fresh Review round 1/2
                _write_jsonl(
                    tp,
                    [
                        {"type": "user", "uuid": "u-2", "message": {"role": "user", "content": "按方案 1 改"}},
                        {
                            "type": "assistant",
                            "uuid": "r-3",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "rearm.md"}},
                                    {"type": "text", "text": "已按确认修订草稿\n[TASK:review]"},
                                ],
                            },
                        },
                    ],
                )
                client.post(
                    f"/api/sessions/{sid}/hook",
                    json={"hook_event_name": "Stop", "session_id": "csid-rearm", "transcript_path": str(tp)},
                )
                self.assertEqual(len(injected), 2)
                wf_rev2 = client.get("/api/specs/rearm-spec/workflow").json()
                self.assertEqual((wf_rev2["wf"], wf_rev2["task"], wf_rev2["review_round"]), ("S1", "review", 1))


if __name__ == "__main__":
    unittest.main()
