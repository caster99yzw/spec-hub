"""Flat, replayable workflow state machine unified across Spec and Lesson.

Every asset (Spec or Lesson) shares the exact same orthogonal current-state shape:
- `kind`:   "spec" | "lesson"                         (immutable asset type)
- `status`: "draft" | "saved" | "in_progress" | "archived" (macro lifecycle)
- `wf`:     "S1" | "P1".."Pn" | "L1" | ""             (current workflow stage)
- `task`:   "pending" | "exec" | "review" | "passed" | "escalated" | "max_rounds" | "interrupted"

Historical transitions are recorded in `workflow_events`; the current snapshot
never duplicates historical per-stage maps.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from spec_hub.core.workflow_prompts import (
    DEFAULT_MAX_ROUNDS,
    LESSON_WF_ID,
    RECHECK_PREFIX,
    SPEC_WF_ID,
    build_review_kickstart_line,
)

TERMINAL_TASKS: frozenset[str] = frozenset(
    {"passed", "escalated", "max_rounds", "interrupted"}
)

REARMABLE_TERMINAL_TASKS: frozenset[str] = frozenset(
    {"escalated", "max_rounds", "interrupted"}
)

MAX_NEXT_CMD_CHARS = 600

# Deterministic L2 redline gate rules for `[NEXT_CMD]` (checked before auto-injection).
_L2_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("禁止自动执行 git commit / git push", re.compile(r"\bgit\s+(?:commit|push)\b", re.IGNORECASE)),
    ("禁止自动修改 assets/preferences 偏好文件", re.compile(r"(?:assets|reviews)[\\/]+preferences", re.IGNORECASE)),
    ("禁止自动执行破坏性 git reset / clean / checkout --", re.compile(r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--)\b", re.IGNORECASE)),
    ("禁止自动删除或修改全局/其他资产目录", re.compile(r"\b(?:rm\s+-rf|Remove-Item\s+.*-Recurse)\b", re.IGNORECASE)),
    ("禁止擅自执行定稿/归档/状态变更 CLI", re.compile(r"\bspechub\s+(?:save|archive|status|delete)\b", re.IGNORECASE)),
)


def validate_next_command(command: str, *, domain: str) -> tuple[bool, str, str]:
    """Deterministic L2 safety gate for Review-emitted `[NEXT_CMD]`.

    Returns `(allowed, sanitized_command, block_reason)`.
    Empty command is allowed (caller falls back to default review kickstart).
    """
    cleaned = re.sub(r"[\r\n]+", " ", (command or "")).strip()
    if not cleaned:
        return True, "", ""
    if len(cleaned) > MAX_NEXT_CMD_CHARS:
        cleaned = cleaned[:MAX_NEXT_CMD_CHARS].rstrip()
    for reason, pat in _L2_FORBIDDEN_PATTERNS:
        if pat.search(cleaned):
            return False, cleaned, f"L2 门禁拦截（{reason}）"
    if domain == "coding" and re.search(r"(?:推进|进入|开始|执行)\s*(?:下一个|下阶段)\s*Phase", cleaned, re.IGNORECASE):
        return False, cleaned, "L2 门禁拦截（禁止自动推进到下一个 Phase）"
    return True, cleaned, ""


def _domain_for(kind: str, status: str) -> str | None:
    if kind == "lesson":
        return "lesson" if status != "archived" else None
    if status == "draft":
        return "spec"
    if status == "in_progress":
        return "coding"
    return None


@dataclass(frozen=True)
class WorkflowState:
    """Flat, authoritative current workflow snapshot for a single Spec or Lesson."""

    slug: str
    kind: str = "spec"  # "spec" | "lesson"
    status: str = "draft"  # draft | saved | in_progress | done | archived
    wf: str = ""  # "S1" | "P1" | "P2" | "L1" | ""
    task: str = "pending"  # pending | exec | review | passed | escalated | max_rounds | interrupted
    review_round: int = 0
    max_rounds: int = 0
    last_turn_id: str = ""
    last_verdict: str = ""
    last_message: str = ""
    last_next_cmd: str = ""
    gate_reason: str = ""
    version: int = 0
    review_cycle: int | None = None
    review_dirty: bool = False
    review_start: str = ""
    resume_action: str = ""
    checkpoint: str = ""
    checks: list[dict] = field(default_factory=list)
    progress: str = ""
    scheduled: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "kind": self.kind,
            "status": self.status,
            "wf": self.wf,
            "task": self.task,
            "review_round": self.review_round,
            "max_rounds": self.max_rounds,
            "last_turn_id": self.last_turn_id,
            "last_verdict": self.last_verdict,
            "last_message": self.last_message,
            "last_next_cmd": self.last_next_cmd,
            "gate_reason": self.gate_reason,
            "version": self.version,
            "review_cycle": self.review_cycle,
            "review_dirty": self.review_dirty,
            "review_start": self.review_start,
            "resume_action": self.resume_action,
            "checkpoint": self.checkpoint,
            "checks": self.checks,
            "progress": self.progress,
            "scheduled": self.scheduled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowState:
        kind = str(data.get("kind") or "spec").lower()
        status = str(data.get("status") or data.get("lifecycle") or "draft").lower()
        version = int(data.get("version") or 0)
        number = int(data.get("review_round") or 0)
        cycle = data.get("review_cycle")
        if cycle is None and number and version and data.get("task") in {"review", "max_rounds", "interrupted"}:
            # Older snapshots spent one extra event on stopping after the last active round.
            cycle = version - number - int(data["task"] != "review")
        action = data.get("resume_action")
        if not action and data.get("task") == "max_rounds":
            command = data.get("last_next_cmd") or ""
            action = "repair" if command and not command.startswith(RECHECK_PREFIX) else "recheck"
        return cls(
            slug=str(data.get("slug") or ""),
            kind=kind,
            status=status,
            wf=str(data.get("wf") or ""),
            task=str(data.get("task") or "pending"),
            review_round=number,
            max_rounds=int(data.get("max_rounds") or 0),
            last_turn_id=str(data.get("last_turn_id") or ""),
            last_verdict=str(data.get("last_verdict") or ""),
            last_message=str(data.get("last_message") or ""),
            last_next_cmd=str(data.get("last_next_cmd") or ""),
            gate_reason=str(data.get("gate_reason") or ""),
            version=version,
            review_cycle=cycle,
            review_dirty=bool(data.get("review_dirty")),
            review_start=str(data.get("review_start") or ""),
            resume_action=str(action or ""),
            checkpoint=str(data.get("checkpoint") or ""),
            checks=data.get("checks") or [], progress=data.get("progress") or "",
            scheduled=data.get("scheduled") or {},
        )


@dataclass(frozen=True)
class WorkflowEvent:
    """Pure domain event dispatched to the WorkflowStore."""

    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"event_type": self.event_type, "payload": dict(self.payload)}


@dataclass(frozen=True)
class WorkflowEffect:
    """Declarative side-effect emitted by the pure reducer for an external executor."""

    effect_type: str  # "inject_review" | "advance_phase" | "promote_lesson" | "notify_ui"
    payload: dict[str, Any] = field(default_factory=dict)


def initial_workflow_state(
    slug: str,
    *,
    kind: str = "spec",
    status: str = "draft",
) -> WorkflowState:
    k = (kind or "spec").lower()
    st = (status or "draft").lower()
    if k == "lesson" and st != "archived":
        wf = LESSON_WF_ID
        task = "exec" if st in ("draft", "in_progress") else "passed"
        max_r = DEFAULT_MAX_ROUNDS["lesson"]
    elif k == "spec" and st == "draft":
        wf = SPEC_WF_ID
        task = "exec"
        max_r = DEFAULT_MAX_ROUNDS["spec"]
    else:
        wf = ""
        task = "pending"
        max_r = DEFAULT_MAX_ROUNDS["coding"] if st == "in_progress" else 0
    return WorkflowState(
        slug=slug,
        kind=k,
        status=st,
        wf=wf,
        task=task,
        review_round=0,
        max_rounds=max_r,
        version=0,
    )


def merge_checks(existing, updates):
    results = {(item["phase"], item["name"]): item for item in existing}
    for item in updates:
        key = item["phase"], item["name"]
        previous = results.get(key)
        if previous:
            if previous["required"] and item["status"] == "不适用" and not previous.get("waived"):
                continue
            # Only a user decision can remove a previously recorded requirement.
            item = {**previous, **item, "required": previous["required"] or item["required"]}
        results[key] = item
    return list(results.values())


def gaps(checks):
    return [c for c in checks if c["required"] and not c.get("waived")
            and c["status"] in ("未验证", "失败")]


def reduce_workflow(
    state: WorkflowState,
    event: WorkflowEvent,
) -> tuple[WorkflowState, list[WorkflowEffect]]:
    """Pure reducer: `(WorkflowState, WorkflowEvent) -> (next_WorkflowState, list[WorkflowEffect])`."""
    et = event.event_type
    p = event.payload or {}

    if et in {"SpecDraftStarted", "LessonDistillStarted", "PhaseDispatched"}:
        state = replace(state, review_cycle=None, review_dirty=False, review_start="", resume_action="", checkpoint="", scheduled={})

    if et == "SpecDraftStarted":
        max_r = int(p.get("max_rounds") or DEFAULT_MAX_ROUNDS["spec"])
        return (
            replace(
                state,
                kind="spec",
                status="draft",
                wf=SPEC_WF_ID,
                task="exec",
                review_round=0,
                max_rounds=max_r,
                last_turn_id="",
                last_verdict="",
                last_message="草稿起草中",
                last_next_cmd="",
                gate_reason="",
                version=state.version + 1,
            ),
            [],
        )

    if et == "LessonDistillStarted":
        max_r = 0 if p.get("self_check") else int(p.get("max_rounds") or DEFAULT_MAX_ROUNDS["lesson"])
        return (
            replace(
                state,
                kind="lesson",
                status="draft",
                wf=LESSON_WF_ID,
                task="exec",
                review_round=0,
                max_rounds=max_r,
                last_turn_id="",
                last_verdict="",
                last_message="教训提炼中",
                last_next_cmd="",
                gate_reason="",
                version=state.version + 1,
            ),
            [],
        )

    if et == "PhaseDispatched":
        phase_id = str(p.get("phase_id") or "").strip().upper()
        if not phase_id:
            return state, []
        max_r = int(p.get("max_rounds") or DEFAULT_MAX_ROUNDS["coding"])
        return (
            replace(
                state,
                status="in_progress",
                wf=phase_id,
                task="exec",
                review_round=0,
                max_rounds=max_r,
                last_turn_id="",
                last_verdict="",
                last_message=f"{phase_id} 执行中", progress="", scheduled={},
                last_next_cmd="",
                gate_reason="",
                version=state.version + 1,
            ),
            [],
        )

    if et == "LifecycleChanged":
        new_status = str(p.get("status") or p.get("lifecycle") or "").strip().lower()
        if not new_status or new_status == state.status:
            return state, []
        state = replace(state, review_cycle=None, review_dirty=False, review_start="", resume_action="", checkpoint="", scheduled={})
        if new_status == "draft" and state.kind == "spec":
            return (
                replace(
                    state,
                    status="draft",
                    wf=SPEC_WF_ID,
                    task="exec",
                    review_round=0,
                    max_rounds=DEFAULT_MAX_ROUNDS["spec"],
                    last_turn_id="",
                    last_verdict="",
                    last_message="草稿起草中",
                    last_next_cmd="",
                    gate_reason="",
                    version=state.version + 1,
                ),
                [],
            )
        if new_status == "in_progress":
            # Moving from draft/saved into coding clears stale draft-stage gate state.
            reset_stale = state.kind == "spec" and (state.wf in ("", SPEC_WF_ID))
            return (
                replace(
                    state,
                    status="in_progress",
                    wf="" if reset_stale else state.wf,
                    task="pending" if reset_stale else state.task,
                    review_round=0 if reset_stale else state.review_round,
                    max_rounds=DEFAULT_MAX_ROUNDS["coding"] if reset_stale else state.max_rounds,
                    last_verdict="" if reset_stale else state.last_verdict,
                    last_message="" if reset_stale else state.last_message,
                    last_next_cmd="" if reset_stale else state.last_next_cmd,
                    gate_reason="" if reset_stale else state.gate_reason,
                    version=state.version + 1,
                ),
                [],
            )
        return (
            replace(
                state,
                status=new_status,
                wf="" if state.kind == "spec" else state.wf,
                task="passed" if (state.kind == "lesson" and new_status == "saved") else "pending",
                review_round=0,
                last_verdict="" if state.kind == "spec" else state.last_verdict,
                last_message="" if state.kind == "spec" else state.last_message,
                last_next_cmd="",
                gate_reason="",
                version=state.version + 1,
            ),
            [],
        )

    if et == "PhaseScheduled":
        if state.status != "in_progress" or state.task not in {"exec", "review"}:
            return state, []
        plan = p.get("plan") or {}
        message = f"{state.wf} 通过后将执行 {plan['phase']}" if plan else "已撤回下一阶段安排"
        return replace(state, scheduled=plan, last_message=message, version=state.version + 1), []

    if et == "CheckDecision":
        if state.task != "interrupted" or p.get("choice") not in {"wait", "waive"}:
            return state, []
        item = next((c for c in gaps(state.checks)
                     if c["phase"] == state.wf and c["name"] == p["name"]), None)
        if not item or (p["choice"] == "wait" and item.get("waiting")):
            return state, []
        waive = p["choice"] == "waive"
        checks = [dict(c, waived=waive, waiting=not waive) if c is item else c for c in state.checks]
        reason = "仍需补验：" + "、".join(c["name"] for c in gaps(checks)) if gaps(checks) else "范围已调整，请按新要求复核"
        return replace(state, checks=checks, gate_reason=reason, last_message=reason,
                       version=state.version + 1), []

    if et == "AdvanceCancelled":
        if state.task != "exec" or state.wf != p["phase_id"] or state.last_verdict != "passed":
            return state, []
        reason = "下一阶段未派发，请核对目标和主会话后手动启动"
        return replace(state, wf=p["from_phase"], task="passed", scheduled={},
                       review_round=p["from_round"], max_rounds=p["from_limit"],
                       gate_reason=reason, last_message=reason, version=state.version + 1), []

    if et == "DispatchUncertain":
        if state.task != "exec":
            return state, []
        reason = "送达未知，请先核对主会话，确认未执行后再重试"
        return replace(state, scheduled={}, last_message=reason, gate_reason=reason,
                       last_verdict="uncertain", version=state.version + 1), []

    if et == "WorkflowPaused":
        if state.task not in {"exec", "review"} or not state.wf:
            return state, []
        reason = str(p.get("reason") or "已暂停，外部操作结果待核对")
        return replace(state, task="interrupted", resume_action="verify" if p.get("uncertain") else "resume", scheduled={},
                       checkpoint=p.get("checkpoint", ""), gate_reason=reason,
                       last_message=reason, version=state.version + 1), []

    if et == "PauseCheckpointRecorded":
        if state.task != "interrupted" or not p.get("checkpoint"):
            return state, []
        return replace(state, checkpoint=p["checkpoint"], version=state.version + 1), []

    if et == "WorkflowResumed":
        action = p.get("action")
        if state.task == "escalated":
            if action != "repair":
                return state, []
            return reduce_workflow(state, WorkflowEvent("HumanPromptSubmitted"))
        if state.task not in REARMABLE_TERMINAL_TASKS or action != (state.resume_action or "resume"):
            return state, []
        domain = _domain_for(state.kind, state.status)
        if not domain or not state.wf:
            return state, []
        number, limit, cycle = state.review_round, state.max_rounds, state.review_cycle
        if state.task == "max_rounds":
            if action == "recheck":
                number = limit = state.review_round + 1
            elif action == "repair":
                number, limit, cycle = 1, DEFAULT_MAX_ROUNDS[domain], state.version
            else:
                return state, []
        return replace(state, task="review" if number else "exec", review_round=number,
                       review_cycle=cycle, max_rounds=limit, last_verdict="", gate_reason=p.get("notice", ""),
                       last_message=f"{state.wf} 已接续，先核对已有结果", resume_action="",
                       review_start=state.review_start if action in {"resume", "verify"} else p.get("review_start", ""),
                       checkpoint="", review_dirty=state.review_dirty and action in {"resume", "verify"},
                       version=state.version + 1), []

    if et == "HumanPromptSubmitted":
        domain = _domain_for(state.kind, state.status)
        if domain is None or state.task not in REARMABLE_TERMINAL_TASKS:
            return state, []
        max_r = DEFAULT_MAX_ROUNDS[domain]
        wf_id = state.wf or (
            SPEC_WF_ID if domain == "spec" else (LESSON_WF_ID if domain == "lesson" else "")
        )
        if not wf_id:
            return state, []
        msg = f"{wf_id} 人工介入，已恢复自动流转"
        nxt = replace(
            state,
            wf=wf_id,
            task="exec",
            review_round=0,
            review_cycle=None, review_dirty=False, review_start="", resume_action="", checkpoint="", scheduled={},
            max_rounds=max_r,
            last_verdict="",
            last_message=msg,
            last_next_cmd="",
            gate_reason="",
            version=state.version + 1,
        )
        return nxt, [
            WorkflowEffect(
                "notify_ui",
                {
                    "slug": state.slug,
                    "status": "exec",
                    "domain": domain,
                    "wf": nxt.wf,
                    "round": 0,
                    "max_rounds": max_r,
                    "message": msg,
                    "gate_reason": "",
                },
            )
        ]

    if et == "AgentTurnFinished":
        domain = _domain_for(state.kind, state.status)
        if domain is None:
            return state, []

        # Ensure single-stage assets (Spec draft / Lesson) always have their wf initialized.
        eff_state = state
        if not eff_state.wf:
            if domain == "spec":
                eff_state = replace(
                    eff_state, wf=SPEC_WF_ID, task="exec", max_rounds=DEFAULT_MAX_ROUNDS["spec"]
                )
            elif domain == "lesson":
                eff_state = replace(
                    eff_state, wf=LESSON_WF_ID, task="exec", max_rounds=DEFAULT_MAX_ROUNDS["lesson"]
                )
            else:
                return state, []

        if eff_state.task in TERMINAL_TASKS:
            return state, []

        turn_id = str(p.get("turn_id") or "").strip()
        if turn_id and turn_id == eff_state.last_turn_id:
            return state, []

        verdict = str(p.get("verdict") or "").strip().lower()  # "passed" | "review" | "escalated" | ""
        raw_next_cmd = str(p.get("next_cmd") or "").strip()
        interrupted = bool(p.get("interrupted"))
        mutated = bool(p.get("mutated"))
        max_r = eff_state.max_rounds or DEFAULT_MAX_ROUNDS.get(domain, 3)
        phase_arg = eff_state.wf if domain == "coding" else None
        gate_note = ""

        # Historical events replay the original review protocol.
        if domain == "lesson" and p.get("self_check") and not interrupted:
            if verdict == "passed":
                return replace(eff_state, task="passed", status="saved", last_verdict="passed",
                               last_turn_id=turn_id, last_message="提炼自检通过", gate_reason="",
                               version=state.version + 1), [WorkflowEffect("promote_lesson", {"slug": state.slug})]
            if verdict == "review":
                interrupted = True
                p = dict(p, reason="需在原提炼会话完成来源与增量自检")

        if domain == "coding":
            eff_state = replace(eff_state, checks=merge_checks(eff_state.checks, p.get("checks", [])),
                                progress=p.get("progress") or eff_state.progress)
            missing = gaps(eff_state.checks)
            reason = ""
            if missing and verdict in {"passed", "review", "pending"}:
                reason = "必验尚未通过：" + "、".join(c["name"] for c in missing)
            elif verdict == "passed" and eff_state.task == "review" and p.get("incomplete") and not (mutated or eff_state.review_dirty):
                reason = f"{eff_state.wf} 还有未完成的 TODO，请核对交付结果"
            if reason and not interrupted:
                return replace(eff_state, task="interrupted", resume_action="resume", scheduled={},
                               last_turn_id=turn_id, last_message=reason, gate_reason=reason,
                               review_dirty=eff_state.review_dirty or (mutated and eff_state.task == "review"),
                               checkpoint=p.get("review_start", ""), version=state.version + 1), []

        # Historical events used a save as a delivery signal. New turns require
        # an explicit handoff and preserve the review baseline across questions.
        if p.get("explicit_delivery") and not interrupted and verdict in ("", "pending"):
            if eff_state.task == "review" or (not verdict and mutated) or domain == "lesson":
                return replace(eff_state, last_turn_id=turn_id or eff_state.last_turn_id,
                               review_dirty=eff_state.review_dirty or (mutated and eff_state.task == "review"),
                               version=eff_state.version + 1), []

        # A disconnect alone does not establish who stopped the work.
        if interrupted:
            reason = p.get("reason") or "连接或执行中断，结果待核对"
            msg = f"门禁停机：{reason}，已停止自动 Review"
            nxt = replace(
                eff_state,
                task="interrupted", scheduled={},
                max_rounds=max_r,
                last_turn_id=turn_id or eff_state.last_turn_id,
                last_verdict="interrupted",
                resume_action="resume",
                checkpoint=p.get("checkpoint", ""),
                review_dirty=eff_state.review_dirty or (mutated and eff_state.task == "review"),
                last_message=msg,
                last_next_cmd="",
                gate_reason=reason,
                version=eff_state.version + 1,
            )
            return nxt, [
                WorkflowEffect(
                    "notify_ui",
                    {
                        "slug": state.slug,
                        "status": "interrupted",
                        "domain": domain,
                        "wf": nxt.wf,
                        "round": nxt.review_round,
                        "max_rounds": max_r,
                        "message": msg,
                        "gate_reason": reason,
                    },
                )
            ]

        # 2) Explicit escalation always stops immediately (from exec or review).
        if verdict == "escalated":
            reason = p.get("decision") or "Review 请求人工确认（[TASK:escalated]）"
            msg = f"门禁交还：{reason}"
            nxt = replace(
                eff_state,
                task="escalated", scheduled={},
                max_rounds=max_r,
                last_turn_id=turn_id or eff_state.last_turn_id,
                last_verdict="escalated",
                review_dirty=eff_state.review_dirty or (mutated and eff_state.task == "review"),
                last_message=msg,
                last_next_cmd="",
                gate_reason=reason,
                version=eff_state.version + 1,
            )
            return nxt, [
                WorkflowEffect(
                    "notify_ui",
                    {
                        "slug": state.slug,
                        "status": "escalated",
                        "domain": domain,
                        "wf": nxt.wf,
                        "round": nxt.review_round,
                        "max_rounds": max_r,
                        "message": msg,
                        "gate_reason": reason,
                    },
                )
            ]

        # Only a zero-edit review may pass. At the limit the normal budget gate stops the loop.
        if verdict == "passed" and eff_state.task == "review":
            if mutated or eff_state.review_dirty:
                verdict = "review"
                gate_note = "门禁驳回自判（本轮修改过文件，强制进入下一轮复审）"
            else:
                msg = f"{eff_state.wf} Review 已通过"
                next_status = "saved" if domain == "lesson" else eff_state.status
                nxt = replace(
                    eff_state,
                    status=next_status,
                    task="passed", scheduled={}, progress="",
                    max_rounds=max_r,
                    last_turn_id=turn_id or eff_state.last_turn_id,
                    last_verdict="passed",
                    last_message=msg,
                    last_next_cmd="",
                    gate_reason="",
                    version=eff_state.version + 1,
                )
                effects = [
                    WorkflowEffect(
                        "notify_ui",
                        {
                            "slug": state.slug,
                            "status": "passed",
                            "domain": domain,
                            "wf": nxt.wf,
                            "round": nxt.review_round,
                            "max_rounds": max_r,
                            "message": msg,
                            "gate_reason": "",
                        },
                    )
                ]
                if domain == "lesson":
                    effects.append(
                        WorkflowEffect("promote_lesson", {"slug": state.slug, "status": "saved"})
                    )
                elif domain == "coding":
                    next_phase_id = str(p.get("next_phase_id") or "").strip().upper()
                    # Older events retain the phase already dispatched in their history.
                    authorized = not p.get("explicit_delivery") or (
                        eff_state.scheduled and p.get("authorization") == eff_state.scheduled
                        and next_phase_id == eff_state.scheduled["phase"])
                    if authorized and next_phase_id and next_phase_id != eff_state.wf:
                        next_max = DEFAULT_MAX_ROUNDS["coding"]
                        advance_msg = f"{eff_state.wf} Review 已通过，自动推进至 {next_phase_id}"
                        nxt = replace(
                            nxt,
                            wf=next_phase_id, progress="", review_cycle=None, review_start="",
                            task="exec",
                            review_round=0,
                            max_rounds=next_max,
                            last_verdict="passed",
                            last_message=advance_msg,
                            last_next_cmd="",
                            gate_reason="",
                        )
                        effects = [
                            WorkflowEffect(
                                "advance_phase",
                                {
                                    "slug": state.slug,
                                    "from_phase": eff_state.wf,
                                    "from_round": eff_state.review_round,
                                    "from_limit": eff_state.max_rounds,
                                    "authorization": eff_state.scheduled,
                                    "phase_id": next_phase_id,
                                    "message": advance_msg,
                                },
                            ),
                            WorkflowEffect(
                                "notify_ui",
                                {
                                    "slug": state.slug,
                                    "status": "exec",
                                    "domain": domain,
                                    "wf": next_phase_id,
                                    "round": 0,
                                    "max_rounds": next_max,
                                    "message": advance_msg,
                                    "gate_reason": "",
                                },
                            ),
                        ]
                return nxt, effects

        # 4) `exec` (or `pending`) finished -> enter `review` round 1.
        #    For Spec drafting and Coding (`domain in ("spec", "coding")`), if the turn made zero
        #    file mutations (e.g. clarifying questions, discussion, troubleshooting, or launching
        #    a background command) and emitted no explicit review/passed verdict, stay in `exec`
        #    instead of prematurely injecting Review.
        if eff_state.task in ("exec", "pending"):
            no_delivery = verdict == "pending" or (not mutated and verdict not in ("review", "passed"))
            if domain in ("spec", "coding") and no_delivery:
                wait_msg = (
                    "草稿待反馈，可继续编辑"
                    if domain == "spec"
                    else f"{eff_state.wf} 尚未交付，请核对会话" if verdict == "pending"
                    else f"{eff_state.wf} 执行中（本轮未修改文件，未触发自动 Review）"
                )
                nxt = replace(
                    eff_state,
                    task="exec",
                    max_rounds=max_r,
                    last_turn_id=turn_id or eff_state.last_turn_id,
                    last_verdict=verdict,
                    last_message=wait_msg,
                    version=eff_state.version + 1,
                )
                return nxt, []
            next_round = 1
            msg = f"自动 Review 第 {next_round}/{max_r} 轮"
            nxt = replace(
                eff_state,
                task="review",
                review_round=next_round,
                review_cycle=eff_state.version if next_round == 1 else eff_state.review_cycle,
                review_dirty=False,
                review_start=p.get("review_start", ""),
                max_rounds=max_r,
                last_turn_id=turn_id or eff_state.last_turn_id,
                last_verdict="review",
                last_message=msg,
                last_next_cmd="",
                gate_reason="",
                version=eff_state.version + 1,
            )
            return nxt, [
                WorkflowEffect(
                    "inject_review",
                    {
                        "slug": state.slug,
                        "domain": domain,
                        "wf": nxt.wf,
                        "phase_id": phase_arg,
                        "round": next_round,
                        "max_rounds": max_r,
                        "next_cmd": "",
                        "kickstart": build_review_kickstart_line(
                            domain,
                            state.slug,
                            phase_id=phase_arg,
                            round_number=next_round,
                            max_rounds=max_r,
                        ),
                    },
                ),
                WorkflowEffect(
                    "notify_ui",
                    {
                        "slug": state.slug,
                        "status": "review",
                        "domain": domain,
                        "wf": nxt.wf,
                        "round": next_round,
                        "max_rounds": max_r,
                        "message": msg,
                        "gate_reason": "",
                    },
                ),
            ]

        # 5) Already in `review` (`verdict == "review"` or missing/downgraded) ->
        #    run L2 command gate, then advance to next round or stop at `max_rounds`.
        if eff_state.task == "review":
            allowed, safe_cmd, block_reason = validate_next_command(raw_next_cmd, domain=domain)
            if not allowed:
                msg = f"{block_reason}，已交还人工确认"
                nxt = replace(
                    eff_state,
                    task="escalated", scheduled={},
                    max_rounds=max_r,
                    last_turn_id=turn_id or eff_state.last_turn_id,
                    last_verdict="escalated",
                    last_message=msg,
                    last_next_cmd=safe_cmd,
                    gate_reason=block_reason,
                    version=eff_state.version + 1,
                )
                return nxt, [
                    WorkflowEffect(
                        "notify_ui",
                        {
                            "slug": state.slug,
                            "status": "escalated",
                            "domain": domain,
                            "wf": nxt.wf,
                            "round": nxt.review_round,
                            "max_rounds": max_r,
                            "message": msg,
                            "gate_reason": block_reason,
                            "next_cmd": safe_cmd,
                        },
                    )
                ]

            if (p.get("explicit_delivery") and not mutated and not eff_state.review_dirty
                    and not (safe_cmd and safe_cmd != eff_state.last_next_cmd)
                    and state.checks == eff_state.checks):
                issue = f"「{safe_cmd}」" if safe_cmd else ""
                reason = f"第 {eff_state.review_round} 轮已核对{issue}，未发现新变化或证据。请补充具体整改办法或缺失证据，再继续整改。"
                return replace(eff_state, task="interrupted", scheduled={}, resume_action="resume",
                               last_message=reason, gate_reason=reason, last_turn_id=turn_id,
                               version=state.version + 1), []
            if eff_state.review_round >= max_r:
                reason = f"自动 Review 已达 {max_r} 轮上限"
                recheck = not safe_cmd or bool(gate_note) or safe_cmd.startswith(RECHECK_PREFIX)
                if safe_cmd:
                    reason += " · " + (safe_cmd if len(safe_cmd) <= 100 else safe_cmd[:97] + "...")
                msg = f"门禁停机：{reason}，请人工介入"
                nxt = replace(
                    eff_state,
                    task="max_rounds", scheduled={},
                    max_rounds=max_r,
                    last_turn_id=turn_id or eff_state.last_turn_id,
                    last_verdict="max_rounds",
                    resume_action="recheck" if recheck else "repair",
                    last_message=msg,
                    last_next_cmd=safe_cmd,
                    gate_reason=reason,
                    version=eff_state.version + 1,
                )
                return nxt, [
                    WorkflowEffect(
                        "notify_ui",
                        {
                            "slug": state.slug,
                            "status": "max_rounds",
                            "domain": domain,
                            "wf": nxt.wf,
                            "round": nxt.review_round,
                            "max_rounds": max_r,
                            "message": msg,
                            "gate_reason": reason,
                            "next_cmd": safe_cmd,
                        },
                    )
                ]

            next_round = eff_state.review_round + 1
            if gate_note:
                msg = f"{gate_note} · 自动 Review 第 {next_round}/{max_r} 轮"
            elif safe_cmd:
                preview = safe_cmd if len(safe_cmd) <= 80 else safe_cmd[:77] + "..."
                msg = f"自动 Review 第 {next_round}/{max_r} 轮 · 执行指令：{preview}"
            else:
                msg = f"自动 Review 第 {next_round}/{max_r} 轮"
            nxt = replace(
                eff_state,
                task="review",
                review_round=next_round,
                review_cycle=eff_state.version if next_round == 1 else eff_state.review_cycle,
                review_dirty=False,
                review_start=p.get("review_start", ""),
                max_rounds=max_r,
                last_turn_id=turn_id or eff_state.last_turn_id,
                last_verdict="review",
                last_message=msg,
                last_next_cmd=safe_cmd,
                gate_reason=gate_note,
                version=eff_state.version + 1,
            )
            return nxt, [
                WorkflowEffect(
                    "inject_review",
                    {
                        "slug": state.slug,
                        "domain": domain,
                        "wf": nxt.wf,
                        "phase_id": phase_arg,
                        "round": next_round,
                        "max_rounds": max_r,
                        "next_cmd": safe_cmd,
                        "kickstart": build_review_kickstart_line(
                            domain,
                            state.slug,
                            phase_id=phase_arg,
                            round_number=next_round,
                            max_rounds=max_r,
                            next_cmd=safe_cmd,
                        ),
                    },
                ),
                WorkflowEffect(
                    "notify_ui",
                    {
                        "slug": state.slug,
                        "status": "review",
                        "domain": domain,
                        "wf": nxt.wf,
                        "round": next_round,
                        "max_rounds": max_r,
                        "message": msg,
                        "gate_reason": gate_note,
                        "next_cmd": safe_cmd,
                    },
                ),
            ]

    return state, []


def replay_workflow(
    slug: str,
    events: list[WorkflowEvent],
    *,
    kind: str = "spec",
    initial_status: str = "draft",
) -> WorkflowState:
    """Deterministically reconstruct `WorkflowState` from an ordered event stream."""
    state = initial_workflow_state(slug, kind=kind, status=initial_status)
    for ev in events:
        state, _ = reduce_workflow(state, ev)
    return state


def dispatch_target(state: WorkflowState, phases: list[dict], requested: str) -> str:
    """Validate an explicit phase against the current document and review gate."""
    if state.task in {"review", "max_rounds", "escalated", "interrupted"}:
        raise RuntimeError("当前工作流受阻或正在审查，请先在原会话中处理")
    ids = [phase["id"] for phase in phases]
    pending = [phase["id"] for phase in phases if not phase["completed"]]
    active = state.wf if state.wf.startswith("P") and state.task != "passed" else ""
    target = requested.strip().upper()
    if not target or target not in ids or ids.count(target) != 1:
        raise RuntimeError("阶段已变化，请刷新后选择有效阶段")
    if active and active != target:
        raise RuntimeError(f"请先完成当前阶段 {active} 的审查")
    if not active and not pending:
        raise RuntimeError("所有阶段均已完成")
    if not active and pending and ids.index(target) > ids.index(pending[0]):
        raise RuntimeError(f"请先完成 {pending[0]}")
    if not active and state.status == "saved" and target != pending[0]:
        raise RuntimeError("所选阶段已完成，请重新选择")
    return target
