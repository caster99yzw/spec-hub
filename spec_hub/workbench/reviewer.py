"""Thin workbench adapter translating Claude CLI Hooks & UI triggers into WorkflowStore events.

All workflow state transitions and round budgets live exclusively in
`spec_hub.workflow` (`WorkflowStore` + pure `reduce_workflow`). This module only:
1. Reads `.jsonl` transcript tails to extract `(turn_id, verdict, interrupted)`.
2. Translates Claude `Stop` hooks (excluding active subagents & side/reviewer tabs)
   into domain `WorkflowEvent("AgentTurnFinished", ...)`.
3. Executes declarative `WorkflowEffect` outputs (`inject_review`, `notify_ui`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spec_hub.specs import SpecService
from spec_hub.workbench.distiller import locate_claude_transcript
from spec_hub.workbench.sessions import ClaudeSession, SessionManager
from spec_hub.workflow import WorkflowEffect, WorkflowEvent, WorkflowState, WorkflowStore

TASK_PASSED_MARKER = "[TASK:passed]"
TASK_REVIEW_MARKER = "[TASK:review]"
TASK_ESCALATED_MARKER = "[TASK:escalated]"
NEXT_CMD_PREFIX = "[NEXT_CMD]"
USER_INTERRUPT_MARKER = "[Request interrupted by user"

# Strict whole-line match on the terminal protocol lines only (never match inline mentions in prose).
_TASK_LINE_RE = re.compile(r"^`?\[TASK:(passed|review|escalated)\]`?$", re.IGNORECASE)
_NEXT_CMD_LINE_RE = re.compile(r"^`?\[NEXT_CMD\](?:\s*:\s*|\s+)(.+?)`?$", re.IGNORECASE)
_MUTATING_TOOLS = frozenset({"edit", "write", "notebookedit", "multiedit"})


@dataclass(frozen=True)
class TranscriptTail:
    last_assistant_text: str = ""
    last_user_text: str = ""
    user_interrupted: bool = False
    verdict: str | None = None  # "passed" | "review" | "escalated" | None
    next_cmd: str = ""
    mutated_in_turn: bool = False
    turn_id: str = ""


def parse_terminal_task_outcome(text: str) -> tuple[str | None, str]:
    """Extract `(verdict, next_cmd)` strictly from the trailing non-empty lines.

    Accepted terminal formats:
    1) Single last non-empty line: `[TASK:passed|review|escalated]`
    2) Two trailing non-empty lines:
         `[TASK:review]`
         `[NEXT_CMD] <next step instruction>`
    """
    if not text:
        return None, ""
    non_empty = [line.strip() for line in text.splitlines() if line.strip()]
    if not non_empty:
        return None, ""

    last_line = non_empty[-1]
    m_task = _TASK_LINE_RE.match(last_line)
    if m_task:
        return m_task.group(1).lower(), ""

    m_cmd = _NEXT_CMD_LINE_RE.match(last_line)
    if m_cmd and len(non_empty) >= 2:
        prev_task = _TASK_LINE_RE.match(non_empty[-2])
        if prev_task:
            return prev_task.group(1).lower(), m_cmd.group(1).strip()

    return None, ""


def parse_terminal_task_verdict(text: str) -> str | None:
    """Extract verdict strictly from the trailing protocol line(s)."""
    verdict, _ = parse_terminal_task_outcome(text)
    return verdict


def _has_mutating_tool_use(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            name = str(block.get("name") or "").strip().lower()
            if name in _MUTATING_TOOLS:
                return True
    return False


def _is_plain_user_prompt(content: Any) -> bool:
    """True when a user record is a real prompt (not solely `tool_result` blocks)."""
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    return any(
        isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
        for b in content
    )


def _is_user_interrupt_content(content: Any) -> bool:
    """True only when a user message itself contains a Claude Code interrupt sentinel.

    Never inspect normal `tool_result` bodies (e.g. reading `reviewer.py` or a
    source transcript that mentions `[Request interrupted by user]`), otherwise
    any session reading source code or transcripts falsely trips `interrupted`.
    """
    if isinstance(content, str):
        return content.strip().startswith(USER_INTERRUPT_MARKER)
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = str(block.get("text") or "").strip()
            if txt.startswith(USER_INTERRUPT_MARKER):
                return True
        elif btype == "tool_result" and block.get("is_error"):
            raw = block.get("content")
            if isinstance(raw, str) and raw.strip().startswith(USER_INTERRUPT_MARKER):
                return True
            if isinstance(raw, list):
                for sub in raw:
                    if isinstance(sub, dict) and str(sub.get("text") or "").strip().startswith(USER_INTERRUPT_MARKER):
                        return True
    return False


def _extract_plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            txt = str(block.get("text") or "").strip()
            if txt:
                parts.append(txt)
    return "\n".join(parts).strip()


def inspect_transcript_tail(
    transcript_path: str | Path | None,
    *,
    fallback_assistant_text: str = "",
) -> TranscriptTail:
    """Inspect the tail of a Claude `.jsonl` transcript for markers, interrupts & turn id."""
    last_assistant = ""
    last_user = ""
    user_interrupted = False
    mutated_in_turn = False
    turn_id = ""

    path = Path(transcript_path) if transcript_path else None
    if path and path.is_file():
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > 262_144:
                    fh.seek(size - 262_144)
                    fh.readline()
                raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []

        last_role_seen: str | None = None
        for idx, raw_line in enumerate(raw_lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("isMeta"):
                continue

            rec_type = str(obj.get("type") or "").lower()
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = str(msg.get("role") or rec_type).lower()
            if role not in ("user", "assistant"):
                continue

            raw_content = msg.get("content") if msg else obj.get("content")
            if role == "assistant" and _has_mutating_tool_use(raw_content):
                mutated_in_turn = True

            text = _extract_plain_text(raw_content)
            rec_uuid = str(obj.get("uuid") or obj.get("id") or msg.get("id") or "").strip()

            if role == "user":
                if _is_user_interrupt_content(raw_content):
                    user_interrupted = True
                    last_user = text or USER_INTERRUPT_MARKER
                    last_role_seen = "user"
                    turn_id = rec_uuid or f"u:{idx}:{hashlib.sha1(last_user.encode('utf-8')).hexdigest()[:10]}"
                    continue
                if not text:
                    continue
                last_user = text
                last_role_seen = "user"
                if _is_plain_user_prompt(raw_content):
                    user_interrupted = False
                    mutated_in_turn = False
            elif role == "assistant" and text:
                last_assistant = text
                last_role_seen = "assistant"
                turn_id = rec_uuid or f"a:{idx}:{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}"

        if last_role_seen == "assistant" and last_assistant.strip().startswith(USER_INTERRUPT_MARKER):
            user_interrupted = True

    if not last_assistant and fallback_assistant_text:
        last_assistant = fallback_assistant_text.strip()
        if last_assistant.startswith(USER_INTERRUPT_MARKER):
            user_interrupted = True
        if not turn_id:
            turn_id = f"fb:{hashlib.sha1(last_assistant.encode('utf-8')).hexdigest()[:12]}"

    verdict, next_cmd = parse_terminal_task_outcome(last_assistant) if last_assistant else (None, "")

    return TranscriptTail(
        last_assistant_text=last_assistant,
        last_user_text=last_user,
        user_interrupted=user_interrupted,
        verdict=verdict,
        next_cmd=next_cmd,
        mutated_in_turn=mutated_in_turn,
        turn_id=turn_id,
    )


class WorkflowAdapter:
    """Bridges SessionManager hooks & workbench actions to the single WorkflowStore."""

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

    def _inject_line(self, session: ClaudeSession, payload_line: str) -> None:
        if self.inject_delay <= 0:
            self.sessions.submit_line(session.session_id, payload_line, enter_delay=0.05)
            return

        def _delayed() -> None:
            time.sleep(self.inject_delay)
            if session.compute_live_status() != "exited":
                try:
                    self.sessions.submit_line(session.session_id, payload_line)
                except Exception:
                    pass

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
        return (
            f"请开始实现 {slug} 的 {phase_id} 阶段"
            f"（Spec 路径：{file_path}），完成后用 spechub todo check 更新进度；"
            f"不要自动执行 git commit 或 git push，等人工 review 后再由用户发起提交。\r"
        )

    def _execute_effects(
        self,
        session: ClaudeSession | None,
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
                if session is not None and slug and phase_id and session.compute_live_status() != "exited":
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
        session: ClaudeSession | None = None,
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
        command: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a draft LESSON card ('提炼中') and launch a visible Claude session to distill it.

        Once the visible session finishes distilling (Stop hook -> `AgentTurnFinished`),
        `WorkflowStore` automatically transitions `exec -> review(1/1)` and injects
        the 1-round Lesson Review; on `[TASK:passed]`, the lesson is automatically promoted
        from `draft` ('提炼中') to `saved` ('教训').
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
        kickstart = (
            f"请从源会话 `{claude_session_id}`（transcript：`{transcript_path}`）与源 Spec `{spec['code']}`（`{spec['file_path']}`）"
            f"中提炼可复用的工程教训与红线，直接精炼写入 `{lesson['file_path']}`（保留编号/项目元信息，严禁复述 Spec 原文，"
            f"只保留真实摩擦/纠偏/返工踩坑，最多 1~3 条红线与教训）。"
            f"若源会话为顺风局无真实教训，请清空红线并在末尾单独一行输出 `[TASK:escalated]` 提示人工归档；"
            f"若提炼完成，请直接结束本轮回复，系统将自动进入 1 轮 Lesson Review。\r"
        )
        sess = self.sessions.start_session(
            project_id=lesson["project_id"],
            project_name=lesson["project"],
            cwd=lesson["project_root_path"],
            mode="create",
            spec_id=lesson["id"],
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

    def handle_session_stop(
        self,
        session: ClaudeSession,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Translate a main-session Claude `Stop` hook into a domain `AgentTurnFinished` event."""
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
