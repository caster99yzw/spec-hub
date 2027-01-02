"""Workflow automation engine: bridges agent turns and UI triggers to WorkflowStore.

All workflow state transitions and round budgets live exclusively in
`spec_hub.core.workflow` (`reduce_workflow`) and `spec_hub.core.workflow_store`
(`WorkflowStore`). This engine is the single orchestrator that:
1. Translates completed turns (excluding active subagents & side/reviewer tabs)
   into domain `WorkflowEvent("AgentTurnFinished", ...)`.
2. Applies explicit pause and resume decisions without rearming on questions.
3. Executes declarative `WorkflowEffect` outputs (`inject_review`, `advance_phase`,
   `promote_lesson`, `notify_ui`).
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from spec_hub.core import standards
from spec_hub.core.delivery import document_key, reported_checks
from spec_hub.core.document import STATUS_QUOTE_RE, parse_spec_text
from spec_hub.core.spec import SpecService
from spec_hub.core.task_protocol import parse_terminal_task_outcome
from spec_hub.core.workflow import dispatch_target, WorkflowEffect, WorkflowEvent, WorkflowState
from spec_hub.core.workflow_prompts import build_phase_dispatch_line, build_review_kickstart_line
from spec_hub.core.review_snapshot import snapshot, _fingerprint, review_inputs_changed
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
        self.distiller = None
        self.service = service
        self.sessions = sessions
        self.workflow = workflow
        self.inject_delay = max(0.0, float(inject_delay))

    def dispatch_phase(self, slug, phase, *, version, repeat, cols, rows, hook_base_url, recover_session_id=None, content=None):
        ref = self.service.specs.get_by_ref(slug)
        if not ref:
            raise KeyError(slug)
        slug = ref["slug"]
        lock = self._phase_locks[hash(slug) % len(self._phase_locks)]
        with lock:
            doc = self.service.show_spec(slug)
            if content is not None and doc["content"] != content:
                raise RuntimeError("阶段目标或文档已变化，请刷新后核对")
            if not doc["content"]:
                raise RuntimeError("文档不存在或为空，请刷新后核对")
            if doc["kind"] != "spec" or doc["status"] in {"done", "archived"}:
                raise RuntimeError("当前文档不可执行")
            state = self.workflow.get_state(slug, status=doc["status"])
            if version is not None and version != state.version:
                raise RuntimeError("工作流已变化，请刷新后核对派发状态")
            # A checkout can replace content while preserving the previous mtime.
            original = doc["content"]
            phases = parse_spec_text(original).phases_as_dicts()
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
            prior_dispatch = doc["status"] == "saved" and self.workflow.prior_dispatch(slug)
            if prior_dispatch or (state.wf == target and state.task == "exec"):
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
            confirmed = self.service.show_spec(slug)

            def requirements(body):
                return [line for idx, line in enumerate(body.splitlines())
                        if line.strip() and not (idx < 30 and STATUS_QUOTE_RE.match(line))]

            if requirements(confirmed["content"]) != requirements(original):
                raise RuntimeError("阶段目标已变化，请刷新后核对")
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
            if self.service.show_spec(slug)["content"] != confirmed["content"]:
                raise RuntimeError("启动期间文档已变化，尚未派发，请核对新目标")
            state, _ = self.workflow.dispatch(
                slug, WorkflowEvent("PhaseDispatched", {"phase_id": target}),
                status="in_progress", expected_version=state.version,
            )
            session.recovery_version = None
            line = build_phase_dispatch_line(slug, target, file_path=doc["file_path"])
            try:
                self.sessions.submit_line(session.session_id, line, wait_for_enter=True)
            except Exception as exc:
                self.workflow.dispatch(slug, WorkflowEvent("DispatchUncertain"), expected_version=state.version)
                raise RuntimeError("派发已记录，送达未知，请核对终端后再决定是否重新执行") from exc
            return doc, session, state, hooks

    def _checkpoint(self, doc):
        root = Path(doc["project_root_path"])
        store = self.service.store
        if (root / ".git").exists():
            files = snapshot(doc, store.db_path)
            if not files:
                return ""
        else:
            try:
                files = {"/@spec": document_key(Path(doc["file_path"]).read_text(encoding="utf-8"))}
            except OSError:
                return ""
        files["/@defaults"] = standards.effective(store, doc["project"], standards.document_scope(doc))
        return _fingerprint(files) or ""

    def control(self, slug, action, version, session_id, *, typed=False, name="", content=None):
        doc = self.service.show_spec(slug)
        slug = doc["slug"]
        with self._phase_locks[hash(slug) % len(self._phase_locks)]:
            session = self.sessions.get_session_for_spec(slug)
            state = self.workflow.get_state(slug)
            if (version != state.version or not session or session.session_id != session_id
                    or session.spec_id != doc["id"] or session.cwd != doc["project_root_path"]
                    or (session.mode == "create" and doc["status"] != "draft")
                    or state.status != doc["status"] or session.compute_live_status() == "exited"):
                raise RuntimeError("文档、工作流或主会话已变化，请刷新后核对")
            if action == "verify" and (typed or content != doc["content"]):
                raise RuntimeError("请先在主会话核对送达情况")
            if action in {"schedule", "revoke"}:
                plan = {}
                if action == "schedule":
                    plan = self._plan(doc, state.wf, session)
                    if not plan or plan["phase"] != name or content != doc["content"] or state.scheduled:
                        raise RuntimeError("下一阶段已变化，请重新确认")
                elif not state.scheduled:
                    raise RuntimeError("当前没有待执行安排")
                if state.task not in {"exec", "review"} or state.status != "in_progress":
                    raise RuntimeError("当前不可安排下一阶段")
                return self.workflow.dispatch(slug, WorkflowEvent("PhaseScheduled", {"plan": plan}),
                                              expected_version=version)[0]
            if action in {"wait", "waive"}:
                if session.compute_live_status() != "idle" or session.pending_input or content != doc["content"]:
                    raise RuntimeError("文档或会话已变化，请重新查看选择")
                updated, _ = self.workflow.dispatch(slug, WorkflowEvent("CheckDecision", {
                    "choice": action, "name": name, "document": document_key(content),
                }), expected_version=version)
                if updated == state:
                    raise RuntimeError("该项已处理，请刷新")
                return updated
            if action == "pause":
                if state.task not in {"exec", "review"} or not state.wf:
                    raise RuntimeError("当前没有可暂停的任务")
                # Cancel delayed Enter before filesystem I/O, even on a slow checkout.
                with session.input_lock, session.lock:
                    session.input_revision += 1
                    revision = session.input_revision
                reason = "已停止安排后续工作，外部操作结果待核对"
                paused, _ = self.workflow.dispatch(slug, WorkflowEvent("WorkflowPaused", {
                    "reason": reason,
                }), expected_version=version)
                if not typed and session.compute_live_status() == "running" and not session.pending_input:
                    try:
                        self.sessions.write_input(session_id, "\x03", expected_input=revision)
                    except (KeyError, RuntimeError):
                        pass  # The pause is durable even if the terminal changed.
                checkpoint = self._checkpoint(doc)
                if checkpoint:
                    paused, _ = self.workflow.dispatch(slug, WorkflowEvent("PauseCheckpointRecorded", {
                        "checkpoint": checkpoint,
                    }), expected_version=paused.version)
                if doc["kind"] == "lesson" and self.distiller:
                    self.distiller.set_paused(doc, True)
                return paused
            revision = session.input_revision
            if not typed and (session.pending_input or session.compute_live_status() != "idle"):
                raise RuntimeError("主会话正忙、有未发输入或等待审批，请先核对")
            now = self._checkpoint(doc)
            if not typed and (revision != session.input_revision or session.compute_live_status() != "idle"
                              or self.sessions.get_session_for_spec(slug) is not session):
                raise RuntimeError("主会话或输入已变化，请先核对")
            check = ("无法确认暂停期间的全部变化。" if not now or not state.checkpoint else
                     "暂停期间工作区已变化。" if now != state.checkpoint else "工作区快照一致。")
            line = (check + "先核对已完成结果、原任务和外部操作，禁止重复执行结果未知的操作。"
                    "保留用户修改，仅重评受影响结论，冲突时停止并询问。")
            event = WorkflowEvent("WorkflowResumed", {
                "action": action, "review_start": now, "notice": line if typed else "",
            })
            resumed, _ = self.workflow.dispatch(slug, event, expected_version=version)
            if resumed == state:
                raise RuntimeError("当前任务不支持该操作，请刷新核对")
            domain = "lesson" if doc["kind"] == "lesson" else "spec" if doc["status"] == "draft" else "coding"
            if resumed.task != "review":
                line += f"先运行 spechub pref context {slug} --scope {domain} 复核现行标准，旧版本不再适用。"
            for item in resumed.checks:
                if item["phase"] != resumed.wf:
                    continue
                if item.get("waived"):
                    line += f"用户已取消本次必验「{item['name']}」，保留原结果「{item['status']}」，按调整后范围复核。"
                elif item["required"] and item["status"] in {"未验证", "失败"}:
                    line += f"只补验「{item['name']}」及受影响路径，更新同名验证结果。"
            if domain == "lesson":
                if self.distiller:
                    self.distiller.set_paused(doc, False)
                line += "核对来源与已有内容，只补未完成的自检。无增量仅回复 NO_LESSON，通过后末行写 [TASK:passed]。\r"
            elif resumed.task == "review":
                line += build_review_kickstart_line(domain, slug, phase_id=resumed.wf,
                    round_number=resumed.review_round, max_rounds=resumed.max_rounds,
                    next_cmd=resumed.last_next_cmd)
            else:
                line += f"从 {doc['file_path']} 的 {resumed.wf} 未完成处继续，准备交付时末行写 [TASK:review]。\r"
            if typed:
                # The submitted turn owns Enter. Supply context without starting another turn.
                return line.rstrip()
        # A pause must be able to interrupt the paste delay on resume, too.
        try:
            self.sessions.submit_line(session_id, line, wait_for_enter=True, expected_input=revision)
        except Exception as exc:
            self._defer(session, resumed.version, "继续指令送达未知，请核对主会话", uncertain=True)
            raise RuntimeError("继续指令送达未知，请核对主会话") from exc
        return resumed

    def _defer(self, session, version, reason, *, uncertain=False):
        try:
            with self._phase_locks[hash(session.spec_slug) % len(self._phase_locks)]:
                self.workflow.dispatch(session.spec_slug, WorkflowEvent("WorkflowPaused", {"reason": reason, "uncertain": uncertain}),
                                       expected_version=version)
        except RuntimeError:
            # A newer human decision already superseded the pending instruction.
            return

    def _cancel_advance(self, advance, version):
        # A successor never sent must not become resumable via a generic "continue".
        try:
            self.workflow.dispatch(advance["slug"], WorkflowEvent("AdvanceCancelled", advance),
                                   expected_version=version)
        except RuntimeError:
            return  # A newer user decision takes precedence.

    def _inject_line(self, session, payload_line, version, *, advance=None):
        revision = session.input_revision
        submissions = session.prompt_submit_count

        def send():
            if self.inject_delay:
                time.sleep(self.inject_delay)
            if advance:
                try:
                    doc = self.service.show_spec(session.spec_slug)
                    valid = (doc["status"] == "in_progress" and doc["project_root_path"] == session.cwd
                             and self._plan(doc, advance["from_phase"], session, ready=True)
                             == advance["authorization"])
                except (KeyError, OSError, ValueError):
                    valid = False
                if not valid or session.prompt_submit_count != submissions:
                    self._cancel_advance(advance, version)
                    return
            current = self.workflow.get_state(session.spec_slug)
            if session.prompt_submit_count != submissions:
                return
            if current.version != version:
                # A schedule or withdrawal does not consume an outstanding review.
                if current.task != "review" or advance:
                    return
                later = self.workflow.list_events(session.spec_slug)[version:]
                if not later or any(e["event_type"] != "PhaseScheduled" for e in later):
                    return
            if (session.compute_live_status() != "idle" or session.pending_input
                    or revision != session.input_revision
                    or self.sessions.get_session_for_spec(session.spec_slug) is not session):
                if advance:
                    self._cancel_advance(advance, current.version)
                else:
                    self._defer(session, current.version, "自动指令待发送，请先核对输入、审批和主会话")
                return
            try:
                self.sessions.submit_line(session.session_id, payload_line, wait_for_enter=True, expected_input=revision)
            except Exception:
                self._defer(session, current.version, "自动指令送达未知，请核对主会话", uncertain=True)

        if self.inject_delay <= 0:
            send()
        else:
            threading.Thread(target=send, name=f"spechub-wf-{session.session_id[:8]}", daemon=True).start()

    @staticmethod
    def _plan(doc, phase, session, *, ready=False):
        phases = parse_spec_text(doc["content"]).phases_as_dicts()
        ids = [p["id"] for p in phases]
        if ids.count(phase) != 1 or ids.index(phase) + 1 >= len(ids):
            return {}
        index = ids.index(phase)
        if any(not p["completed"] for p in phases[:index + int(ready)]):
            return {}
        target = phases[index + 1]
        if not target["total"] or target["completed"] or ids.count(target["id"]) != 1:
            return {}
        # Only completion marks in the authorized source phase may change.
        lines = doc["content"].splitlines()
        for todo in phases[ids.index(phase)]["todos"]:
            if todo["checked"]:
                line = todo["line_no"] - 1
                lines[line] = re.sub(r"\[[xX]\]", "[ ]", lines[line], count=1)
        return {"phase": target["id"], "session": session.session_id,
                "goal": document_key("\n".join(lines))}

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
        version: int,
    ) -> None:
        if not effects:
            return
        for eff in effects:
            if eff.effect_type == "promote_lesson":
                slug = str(eff.payload.get("slug") or "")
                target_status = str(eff.payload.get("status") or "saved")
                if slug:
                    try:
                        saved = self.service.set_status(slug, target_status, no_hooks=True)
                    except Exception as exc:
                        if self.distiller:
                            self.distiller.failed(slug, str(exc))
                        raise
                    if self.distiller:
                        self.distiller.completed(saved)
            elif eff.effect_type == "inject_review":
                kickstart = str(eff.payload.get("kickstart") or "")
                if session is not None and kickstart and session.compute_live_status() != "exited":
                    self._inject_line(session, kickstart, version)
            elif eff.effect_type == "advance_phase":
                slug = str(eff.payload.get("slug") or "")
                phase_id = str(eff.payload.get("phase_id") or "").strip().upper()
                if (
                    session is not None
                    and slug
                    and phase_id
                    and session.compute_live_status() != "exited"
                ):
                    self._inject_line(session, self._build_phase_dispatch_line(slug, phase_id), version, advance=eff.payload)
                else:
                    self._cancel_advance(eff.payload, version)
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
        self._execute_effects(target_session, effects, state.version)
        return state, effects

    def handle_user_prompt(
        self,
        session: AgentSession,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Only explicit instructions may change a paused workflow."""
        if session.is_side_tab or not session.spec_slug or session.mode == "reviewer":
            return {"action": "ignored", "reason": "not_main_spec_session"}

        slug = session.spec_slug
        try:
            doc = self.service.show_spec(slug, include_content=False)
        except KeyError:
            return {"action": "ignored", "reason": "spec_not_found"}

        kind = str(doc.get("kind") or "spec")
        status = str(doc.get("status") or "draft")
        if session.mode == "create" and status != "draft":
            return {"action": "ignored", "reason": "draft_closed"}
        current = self.workflow.get_state(slug, kind=kind, status=status)
        text = str(payload.get("prompt") or "").strip().rstrip("。！!")
        action = {"暂停": "pause", "停止": "pause", "停下": "pause", "今天先到这里": "pause",
                  "继续": "resume", "继续吧": "resume", "继续执行": "resume", "继续复核": "recheck", "继续整改": "repair"}.get(text)
        if not action:
            return {"action": "noop"}
        if current.task == "max_rounds" and action == "resume" and current.resume_action == "recheck":
            action = "recheck"
        if current.task != "max_rounds" and action == "recheck":
            action = "resume"
        result = self.control(slug, action, current.version, session.session_id, typed=True)
        return {"action": action, "context": result if isinstance(result, str) else ""}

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
        if tail.turn_id and tail.turn_id == cur_state.last_turn_id:
            return {"action": "ignored", "reason": "duplicate_turn"}
        if kind == "lesson" and self.distiller and cur_state.task in {"exec", "review"}:
            result = self.distiller.finish_turn(doc, session, tail, verdict)
            if result:
                return result
        changed = tail.mutated_in_turn
        # Capture delivery before the reviewer can edit anything or open the CLI.
        reviewing = cur_state.task in {"exec", "review"} and verdict in {"review", "passed"}
        start = self._checkpoint(doc) if reviewing else ""
        if not changed and cur_state.task == "review" and verdict in {"passed", "review"}:
            changed = (start != cur_state.review_start if cur_state.review_start else
                       review_inputs_changed(self.service.store, doc, cur_state))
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
        coding = kind == "spec" and status == "in_progress"
        checks = reported_checks(tail.last_assistant_text, cur_state.wf) if coding else []
        progress = next(("".join(c for c in line[4:] if c.isprintable()).strip()[:240] for line in tail.last_assistant_text.splitlines()
                         if line.startswith("[进度]")), "")
        incomplete = False
        authorization = {}
        if coding and verdict == "passed":
            current = self.service.show_spec(slug)
            phases = parse_spec_text(current["content"]).phases_as_dicts()
            incomplete = not any(ph["id"] == cur_state.wf and ph["completed"] for ph in phases)
            if cur_state.scheduled and not incomplete and not session.pending_input:
                plan = self._plan(current, cur_state.wf, session, ready=True)
                if plan == cur_state.scheduled:
                    authorization = plan
        next_phase_id = authorization.get("phase", "")

        state, effects = self.dispatch_event(
            slug,
            WorkflowEvent(
                "AgentTurnFinished",
                {
                    "turn_id": tail.turn_id,
                    "verdict": verdict or "",
                    "next_cmd": next_cmd,
                    "next_phase_id": next_phase_id,
                    "incomplete": incomplete,
                    "authorization": authorization,
                    "checks": checks,
                    "progress": progress,
                    "decision": progress if verdict == "escalated" else "",
                    "interrupted": tail.user_interrupted,
                    "mutated": changed,
                    "explicit_delivery": True,
                    "self_check": kind == "lesson",
                    "review_start": start,
                    "checkpoint": self._checkpoint(doc) if tail.user_interrupted else "",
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
