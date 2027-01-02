"""L1 & L2 unit tests: flat Workflow reducer (`kind/status/wf/task`), event replay, and SQLite WorkflowStore."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spec_hub.config import resolve_paths
from spec_hub.database import SQLiteStore
from spec_hub.core.workflow import WorkflowEvent, initial_workflow_state, reduce_workflow, replay_workflow
from spec_hub.core.workflow_prompts import DEFAULT_MAX_ROUNDS, LESSON_WF_ID, SPEC_WF_ID
from spec_hub.core.workflow_store import WorkflowStore


class TestWorkflowReducerAndStore(unittest.TestCase):
    def test_plan_is_bound_to_session_and_requirements(self):
        from types import SimpleNamespace
        from spec_hub.core.workflow_actions import WorkflowCoordinator

        text = "# 需求\n交付浏览器\n### P1：开发\n- [ ] 实现\n### P2：检查\n- [ ] 验收\n"

        def plan(content, sid="first"):
            return WorkflowCoordinator._plan({"content": content}, "P1", SimpleNamespace(session_id=sid))

        assert plan(text)["phase"] == "P2"
        assert plan(text) == plan(text.replace("[ ]", "[x]", 1))
        assert plan(text) != plan(text.replace("浏览器", "桌面"))
        assert plan(text) != plan(text, "second")
        assert not WorkflowCoordinator._plan({"content": text}, "P1", SimpleNamespace(session_id="first"), ready=True)
        assert plan(text) != plan(text.replace("实现", "实现 [x]"))

    def test_scope_and_uncertain_delivery(self):
        from dataclasses import replace
        from spec_hub.core.delivery import reported_checks
        from spec_hub.core.workflow import gaps, merge_checks

        checks = reported_checks("[必验未验证] 桌面 | 无设备\n[可选失败] 耗时 | 超时", "P1")
        assert len(gaps(checks)) == 1
        assert merge_checks(checks, reported_checks("[可选不适用] 桌面 | 无需", "P1")) == checks
        state = replace(initial_workflow_state("gate", kind="spec", status="in_progress"),
                        task="review", wf="P1", review_round=2, checks=checks)
        state, _ = reduce_workflow(state, WorkflowEvent("PhaseScheduled", {"plan": {"phase": "P2"}}))
        assert state.scheduled
        state, _ = reduce_workflow(state, WorkflowEvent("WorkflowPaused", {"uncertain": True}))
        assert not state.scheduled
        assert reduce_workflow(state, WorkflowEvent("WorkflowResumed", {"action": "resume"})) == (state, [])
        state, _ = reduce_workflow(state, WorkflowEvent("WorkflowResumed", {"action": "verify"}))
        assert state.task == "review" and state.review_round == 2
        state, effects = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", {
            "turn_id": "missing", "verdict": "passed", "explicit_delivery": True}))
        assert state.task == "interrupted" and not effects
        for choice in ("wait", "waive"):
            state, _ = reduce_workflow(state, WorkflowEvent("CheckDecision", {"name": "桌面", "choice": choice}))
            assert bool(gaps(state.checks)) == (choice == "wait")
            assert state.checks[0]["status"] == "未验证"

    def test_restore_budget_exhausted_before_resume_actions_existed(self):
        from spec_hub.core.workflow import WorkflowState

        for command, action in (("", "recheck"), ("修复遗漏", "repair")):
            state = WorkflowState.from_dict({
                "slug": "old", "status": "in_progress", "wf": "P1", "task": "max_rounds",
                "last_next_cmd": command, "review_round": 3, "max_rounds": 3, "version": 7,
            })
            assert state.resume_action == action
            resumed, _ = reduce_workflow(state, WorkflowEvent("WorkflowResumed", {"action": action}))
            assert resumed.task == "review"
            assert resumed.review_round == (4 if action == "recheck" else 1)
            assert resumed.review_cycle == (3 if action == "recheck" else 7)
            followup, _ = reduce_workflow(resumed, WorkflowEvent("AgentTurnFinished", {
                "turn_id": "progress", "explicit_delivery": True,
            }))
            assert followup.review_cycle == resumed.review_cycle

    def test_extra_recheck_is_single_and_repairs_have_a_bounded_budget(self):
        from dataclasses import replace
        for action, command in (("recheck", ""), ("recheck", "仅复核：验证恢复"), ("repair", "修复遗漏")):
            state = replace(initial_workflow_state("limit", kind="spec", status="in_progress"),
                            task="review", wf="P1", review_round=3, max_rounds=3, review_cycle=1, version=6)
            event = WorkflowEvent("AgentTurnFinished", {"turn_id": "last", "verdict": "review",
                                  "next_cmd": command})
            state, _ = reduce_workflow(state, event)
            assert state.task == "max_rounds" and state.resume_action == action
            assert command in state.gate_reason
            state, _ = reduce_workflow(state, WorkflowEvent("WorkflowResumed", {"action": action}))
            if action == "recheck":
                assert state.review_round == state.max_rounds == 4 and state.review_cycle == 1
                state, _ = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", {"turn_id": "more", "verdict": "review"}))
                assert state.task == "max_rounds"
            else:
                assert (state.review_round, state.max_rounds) == (1, 3)
                assert state.review_cycle != 1

    def test_mutation_on_last_round_never_passes_or_advances(self):
        from dataclasses import replace

        for kind, status, phase, limit in [
            ("spec", "draft", SPEC_WF_ID, 2),
            ("spec", "in_progress", "P1", 3),
            ("lesson", "draft", LESSON_WF_ID, 2),
        ]:
            with self.subTest(kind=kind, status=status):
                state = replace(
                    initial_workflow_state("last-review", kind=kind, status=status),
                    wf=phase, task="review", review_round=limit, max_rounds=limit,
                )
                nxt, effects = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", {
                    "turn_id": "final", "mutated": True, "verdict": "passed", "next_phase_id": "P2",
                }))
                self.assertEqual((nxt.task, nxt.status, nxt.wf), ("max_rounds", status, phase))
                self.assertEqual([e.effect_type for e in effects], ["notify_ui"])

    def test_spec_domain_two_round_budget_and_pass(self) -> None:
        self.assertEqual(DEFAULT_MAX_ROUNDS["spec"], 2)
        st = initial_workflow_state("s-draft", kind="spec", status="draft")
        st, eff = reduce_workflow(st, WorkflowEvent("SpecDraftStarted"))
        self.assertEqual(eff, [])
        self.assertEqual((st.kind, st.status, st.wf, st.task), ("spec", "draft", SPEC_WF_ID, "exec"))

        # Turn 1 pure clarification (mutated=False, no verdict) MUST stay in exec (no premature review!)
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t0", "mutated": False})
        )
        self.assertEqual((st.wf, st.task, st.review_round), (SPEC_WF_ID, "exec", 0))
        self.assertEqual(eff, [])

        # Turn 2 writes the draft (mutated=True) -> enters review(1/2)
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t1", "mutated": True})
        )
        self.assertEqual((st.wf, st.task, st.review_round), (SPEC_WF_ID, "review", 1))
        self.assertEqual(eff[0].effect_type, "inject_review")
        self.assertIn("spechub review prompt spec s-draft", eff[0].payload["kickstart"])
        self.assertIn("1/2", eff[0].payload["kickstart"])

        # Duplicate turn_id is idempotent
        st_dup, eff_dup = reduce_workflow(st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t1"}))
        self.assertEqual(st_dup, st)
        self.assertEqual(eff_dup, [])

        # Turn 2 without verdict -> round 2/2
        st, eff = reduce_workflow(st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t2"}))
        self.assertEqual((st.task, st.review_round), ("review", 2))
        self.assertEqual(eff[0].effect_type, "inject_review")

        # Turn 3 still no verdict -> hits max_rounds (2) and stops
        st, eff = reduce_workflow(st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t3"}))
        self.assertEqual(st.task, "max_rounds")
        self.assertFalse(any(e.effect_type == "inject_review" for e in eff))

        # Terminal task stays silent on subsequent turns
        st2, eff2 = reduce_workflow(st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t4"}))
        self.assertEqual(st2, st)
        self.assertEqual(eff2, [])

    def test_coding_domain_three_round_budget_per_phase(self) -> None:
        self.assertEqual(DEFAULT_MAX_ROUNDS["coding"], 3)
        st = initial_workflow_state("s-code", kind="spec", status="saved")

        # Dispatch P1 -> wf=P1, task=exec
        st, _ = reduce_workflow(st, WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}))
        self.assertEqual((st.status, st.wf, st.task), ("in_progress", "P1", "exec"))

        # Zero-mutation turn during coding exec (e.g. discussion / troubleshooting / background command)
        # stays in exec and does NOT prematurely inject Review.
        st_nomut, eff_nomut = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-t0", "mutated": False})
        )
        self.assertEqual((st_nomut.wf, st_nomut.task, st_nomut.review_round), ("P1", "exec", 0))
        self.assertEqual(eff_nomut, [])

        # P1 finishes exec with file mutations -> review 1/3 -> PASS -> passed
        st, eff = reduce_workflow(
            st_nomut, WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-t1", "mutated": True})
        )
        self.assertEqual((st.wf, st.task, st.review_round), ("P1", "review", 1))
        self.assertIn("spechub review prompt coding s-code --phase P1", eff[0].payload["kickstart"])

        st, _ = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-t2", "verdict": "passed"})
        )
        self.assertEqual((st.wf, st.task), ("P1", "passed"))

        # Casual follow-up turn after P1 passed does NOT re-trigger review
        st_follow, eff_follow = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-t3"})
        )
        self.assertEqual(st_follow, st)
        self.assertEqual(eff_follow, [])

        # Dispatch P2 -> explicit verdict="review" without mutations can still enter review;
        # if round 1 mutated files, even verdict="passed" MUST advance to round 2 (no self-pass!)
        st, _ = reduce_workflow(st, WorkflowEvent("PhaseDispatched", {"phase_id": "P2"}))
        self.assertEqual((st.wf, st.task, st.review_round), ("P2", "exec", 0))
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-t1", "verdict": "review"})
        )
        self.assertEqual((st.task, st.review_round), ("review", 1))
        st, eff = reduce_workflow(
            st,
            WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-t2", "verdict": "passed", "mutated": True}),
        )
        self.assertEqual((st.task, st.review_round), ("review", 2))
        self.assertEqual(eff[0].effect_type, "inject_review")

        # Round 2 with explicit verdict="review" -> advances to round 3
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-t3", "verdict": "review"})
        )
        self.assertEqual((st.task, st.review_round), ("review", 3))
        self.assertEqual(eff[0].effect_type, "inject_review")

        # Round 3 still not passed -> hits max_rounds
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-t4", "verdict": "review"})
        )
        self.assertEqual(st.task, "max_rounds")
        self.assertFalse(any(e.effect_type == "inject_review" for e in eff))

    def test_lesson_self_check_and_legacy_replay(self):
        state = initial_workflow_state("lesson", kind="lesson")
        passed, effects = reduce_workflow(state, WorkflowEvent("AgentTurnFinished", {
            "verdict": "passed", "mutated": True, "explicit_delivery": True, "self_check": True,
        }))
        self.assertEqual((passed.task, passed.status, passed.review_round), ("passed", "saved", 0))
        self.assertEqual([e.effect_type for e in effects], ["promote_lesson"])

    def test_archive_changes_are_scoped_to_explicit_requests(self):
        from spec_hub.core.archive import revised_plan
        job = {"target": {"branch": "topic"}, "policy": "release"}
        self.assertEqual(revised_plan("直接提交到Master分支上，别切分支", job), ("release", "master"))
        self.assertEqual(revised_plan("先在本地先在本地提到Master分支。别去推送", job), ("local", "master"))
        job["policy"] = "local"
        self.assertEqual(revised_plan("提交呀", job), ("local", "topic"))
        self.assertEqual(revised_plan("打标签推送", job), ("release", "topic"))
        for text in ("你帮我做不行吗？", "没事，你确保完成活就行了"):
            self.assertEqual(revised_plan(text, job), ("local", "topic"))
            with self.assertRaises(RuntimeError):
                revised_plan(text, dict(job, hold=True))
        for text in ("推送吗？", "别推送，推送", "你帮我推送不行吗？", "删除冲突提交", "之前说的是打标签推送"):
            with self.assertRaises(RuntimeError):
                revised_plan(text, job)

    def test_historical_lesson_domain_exec_to_two_round_review_and_auto_promote(self) -> None:
        self.assertEqual(DEFAULT_MAX_ROUNDS["lesson"], 2)
        st = initial_workflow_state("lesson-001", kind="lesson", status="draft")
        st, eff = reduce_workflow(st, WorkflowEvent("LessonDistillStarted"))
        self.assertEqual(eff, [])
        self.assertEqual((st.kind, st.status, st.wf, st.task), ("lesson", "draft", LESSON_WF_ID, "exec"))

        # Turn 1 finishes distilling -> enters 1/2 Lesson Review
        st, eff = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "l-distill", "mutated": True})
        )
        self.assertEqual((st.wf, st.task, st.review_round), (LESSON_WF_ID, "review", 1))
        self.assertEqual(eff[0].effect_type, "inject_review")
        self.assertIn("1/2", eff[0].payload["kickstart"])

        # Round 1 edits lesson (mutated=True) and emits [TASK:review] -> advances to round 2/2
        st_r2, eff_r2 = reduce_workflow(
            st,
            WorkflowEvent(
                "AgentTurnFinished",
                {"turn_id": "l-r1", "verdict": "review", "mutated": True, "next_cmd": "核对终稿"},
            ),
        )
        self.assertEqual((st_r2.wf, st_r2.task, st_r2.review_round), (LESSON_WF_ID, "review", 2))
        self.assertEqual(eff_r2[0].effect_type, "inject_review")
        self.assertIn("2/2", eff_r2[0].payload["kickstart"])

        # Round 2 zero-edit [TASK:passed] -> promotes lesson from draft ('提炼中') to saved ('教训')
        st_pass, eff_pass = reduce_workflow(
            st_r2,
            WorkflowEvent("AgentTurnFinished", {"turn_id": "l-pass", "verdict": "passed", "mutated": False}),
        )
        self.assertEqual((st_pass.status, st_pass.wf, st_pass.task), ("saved", LESSON_WF_ID, "passed"))
        self.assertTrue(any(e.effect_type == "promote_lesson" for e in eff_pass))

        # Without passed on round 2/2 -> hits max_rounds and stops
        st_end, eff_end = reduce_workflow(st_r2, WorkflowEvent("AgentTurnFinished", {"turn_id": "l-t2"}))
        self.assertEqual(st_end.task, "max_rounds")
        self.assertFalse(any(e.effect_type == "inject_review" for e in eff_end))

        # With escalated -> escalated terminal task (stays in draft for human decision)
        st_esc, _ = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "l-esc", "verdict": "escalated"})
        )
        self.assertEqual((st_esc.status, st_esc.task), ("draft", "escalated"))

    def test_human_prompt_rearms_terminal_gate_and_lifecycle_clears_stale_gate(self) -> None:
        st = initial_workflow_state("s-rearm", kind="spec", status="draft")
        st, _ = reduce_workflow(st, WorkflowEvent("SpecDraftStarted"))
        st, _ = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t1", "mutated": True})
        )
        st, _ = reduce_workflow(
            st, WorkflowEvent("AgentTurnFinished", {"turn_id": "t2", "verdict": "escalated"})
        )
        self.assertEqual(st.task, "escalated")
        self.assertIn("escalated", st.gate_reason)

        # Human sends a new prompt -> re-arms back to exec with review_round=0 and empty gate_reason
        st_rearmed, eff = reduce_workflow(st, WorkflowEvent("HumanPromptSubmitted"))
        self.assertEqual((st_rearmed.wf, st_rearmed.task, st_rearmed.review_round), (SPEC_WF_ID, "exec", 0))
        self.assertEqual(st_rearmed.gate_reason, "")
        self.assertEqual(eff[0].effect_type, "notify_ui")

        # Transitioning directly from escalated draft to saved / in_progress clears stale gate_reason
        st_saved, _ = reduce_workflow(st, WorkflowEvent("LifecycleChanged", {"status": "saved"}))
        self.assertEqual((st_saved.status, st_saved.wf, st_saved.task), ("saved", "", "pending"))
        self.assertEqual(st_saved.gate_reason, "")
        self.assertEqual(st_saved.last_verdict, "")

        st_prog, _ = reduce_workflow(st, WorkflowEvent("LifecycleChanged", {"status": "in_progress"}))
        self.assertEqual((st_prog.status, st_prog.wf, st_prog.task), ("in_progress", "", "pending"))
        self.assertEqual(st_prog.gate_reason, "")
        self.assertEqual(st_prog.last_verdict, "")

    def test_dispatch_rejects_stale_skipped_and_blocked_phases(self):
        from dataclasses import replace
        from spec_hub.core.workflow import dispatch_target

        phases = [{"id": "P1", "completed": False}, {"id": "P2", "completed": False}]
        state = initial_workflow_state("draft", status="saved")
        for invalid in ("P2", "P9", ""):
            with self.assertRaises(RuntimeError):
                dispatch_target(state, phases, invalid)
        phases[0]["completed"] = True
        self.assertEqual(dispatch_target(state, phases, "p2"), "P2")
        for task in ("exec", "review", "escalated", "max_rounds", "interrupted"):
            with self.assertRaises(RuntimeError):
                dispatch_target(replace(state, wf="P1", task=task), phases, "P2")
        phases[1]["completed"] = True
        with self.assertRaises(RuntimeError):
            dispatch_target(state, phases, "P2")

    def test_interrupt_and_full_replay_equivalence_across_restart(self) -> None:
        events = [
            WorkflowEvent("SpecDraftStarted"),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "d1", "mutated": True}),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "d2", "verdict": "passed"}),
            WorkflowEvent("LifecycleChanged", {"status": "saved"}),
            WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-1"}),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "p1-2", "verdict": "passed"}),
            WorkflowEvent("PhaseDispatched", {"phase_id": "P2"}),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-1", "interrupted": True}),
            WorkflowEvent("AgentTurnFinished", {"turn_id": "p2-2"}),  # ignored after interrupt
        ]

        with tempfile.TemporaryDirectory() as td:
            paths = resolve_paths(Path(td) / "hub-data")
            db = SQLiteStore(paths)
            store1 = WorkflowStore(db)
            last_state = None
            for ev in events:
                last_state, _ = store1.dispatch("replay-spec", ev, kind="spec", status="draft")

            # Simulate process restart with a brand new WorkflowStore over the same DB
            store2 = WorkflowStore(SQLiteStore(paths))
            loaded = store2.get_state("replay-spec")
            replayed_from_db = store2.replay("replay-spec")
            replayed_pure = replay_workflow("replay-spec", events)

            self.assertEqual(loaded, last_state)
            self.assertEqual(replayed_from_db, last_state)
            self.assertEqual(replayed_pure, last_state)
            self.assertEqual((loaded.status, loaded.wf, loaded.task), ("in_progress", "P2", "interrupted"))
            self.assertIn("中断", loaded.gate_reason)

    def test_next_cmd_gate_allows_safe_command_and_blocks_l2_violation(self) -> None:
        st = initial_workflow_state("s-cmd", kind="spec", status="saved")
        st, _ = reduce_workflow(st, WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}))
        st, _ = reduce_workflow(st, WorkflowEvent("AgentTurnFinished", {"turn_id": "c0", "mutated": True}))
        self.assertEqual((st.task, st.review_round), ("review", 1))

        # Safe L1 next_cmd passes gate and is injected into round 2 kickstart
        safe_cmd = "修复 reviewer.py 中断误判并运行 python -m unittest tests.test_workbench_review"
        st2, eff2 = reduce_workflow(
            st,
            WorkflowEvent(
                "AgentTurnFinished",
                {"turn_id": "c1", "verdict": "review", "next_cmd": safe_cmd},
            ),
        )
        self.assertEqual((st2.task, st2.review_round), ("review", 2))
        self.assertEqual(st2.last_next_cmd, safe_cmd)
        self.assertEqual(st2.gate_reason, "")
        self.assertEqual(eff2[0].effect_type, "inject_review")
        self.assertIn(safe_cmd, eff2[0].payload["kickstart"])
        instruction = eff2[0].payload["kickstart"]
        self.assertLess(instruction.index("--phase P1 --round 2"), instruction.index(safe_cmd))
        self.assertIn("仅增量复审", instruction)
        self.assertIn("默认禁止全量回归", instruction)

        # L2 forbidden next_cmd (e.g. git commit / editing preferences) is blocked by gate -> escalated with visible reason
        bad_cmd = "修改 spec_hub/assets/preferences/pref-code-health.md 并执行 git commit -m fix"
        st3, eff3 = reduce_workflow(
            st2,
            WorkflowEvent(
                "AgentTurnFinished",
                {"turn_id": "c2", "verdict": "review", "next_cmd": bad_cmd},
            ),
        )
        self.assertEqual(st3.task, "escalated")
        self.assertIn("L2 门禁拦截", st3.gate_reason)
        self.assertIn("L2 门禁拦截", st3.last_message)
        self.assertFalse(any(e.effect_type == "inject_review" for e in eff3))
        self.assertEqual(eff3[0].effect_type, "notify_ui")
        self.assertIn("L2 门禁拦截", eff3[0].payload["gate_reason"])

        # When P1 review passes and next_phase_id="P2" is supplied, automatically advances to P2 exec
        st_adv, eff_adv = reduce_workflow(
            st2,
            WorkflowEvent(
                "AgentTurnFinished",
                {"turn_id": "c4", "verdict": "passed", "next_phase_id": "P2"},
            ),
        )
        self.assertEqual((st_adv.wf, st_adv.task, st_adv.review_round), ("P2", "exec", 0))
        self.assertEqual(eff_adv[0].effect_type, "advance_phase")
        self.assertEqual(eff_adv[0].payload["phase_id"], "P2")

        # When the final phase (P2) passes with no next_phase_id, stays terminal passed
        st_p2_rev, _ = reduce_workflow(st_adv, WorkflowEvent("AgentTurnFinished", {"turn_id": "c5", "mutated": True}))
        st_p2_pass, eff_p2_pass = reduce_workflow(
            st_p2_rev,
            WorkflowEvent("AgentTurnFinished", {"turn_id": "c6", "verdict": "passed", "next_phase_id": ""}),
        )
        self.assertEqual((st_p2_pass.wf, st_p2_pass.task), ("P2", "passed"))
        self.assertFalse(any(e.effect_type == "advance_phase" for e in eff_p2_pass))


if __name__ == "__main__":
    unittest.main()
