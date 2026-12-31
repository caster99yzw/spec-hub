"""Workflow automation engine: bridges Claude CLI Hooks & UI triggers to WorkflowStore.

All workflow state transitions and round budgets live exclusively in
`spec_hub.workflow.reducer` (`reduce_workflow`) and `spec_hub.workflow.store`
(`WorkflowStore`). This engine is the single orchestrator that:
1. Translates Claude `Stop` hooks (excluding active subagents & side/reviewer tabs)
   into domain `WorkflowEvent("AgentTurnFinished", ...)`.
2. Translates human `UserPromptSubmit` hooks on main sessions into
   `WorkflowEvent("HumanPromptSubmitted", ...)` so escalated/max_rounds/interrupted
   workflows naturally re-arm once the human replies in the terminal.
3. Launches visible Lesson distillation cards & sessions.
4. Executes declarative `WorkflowEffect` outputs (`inject_review`, `advance_phase`,
   `promote_lesson`, `notify_ui`).
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from spec_hub.specs import SpecService
from spec_hub.workflow.prompts import (
    build_lesson_distill_kickstart_line,
    build_phase_dispatch_line,
)
from spec_hub.workflow.reducer import WorkflowEffect, WorkflowEvent, WorkflowState
from spec_hub.workflow.store import WorkflowStore
from spec_hub.workflow.transcript import (
    TranscriptTail, inspect_transcript_tail, locate_claude_transcript, parse_terminal_task_outcome,
)

if TYPE_CHECKING:
    from spec_hub.workbench.sessions import AgentSession, SessionManager


class WorkflowEngine:
    """Single automation orchestrator bridging SessionManager hooks & UI actions to WorkflowStore."""

    def __init__(
        self,
        service: SpecService,
        sessions: SessionManager,
        workflow: WorkflowStore,
        *,
        inject_delay: float = 0.25,
    ) -> None:
        self.service = service
        self.sessions = sessions
        self.workflow = workflow
        self.inject_delay = max(0.0, float(inject_delay))
        # Tracks automated injections per session so the immediate UserPromptSubmit
        # fired by our own `submit_line` is never mistaken for a human intervention.
        self._auto_inject_lock = threading.Lock()
        self._pending_auto_injects: dict[str, int] = {}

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
            if session.compute_live_status() != "exited":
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
                session._broadcast(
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

    def start_visible_lesson_distill(
        self,
        *,
        spec: dict[str, Any],
        claude_session_id: str,
        transcript_path: str,
        extra_transcript_paths: list[str] | None = None,
        command: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a draft LESSON card ('提炼中') and launch a visible agent session to distill it.

        Once the visible session finishes distilling (Stop hook -> `AgentTurnFinished`),
        `WorkflowStore` automatically transitions `exec -> review(1/2)` and injects
        Lesson Review; on `[TASK:passed]` (zero-edit verification), the lesson is
        automatically promoted from `draft` ('提炼中') to `saved` ('教训').
        """
        if not self.sessions.server_base_url:
            return None

        lesson = self.service.create_lesson(
            project_name=spec["project"],
            title=f"提炼自 {spec['code']}：{spec['title']}"[:60],
            status="draft",
            source_spec_slug=spec["slug"],
            source_session_id=claude_session_id,
            trigger_scene="（正在从源会话对话记录中自动提炼…）",
            redlines="- （提炼中…）",
            pitfalls="- （提炼中…）",
        )
        slug = lesson["slug"]
        self.workflow.dispatch(
            slug,
            WorkflowEvent("LessonDistillStarted", {}),
            kind="lesson",
            status="draft",
        )
        kickstart = build_lesson_distill_kickstart_line(
            claude_session_id=claude_session_id,
            transcript_path=transcript_path,
            spec_code=spec["code"],
            spec_file_path=spec["file_path"],
            lesson_file_path=lesson["file_path"],
            extra_transcript_paths=extra_transcript_paths,
        )
        sess = self.sessions.start_session(
            project_id=lesson["project_id"],
            project_name=lesson["project"],
            cwd=lesson["project_root_path"],
            mode="create",
            spec_id=lesson["id"],
            role="lesson",
            spec_slug=slug,
            command=command,
            initial_input=kickstart,
            reuse_existing=False,
            hook_base_url=self.sessions.server_base_url,
        )
        return {
            "lesson": lesson,
            "session": sess.to_summary(),
        }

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
        payload: dict[str, Any],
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

        tpath: Path | None = None
        raw_tp = str(payload.get("transcript_path") or session.transcript_path or "").strip()
        if raw_tp and os.path.isfile(raw_tp):
            tpath = Path(raw_tp)
        elif session.claude_session_id:
            tpath = locate_claude_transcript(
                session.claude_session_id,
                transcript_path=raw_tp or None,
                cwd=session.cwd,
            )

        fallback_msg = str(payload.get("last_assistant_message") or "")
        if getattr(session, "thread_id", None):
            verdict, next_cmd = parse_terminal_task_outcome(fallback_msg)
            tail = TranscriptTail(
                turn_id=payload["turn_id"], last_assistant_text=fallback_msg,
                verdict=verdict, next_cmd=next_cmd,
                mutated_in_turn=bool(payload.get("mutated")),
                user_interrupted=bool(payload.get("interrupted")),
            )
        else:
            tail = inspect_transcript_tail(tpath, fallback_assistant_text=fallback_msg)

        kind = str(doc.get("kind") or "spec")
        status = str(doc.get("status") or "draft")
        cur_state = self.workflow.get_state(slug, kind=kind, status=status)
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
                    "verdict": tail.verdict or "",
                    "next_cmd": tail.next_cmd,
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
