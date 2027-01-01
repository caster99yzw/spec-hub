"""Workflow automation engine: bridges agent turns and UI triggers to WorkflowStore.

All workflow state transitions and round budgets live exclusively in
`spec_hub.core.workflow` (`reduce_workflow`) and `spec_hub.core.workflow_store`
(`WorkflowStore`). This engine is the single orchestrator that:
1. Translates completed turns (excluding active subagents & side/reviewer tabs)
   into domain `WorkflowEvent("AgentTurnFinished", ...)`.
2. Translates human `UserPromptSubmit` hooks on main sessions into
   `WorkflowEvent("HumanPromptSubmitted", ...)` so escalated/max_rounds/interrupted
   workflows naturally re-arm once the human replies in the terminal.
3. Executes declarative `WorkflowEffect` outputs (`inject_review`, `advance_phase`,
   `promote_lesson`, `notify_ui`).
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from spec_hub.core.document import parse_spec_text
from spec_hub.core.spec import SpecService
from spec_hub.core.task_protocol import parse_terminal_task_outcome
from spec_hub.core.workflow import dispatch_target, WorkflowEffect, WorkflowEvent, WorkflowState
from spec_hub.core.workflow_prompts import build_phase_dispatch_line
from spec_hub.core.workflow_store import WorkflowStore
from spec_hub.runtime.session import AgentTurn

if TYPE_CHECKING:
    from spec_hub.runtime.agent import AgentRuntime
    from spec_hub.runtime.session import AgentSession


class WorkflowCoordinator:
    """Single automation orchestrator bridging AgentRuntime hooks & UI actions to WorkflowStore."""

    def __init__(
        self,
        service: SpecService,
        sessions: AgentRuntime,
        workflow: WorkflowStore,
        *,
        inject_delay: float = 0.25,
    ) -> None:
        self._phase_locks = [threading.Lock() for _ in range(64)]
        self.service = service
        self.sessions = sessions
        self.workflow = workflow
        self.inject_delay = max(0.0, float(inject_delay))
        # Tracks automated injections per session so the immediate UserPromptSubmit
        # fired by our own `submit_line` is never mistaken for a human intervention.
        self._auto_inject_lock = threading.Lock()
        self._pending_auto_injects: dict[str, int] = {}

    def dispatch_phase(self, slug, phase, *, version, repeat, cols, rows, hook_base_url, recover_session_id=None):
        ref = self.service.specs.get_by_ref(slug)
        if not ref:
            raise KeyError(slug)
        slug = ref["slug"]
        lock = self._phase_locks[hash(slug) % len(self._phase_locks)]
        with lock:
            doc = self.service.show_spec(slug)
            if not doc["content"]:
                raise RuntimeError("文档不存在或为空，请刷新后核对")
            if doc["kind"] != "spec" or doc["status"] in {"done", "archived"}:
                raise RuntimeError("当前文档不可执行")
            state = self.workflow.get_state(slug, status=doc["status"])
            if version is not None and version != state.version:
                raise RuntimeError("工作流已变化，请刷新后核对派发状态")
            # A checkout can replace content while preserving the previous mtime.
            phases = parse_spec_text(doc["content"]).phases_as_dicts()
            existing = self.sessions.get_session_for_spec(slug)
            live = existing and existing.compute_live_status() != "exited"
            if existing and (existing.spec_id != doc["id"] or existing.cwd != doc["project_root_path"]):
                raise RuntimeError("会话与当前项目不一致，请刷新核对")
            draft = existing and existing.mode == "create"
            retry = existing and existing.recovery_version == state.version
            recovering = (draft or retry) and doc["status"] == "in_progress" and state.wf.startswith("P")
            if recover_session_id is not None and (
                not recovering or existing.session_id != recover_session_id
            ):
                raise RuntimeError("主会话已切换，请重新核对实施状态")
            if recovering and (not repeat or version is None or not recover_session_id):
                raise RuntimeError("请核对草稿会话并确认尚未开工，再启动实施会话")
            target = dispatch_target(replace(state, task="exec") if recovering else state, phases, phase)
            if live and existing.pending_input:
                raise RuntimeError("主会话有未提交输入，请先处理或按 Ctrl+U 清空")
            if state.wf == target and state.task == "exec":
                if not repeat or version is None:
                    raise RuntimeError("已有派发记录，请核对终端后再决定是否重新执行")
            elif repeat and not recovering:
                raise RuntimeError("阶段已变化，请刷新后核对")
            if live and not existing.hook_driven:
                # A shell emits its banner before it can be distinguished from a busy terminal.
                deadline = time.monotonic() + 3
                while existing.compute_live_status() == "running" and time.monotonic() < deadline:
                    if existing.terminal.stop_event.wait(0.1):
                        break
            if live and existing.compute_live_status() != "idle":
                raise RuntimeError("主会话正忙，请等待当前输入处理完成")
            hooks = []
            if doc["status"] in {"draft", "saved"}:
                updated = self.service.set_status(slug, "in_progress")
                hooks = updated.get("hook_results", [])
                doc = updated
                state = self.workflow.get_state(slug, status="in_progress")
                if updated["status"] != "in_progress":
                    raise RuntimeError("文档状态已变化，请刷新后核对")
                dispatch_target(state, updated["phases"], target)
            session = existing
            if not live or draft:
                saved = doc.get("claude_session_id")
                prior = None if draft else self.sessions.bindings.resolve_resumable_claude_session_id(
                    spec_id=doc["id"], saved_csid=saved, cwd=doc["project_root_path"],
                )
                session = self.sessions.start_session(
                    project_id=doc["project_id"], project_name=doc["project"], cwd=doc["project_root_path"],
                    mode="implement", spec_id=doc["id"], spec_slug=slug,
                    claude_session_id=prior, resume=not draft, cols=cols, rows=rows,
                    reuse_existing=False, profile=existing.profile if draft else None,
                    hook_base_url=hook_base_url,
                )
                if session.resumed and session.claude_session_id and session.claude_session_id != saved:
                    self.service.specs.set_claude_session_id(slug, session.claude_session_id)
            if recovering:
                # A readiness timeout leaves the new terminal available for inspection.
                # A retry may only recover the same unstarted workflow version.
                session.recovery_version = state.version
            if session.hook_settings_file or session.profile.agent == "codex":
                if not session.ready_event.wait(timeout=6):
                    raise RuntimeError("尚未开始，实施会话未就绪，请核对终端后重试")
            if live and draft and (existing.pending_input or existing.compute_live_status() != "idle"):
                raise RuntimeError("尚未开始，草稿会话有新输入或状态变化，请先核对草稿记录")
            if session.mode != "implement" or session.pending_input:
                raise RuntimeError("尚未开始，请核对实施会话及未提交输入")
            if session.compute_live_status() == "exited" or self.sessions.get_session_for_spec(slug) is not session:
                raise RuntimeError("主会话已退出或切换，请刷新后重试")
            if session.hook_driven and session.compute_live_status() != "idle":
                raise RuntimeError("主会话正忙，请等待当前输入处理完成")
            state, _ = self.workflow.dispatch(
                slug, WorkflowEvent("PhaseDispatched", {"phase_id": target}),
                status="in_progress", expected_version=state.version,
            )
            session.recovery_version = None
            line = build_phase_dispatch_line(slug, target, file_path=doc["file_path"])
            try:
                self.sessions.submit_line(session.session_id, line, wait_for_enter=True)
            except Exception as exc:
                raise RuntimeError("派发已记录，送达未知，请核对终端后再决定是否重新执行") from exc
            return doc, session, state, hooks

    def _mark_auto_inject(self, session_id: str) -> None:
        with self._auto_inject_lock:
            self._pending_auto_injects[session_id] = (
                self._pending_auto_injects.get(session_id, 0) + 1
            )

    def _consume_auto_inject(self, session_id: str) -> bool:
        with self._auto_inject_lock:
            cnt = self._pending_auto_injects.get(session_id, 0)
            if cnt > 0:
                if cnt == 1:
                    self._pending_auto_injects.pop(session_id, None)
                else:
                    self._pending_auto_injects[session_id] = cnt - 1
                return True
            return False

    def _inject_line(self, session: AgentSession, payload_line: str) -> None:
        self._mark_auto_inject(session.session_id)
        if self.inject_delay <= 0:
            try:
                self.sessions.submit_line(session.session_id, payload_line, enter_delay=0.05)
            except Exception:
                self._consume_auto_inject(session.session_id)
                raise
            return

        def _delayed() -> None:
            time.sleep(self.inject_delay)
            if (session.compute_live_status() != "exited"
                    and self.sessions.get_session_for_spec(session.spec_slug) is session):
                try:
                    self.sessions.submit_line(session.session_id, payload_line)
                except Exception:
                    self._consume_auto_inject(session.session_id)
            else:
                self._consume_auto_inject(session.session_id)

        threading.Thread(
            target=_delayed, name=f"spechub-wf-{session.session_id[:8]}", daemon=True
        ).start()

    def _find_next_phase_id(self, doc: dict[str, Any], current_wf: str) -> str:
        """Return the next uncompleted phase id after `current_wf`, or '' if none remains."""
        phases = doc.get("phases") or []
        if not phases or not current_wf:
            return ""
        cur_upper = current_wf.strip().upper()
        cur_idx = -1
        for idx, ph in enumerate(phases):
            if str(ph.get("id") or "").strip().upper() == cur_upper:
                cur_idx = idx
                break
        if cur_idx < 0:
            return ""
        for ph in phases[cur_idx + 1 :]:
            pid = str(ph.get("id") or "").strip().upper()
            if pid and not ph.get("completed"):
                return pid
        return ""

    def _build_phase_dispatch_line(self, slug: str, phase_id: str) -> str:
        try:
            spec = self.service.show_spec(slug, include_content=False)
            file_path = spec.get("file_path") or ""
        except Exception:
            file_path = ""
        return build_phase_dispatch_line(slug, phase_id, file_path=file_path)

    def _execute_effects(
        self,
        session: AgentSession | None,
        effects: list[WorkflowEffect],
    ) -> None:
        if not effects:
            return
        for eff in effects:
            if eff.effect_type == "promote_lesson":
                slug = str(eff.payload.get("slug") or "")
                target_status = str(eff.payload.get("status") or "saved")
                if slug:
                    try:
                        self.service.set_status(slug, target_status, no_hooks=True)
                    except Exception:
                        pass
            elif eff.effect_type == "inject_review":
                kickstart = str(eff.payload.get("kickstart") or "")
                if session is not None and kickstart and session.compute_live_status() != "exited":
                    self._inject_line(session, kickstart)
            elif eff.effect_type == "advance_phase":
                slug = str(eff.payload.get("slug") or "")
                phase_id = str(eff.payload.get("phase_id") or "").strip().upper()
                if (
                    session is not None
                    and slug
                    and phase_id
                    and session.compute_live_status() != "exited"
                ):
                    self._inject_line(session, self._build_phase_dispatch_line(slug, phase_id))
            elif eff.effect_type == "notify_ui" and session is not None:
                session.publish(
                    {
                        "type": "review",
                        "status": eff.payload.get("status"),
                        "domain": eff.payload.get("domain"),
                        "wf": eff.payload.get("wf"),
                        "round": eff.payload.get("round"),
                        "max_rounds": eff.payload.get("max_rounds"),
                        "message": eff.payload.get("message") or "",
                        "gate_reason": eff.payload.get("gate_reason") or "",
                        "next_cmd": eff.payload.get("next_cmd") or "",
                    }
                )

    def dispatch_event(
        self,
        slug: str,
        event: WorkflowEvent,
        *,
        kind: str = "spec",
        status: str = "draft",
        session: AgentSession | None = None,
    ) -> tuple[WorkflowState, list[WorkflowEffect]]:
        state, effects = self.workflow.dispatch(
            slug, event, kind=kind, status=status
        )
        target_session = session or self.sessions.get_session_for_spec(slug)
        self._execute_effects(target_session, effects)
        return state, effects

    def handle_user_prompt(
        self,
        session: AgentSession,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Re-arm an escalated/max_rounds/interrupted workflow when the human sends a new prompt."""
        if session.is_side_tab or not session.spec_slug or session.mode == "reviewer":
            return {"action": "ignored", "reason": "not_main_spec_session"}
        if self._consume_auto_inject(session.session_id):
            return {"action": "ignored", "reason": "auto_injected_prompt"}

        slug = session.spec_slug
        try:
            doc = self.service.show_spec(slug, include_content=False)
        except KeyError:
            return {"action": "ignored", "reason": "spec_not_found"}

        kind = str(doc.get("kind") or "spec")
        status = str(doc.get("status") or "draft")
        if session.mode == "create" and status != "draft":
            return {"action": "ignored", "reason": "draft_closed"}
        state, effects = self.dispatch_event(
            slug,
            WorkflowEvent("HumanPromptSubmitted", {}),
            kind=kind,
            status=status,
            session=session,
        )
        return {
            "action": "rearmed" if effects else "noop",
            "wf": state.wf,
            "task": state.task,
            "round": state.review_round,
            "version": state.version,
        }

    def handle_session_stop(
        self,
        session: AgentSession,
        tail: AgentTurn,
    ) -> dict[str, Any]:
        """Translate a main-session completion into a domain `AgentTurnFinished` event."""
        if session.is_side_tab or not session.spec_slug or session.mode == "reviewer":
            return {"action": "ignored", "reason": "not_main_spec_session"}
        if session.has_active_subagents:
            return {"action": "ignored", "reason": "subagent_active"}

        slug = session.spec_slug
        try:
            doc = self.service.show_spec(slug, include_content=False)
        except KeyError:
            return {"action": "ignored", "reason": "spec_not_found"}

        verdict, next_cmd = parse_terminal_task_outcome(tail.last_assistant_text)

        kind = str(doc.get("kind") or "spec")
        status = str(doc.get("status") or "draft")
        if session.mode == "create" and status != "draft":
            return {"action": "ignored", "reason": "draft_closed"}
        cur_state = self.workflow.get_state(slug, kind=kind, status=status)
        # Older implementation prompts predate the explicit pending marker.
        # Only accept a standalone refusal, never suppress a delivery with details.
        if (cur_state.task == "exec" and kind == "spec" and status == "in_progress"
                and not verdict and tail.last_assistant_text.strip().rstrip("。.!！") in {
                    "无法开工", "尚未开工", "受草稿限制，无法开工", "当前为草稿阶段，无法开工",
                }):
            verdict = "pending"
        # Replayed completion can now carry a final message ID for the same prompt.
        if tail.prompt_id and tail.prompt_id == cur_state.last_turn_id:
            return {"action": "ignored", "reason": "duplicate_turn"}
        next_phase_id = (
            self._find_next_phase_id(doc, cur_state.wf)
            if (kind == "spec" and status == "in_progress")
            else ""
        )

        state, effects = self.dispatch_event(
            slug,
            WorkflowEvent(
                "AgentTurnFinished",
                {
                    "turn_id": tail.turn_id,
                    "verdict": verdict or "",
                    "next_cmd": next_cmd,
                    "next_phase_id": next_phase_id,
                    "interrupted": tail.user_interrupted,
                    "mutated": tail.mutated_in_turn,
                },
            ),
            kind=kind,
            status=status,
            session=session,
        )
        injected = any(e.effect_type in ("inject_review", "advance_phase") for e in effects)
        return {
            "action": "injected" if injected else "stopped",
            "wf": state.wf,
            "task": state.task,
            "round": state.review_round,
            "version": state.version,
        }
