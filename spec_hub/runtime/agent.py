"""Concurrent native sessions with shared event dispatch and terminal ownership."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from spec_hub.database import SQLiteStore
from spec_hub.runtime import claude as claude_launch, claude_transcript as transcript
from spec_hub.runtime import codex as codex_launch, codex_rollout as codex
from spec_hub.runtime.bindings import AgentBindings, binding
from spec_hub.runtime.session import CODEX_COLOR_REPLY, TERMINAL_REPORTS, AgentSession, AgentTurn, SessionOutput
from spec_hub.runtime.settings import Profile, load_settings
from spec_hub.runtime.terminal import TerminalProcess


class AgentRuntime:
    """Manages concurrent native CLI sessions with clean process teardown."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        session_environment: Callable[..., dict[str, str]] | None = None,
    ) -> None:
        self.store = store
        self.bindings = AgentBindings(store)
        self.session_environment = session_environment
        self.session_context: Callable[..., str] | None = None
        self.on_session_end: Callable[[int, str], bool] | None = None
        self.on_session_stop: Callable[[AgentSession, AgentTurn], None] | None = None
        self.on_archive_prompt = None
        self.on_user_prompt: Callable[[AgentSession, dict[str, Any]], dict | None] | None = None
        self._sessions: dict[str, AgentSession] = {}
        self._spec_session_index: dict[str, str] = {}
        self._spec_side_sessions: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self.server_base_url: str | None = None
        self._shutting_down = False
        self._snapshot_stop = threading.Event()
        self._snapshot_thread = threading.Thread(
            target=self._snapshot_loop,
            name="spechub-session-snapshot",
            daemon=True,
        )

    def start(self) -> None:
        if self._snapshot_thread.ident is None:
            self._snapshot_thread.start()

    def _snapshot_loop(self) -> None:
        while not self._snapshot_stop.wait(2.0):
            try:
                self.snapshot_all_sessions()
            except Exception:
                pass

    def _owns_binding(self, session: AgentSession) -> bool:
        if session.is_side_tab:
            return False
        return not session.spec_slug or self.get_session_for_spec(session.spec_slug) is session

    def sync_session_from_pid_file(
        self, session: AgentSession, *, force_persist: bool = False
    ) -> str | None:
        """Sync authoritative `sessionId` from `~/.claude/sessions/<pid>.json` into memory and DB."""
        if session.profile.agent == "codex":
            return None
        pid = session.terminal.pid
        meta = transcript._read_claude_pid_session_file(pid)
        if not meta:
            return None
        real_sid = str(meta.get("sessionId") or "").strip()
        if not real_sid:
            return None

        changed = False
        with session.lock:
            if real_sid != session.claude_session_id:
                session.claude_session_id = real_sid
                session.transcript_path = None
                changed = True
            cur_status = session.status
            cur_tool = session.active_tool

        if changed or force_persist:
            has_transcript = transcript._claude_session_transcript_exists(real_sid, cwd=session.cwd)
            # Side-tab sessions (`verify`, `chat`) must never overwrite `specs.claude_session_id`.
            persist_to_spec = self._owns_binding(session) and (changed or has_transcript)
            try:
                self.bindings.record_claude_session_id(
                    session.session_id,
                    real_sid,
                    session.spec_slug,
                    persist_to_spec=persist_to_spec,
                    mode=session.mode,
                )
                if session.spec_id is not None:
                    self.bindings.record_spec_claude_session(
                        spec_id=session.spec_id,
                        claude_session_id=real_sid,
                        transcript_path=session.transcript_path,
                        mode=session.mode,
                        cwd=session.cwd,
                    )
            except Exception:
                pass
            if changed:
                session.publish(
                    {
                        "type": "status",
                        "status": cur_status,
                        "active_tool": cur_tool,
                        "claude_session_id": real_sid,
                        "hook_event": "PidSnapshot",
                    }
                )
        return real_sid

    def snapshot_all_sessions(self, *, force_persist: bool = False) -> None:
        with self._lock:
            live = [
                s for s in self._sessions.values() if s.compute_live_status() != "exited"
            ]
        for s in live:
            self.sync_session_from_pid_file(s, force_persist=force_persist)

    def _notify_session_end(self, spec_id: int | None, claude_session_id: str | None) -> None:
        if self.on_session_end is None or spec_id is None or not claude_session_id:
            return
        try:
            self.on_session_end(spec_id, claude_session_id)
        except Exception:
            pass

    def _dispatch_event(self, session: AgentSession, event: str, payload: dict[str, Any],
                        result: dict[str, Any]) -> None:
        if result["status"] == "exited":
            return
        if not session.is_side_tab and not self._owns_binding(session):
            return
        if event == "UserPromptSubmit":
            result["prompt_context"] = self._notify_user_prompt(session, payload)
        if event != "Stop" or result["status"] != "idle" or "hook_output" in result:
            return
        notify_main = self.on_session_stop if not session.is_side_tab and session.mode != "reviewer" else None
        if not session.on_turn_end and not notify_main:
            return
        turn = (codex.read_turn(payload) if session.profile.agent == "codex"
                else transcript.read_turn(session, payload))
        if session.on_turn_end:
            session.on_turn_end(session, turn)
        if notify_main:
            notify_main(session, turn)

    def _notify_user_prompt(self, session: AgentSession, payload: dict[str, Any]) -> str:
        if session.role == "archive" and self.on_archive_prompt and payload.get("prompt"):
            return self.on_archive_prompt(session, payload["prompt"])
        if self.on_user_prompt is None or session.is_side_tab:
            return ""
        try:
            response = self.on_user_prompt(session, payload)
            return (response or {}).get("context", "")
        except RuntimeError as exc:
            return f"尚未接续工作流，请先核对：{exc}"
        except Exception:
            logging.getLogger(__name__).exception("Cannot reconcile user prompt")
            return "无法核对当前工作流，继续前先核对任务和用户修改。"

    def handle_claude_hook(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Process an official Claude Code hook callback and persist authoritative state."""
        session = self.get_session(session_id)
        if not session:
            return {"ok": False, "error": "session_not_found"}
        if session.profile.agent == "codex":
            return {"ok": False, "error": "not_claude"}
        path = str(payload.get("transcript_path") or "").strip()
        if transcript.belongs_to_other_project(path, session.cwd):
            return {"ok": True, "ignored": "transcript_project_mismatch"}
        event_name = str(payload.get("hook_event_name") or payload.get("event") or "").strip()
        result = session.apply_hook_event(payload)
        try:
            self.bindings.record_status(
                session_id,
                result["status"],
                ended=(result["status"] == "exited"),
            )
            csid = str(result.get("claude_session_id") or "").strip()
            if csid:
                # Always append-only record into `spec_claude_sessions` so `/clear` never loses prior UUIDs.
                if session.spec_id is not None:
                    self.bindings.record_spec_claude_session(
                        spec_id=session.spec_id,
                        claude_session_id=csid,
                        transcript_path=session.transcript_path,
                        mode=session.mode,
                        cwd=session.cwd,
                    )
                # Only overwrite `specs.claude_session_id` once the session actually has
                # real conversation activity or a persisted transcript on disk, so opening
                # an empty session and closing it never clobbers a prior resumable session.
                has_transcript = transcript.locate_claude_transcript(
                    csid, transcript_path=session.transcript_path, cwd=session.cwd, strict_cwd=True,
                ) is not None
                has_activity = event_name in ("UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse")
                persist_to_spec = (
                    False
                    if not self._owns_binding(session)
                    else bool(
                        has_activity
                        or has_transcript
                        or (event_name == "SessionStart" and bool(result.get("sid_changed")))
                    )
                )
                if result.get("sid_changed") or persist_to_spec:
                    self.bindings.record_claude_session_id(
                        session_id,
                        csid,
                        session.spec_slug,
                        persist_to_spec=persist_to_spec,
                        mode=session.mode,
                    )
                if event_name == "SessionEnd":
                    end_reason = str(payload.get("reason") or "").strip().lower()
                    # Only trigger distillation on explicit `/clear` (switching to a fresh session);
                    # normal exit/shutdown is handled by spec archive/done so closing the app never
                    # spuriously spawns a distilling lesson card.
                    if end_reason == "clear" and not self._shutting_down:
                        self._notify_session_end(session.spec_id, csid)
            self._dispatch_event(session, event_name, payload, result)
            if event_name == "UserPromptSubmit":
                context = result.pop("prompt_context", "")
                if self.session_context:
                    defaults = self.session_context(session.spec_slug, session.project_name, session.role, session.mode, True)
                    context = "\n".join(filter(None, (context, defaults)))
                if context:
                    result["hook_output"] = {"hookSpecificOutput": {
                        "hookEventName": event_name, "additionalContext": context}}
        except Exception:
            logging.getLogger(__name__).exception("Cannot process session event")
        return {"ok": True, **result}

    @staticmethod
    def _document_state(path: Path | None) -> bytes | None:
        if path is not None:
            try:
                import hashlib
                return hashlib.sha256(path.read_bytes()).digest()
            except OSError:
                pass
        return None

    def _follow_codex(self, session: AgentSession, rollout: codex.Rollout) -> None:
        while not session.terminal.stop_event.wait(0.35) and session.terminal.is_alive():
            try:
                for event, payload in rollout.events():
                    self._codex_event(session, event, payload)
            except (OSError, ValueError, KeyError):
                logging.getLogger(__name__).exception("Cannot read Codex rollout")
                session.terminal.stop_event.wait(2)

    def _codex_event(self, session: AgentSession, event: str, payload: dict[str, Any]) -> None:
        if session.terminal.stop_event.is_set():
            return
        if event == "PromptText":
            if session.role == "archive" or self._owns_binding(session):
                self._notify_user_prompt(session, payload)
            return
        if event == "ThreadPersisted":
            if not session.is_side_tab and not self._owns_binding(session):
                return
            session.thread_id = payload["thread_id"]
            session.ready_event.set()
            session.transcript_path = payload["path"]
            self.bindings.bind(session)
            if session.spec_id is not None and not session.is_side_tab:
                self.bindings.record_spec_claude_session(
                    spec_id=session.spec_id, claude_session_id="codex-" + session.thread_id,
                    transcript_path=session.transcript_path, mode=session.mode, cwd=session.cwd,
                )
            return
        if event == "UserPromptSubmit":
            # Lifecycle changes between turns are not edits by the next prompt.
            session.document_state = self._document_state(session.document)
        # A shell command can update a central Spec outside the worktree diff.
        if event == "Stop":
            current = self._document_state(session.document)
            if session.document_state != current:
                payload["mutated"] = True
            session.document_state = current
        result = session.apply_hook_event({"event": event, **payload})
        self.bindings.record_status(session.session_id, result["status"])
        if event == "Stop" and "hook_output" in result:
            self.submit_line(session.session_id, result["hook_output"]["reason"] + "\r")
        self._dispatch_event(session, event, payload, result)

    def start_session(
        self,
        *,
        project_id: int | None,
        project_name: str,
        cwd: str,
        mode: str = "implement",
        label: str = "",
        spec_id: int | None = None,
        spec_slug: str | None = None,
        command: str | None = None,
        claude_session_id: str | None = None,
        resume: bool = False,
        initial_input: str | None = None,
        cols: int = 120,
        rows: int = 32,
        reuse_existing: bool = True,
        hook_base_url: str | None = None,
        append_system_prompt: str | None = None,
        output: SessionOutput | None = None,
        extra_env: dict[str, str] | None = None,
        profile: Profile | None = None,
        role: str | None = None,
        thread_id: str | None = None,
        on_turn_end: Callable | None = None,
    ) -> AgentSession:
        is_side_tab = mode in ("verify", "chat")
        if not is_side_tab and reuse_existing and spec_slug:
            existing = self.get_session_for_spec(spec_slug)
            if existing and existing.compute_live_status() != "exited":
                if existing.spec_id != spec_id or existing.cwd != cwd:
                    raise RuntimeError("会话与当前项目不一致，请核对项目和文档")
                if initial_input:
                    self.submit_line(existing.session_id, initial_input)
                return existing

        role = role or (mode if mode in ("chat", "verify", "reviewer") else "main")
        command = command or os.environ.get("SPECHUB_PTY_CMD")
        previous = binding(self.store, spec_slug, cwd, role) if (
            resume and spec_slug and not is_side_tab and not command
        ) else None
        if previous:
            profile = Profile.model_validate_json(previous["profile"])
            if role == "main" and previous["mode"] != mode:
                # Never inherit a draft system prompt, even on restart.
                resume, claude_session_id, thread_id = False, None, None
            else:
                thread_id = previous["thread_id"]
        elif command:
            profile = Profile(agent="codex" if Path(command).stem.lower() == "codex" else "claude")
        elif resume and claude_session_id and not profile:
            profile = Profile(agent="claude")
        profile = profile or load_settings(self.store).resolve(role)
        if self.session_context:
            context = self.session_context(spec_slug, project_name, role, mode, bool(previous or claude_session_id))
            if context:
                # Codex resume replays the original developer message. Deliver the current
                # snapshot with an existing launch request, never invent a user turn.
                if profile.agent == "codex" and resume and thread_id and initial_input:
                    initial_input = context + "\n\n" + initial_input
                append_system_prompt = "\n".join(filter(None, (append_system_prompt, context)))
        is_codex = profile.agent == "codex"
        base_cmd = command or shutil.which(profile.agent)
        if not base_cmd:
            raise FileNotFoundError(f"未找到 {profile.agent}，请检查 PATH 或 Agent 设置")
        if not os.path.isdir(cwd):
            raise FileNotFoundError(f"Session cwd does not exist: {cwd}")

        session_id = uuid.uuid4().hex[:12]

        is_claude_bin = "claude" in os.path.basename(base_cmd).lower()
        eff_claude_sid = claude_session_id if not is_codex and mode != "chat" else None
        did_resume = False
        hook_settings_file: str | None = None
        spawn_cmd: str | list[str] = base_cmd
        if is_claude_bin:
            if resume and is_side_tab:
                resumable_sid = eff_claude_sid
            elif resume and mode == "reviewer":
                resumable_sid = self.bindings.resolve_resumable_reviewer_session_id(cwd)
            elif resume and not is_side_tab:
                resumable_sid = self.bindings.resolve_resumable_claude_session_id(
                    spec_id=spec_id,
                    saved_csid=eff_claude_sid,
                    mode=mode if previous and role == "main" else None,
                    cwd=cwd,
                )
            else:
                resumable_sid = None
            did_resume = bool(resumable_sid)
            eff_hook_base = (hook_base_url or self.server_base_url or "").rstrip("/")
            spawn_cmd, eff_claude_sid, hook_settings_file = claude_launch.command(
                base_cmd, cwd, profile, resumable_sid, eff_hook_base, append_system_prompt
            )

        env = os.environ.copy()
        env.update(self.store.paths.agent_env)
        env["TERM"] = "xterm-256color"
        env.setdefault("COLORTERM", "truecolor")
        env.pop("NO_COLOR", None)
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        if hook_settings_file:
            env["SPECHUB_HOOK_URL"] = f"{eff_hook_base}/api/sessions/{session_id}/hook"
            env["SPECHUB_SESSION_ID"] = session_id

        try:
            if output:
                output.prepare(env)
            if extra_env:
                for k, v in extra_env.items():
                    env[str(k)] = str(v)

            if self.session_environment:
                defaults = self.session_environment(
                    spec_slug=spec_slug, project_id=project_id, project_name=project_name,
                    cwd=cwd, mode=mode, label=label, command=base_cmd,
                )
                for key, value in defaults.items():
                    env.setdefault(key, value)

            if is_codex:
                thread_id = thread_id if resume else None
                did_resume = bool(thread_id)
                rollout = codex.Rollout(env, session_id, thread_id)
                spawn_cmd = codex_launch.command(base_cmd, profile, thread_id, append_system_prompt, initial_input)
            terminal = TerminalProcess(spawn_cmd, cwd=cwd, cols=cols, rows=rows, env=env)
        except Exception:
            if output:
                output.close()
            if hook_settings_file:
                try:
                    os.unlink(hook_settings_file)
                except OSError:
                    pass
            raise

        session = AgentSession(
            session_id=session_id,
            spec_id=spec_id,
            spec_slug=spec_slug,
            project_id=project_id,
            project_name=project_name,
            mode=mode,
            label=label,
            output=output,
            cwd=cwd,
            command=base_cmd,
            terminal=terminal,
            on_turn_end=on_turn_end,
            profile=profile,
            role=role,
            thread_id=thread_id if is_codex else None,
            transcript_path=str(rollout.path) if is_codex and rollout.path else None,
            claude_session_id=eff_claude_sid,
            resumed=did_resume,
            hook_settings_file=hook_settings_file,
        )
        try:
            self.bindings.record_start(
                session_id=session_id,
                claude_session_id=eff_claude_sid,
                spec_id=spec_id,
                project_id=project_id,
                mode=mode,
                label=label,
                cwd=cwd,
                output_dir=output.output_dir if output else None,
            )
            if (not is_codex and is_claude_bin) or did_resume:
                self.bindings.bind(session)
            if is_codex:
                if spec_id is not None and not is_side_tab:
                    with self.store.connect() as conn:
                        doc = conn.execute("SELECT file_path FROM specs WHERE id=?", (spec_id,)).fetchone()
                        if doc:
                            session.document = Path(doc["file_path"])
                            session.document_state = self._document_state(session.document)
                session.apply_hook_event({"event": "SessionStart"})
                # Codex has no SessionStart hook. Wait for its interactive prompt.
                session.ready_event.clear()
            if spec_id is not None and eff_claude_sid:
                try:
                    self.bindings.record_spec_claude_session(
                        spec_id=spec_id,
                        claude_session_id=eff_claude_sid,
                        mode=mode,
                        cwd=cwd,
                    )
                except Exception:
                    pass

        except Exception:
            try:
                terminal.stop()
            finally:
                session.notify_exit()
            raise

        with self._lock:
            self._sessions[session_id] = session
            if spec_slug:
                if is_side_tab:
                    self._spec_side_sessions.setdefault(spec_slug, []).append(session_id)
                else:
                    old = self._sessions.get(self._spec_session_index.get(spec_slug))
                    if (mode == "implement" and old and old.mode == "create"
                            and old.spec_id == spec_id and old.cwd == cwd and old.status != "exited"):
                        old.draft_history = True
                        self._spec_side_sessions.setdefault(spec_slug, []).append(old.session_id)
                    self._spec_session_index[spec_slug] = session_id
        terminal.start(session.observe_output, lambda: self._on_exit(session))

        if is_codex:
            session.watcher = threading.Thread(target=self._follow_codex, args=(session, rollout),
                                               name=f"spechub-codex-{session_id}", daemon=True)
            session.watcher.start()
        elif initial_input:
            expect_hook_ready = bool(hook_settings_file)

            def _send_when_ready() -> None:
                if expect_hook_ready:
                    # Wait for Claude CLI SessionStart hook (ConPTY cold start takes 2-5s on Windows);
                    # fall back after 8s so non-hook or slow environments never hang silently.
                    session.ready_event.wait(timeout=8.0)
                if session.terminal.stop_event.wait(0.25 if expect_hook_ready else 0.35):
                    return
                if session.compute_live_status() != "exited":
                    try:
                        self.submit_line(session_id, initial_input)
                    except Exception:
                        pass

            threading.Thread(target=_send_when_ready, daemon=True).start()

        return session

    def _on_exit(self, session: AgentSession) -> None:
        was_active = session.compute_live_status() in {"running", "waiting"}
        session.notify_exit()
        try:
            if was_active and session.hook_driven and self._owns_binding(session) and self.on_session_stop:
                self.on_session_stop(session, AgentTurn(user_interrupted=True, turn_id="exit-" + session.session_id))
            if session.on_turn_end:
                session.on_turn_end(session, AgentTurn(user_interrupted=True))
        except Exception:
            logging.getLogger(__name__).exception("Session exit callback failed")
        try:
            self.bindings.record_status(session.session_id, "exited", ended=True)
            if session.spec_id is not None and session.claude_session_id:
                self.bindings.record_spec_claude_session(
                    spec_id=session.spec_id,
                    claude_session_id=session.claude_session_id,
                    transcript_path=session.transcript_path,
                    mode=session.mode,
                    cwd=session.cwd,
                )
            if (
                self._owns_binding(session)
                and session.spec_slug
                and session.claude_session_id
                and transcript._claude_session_transcript_exists(session.claude_session_id, cwd=session.cwd)
            ):
                self.bindings.record_claude_session_id(
                    session.session_id,
                    session.claude_session_id,
                    session.spec_slug,
                    persist_to_spec=True,
                    mode=session.mode,
                )
        except Exception:
            pass

    def live_summaries(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [s.to_summary() for s in sessions if s.compute_live_status() != "exited"]

    def get_session(self, session_id: str) -> AgentSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def get_session_for_spec(self, spec_slug: str) -> AgentSession | None:
        with self._lock:
            sid = self._spec_session_index.get(spec_slug)
            return self._sessions.get(sid) if sid else None

    def list_sessions_for_spec(self, spec_slug: str) -> list[dict[str, Any]]:
        """Return the main session (if any) followed by active side-tab sessions (`verify`/`chat`) for `spec_slug`."""
        with self._lock:
            ordered: list[AgentSession] = []
            main_sid = self._spec_session_index.get(spec_slug)
            if main_sid and main_sid in self._sessions:
                ordered.append(self._sessions[main_sid])
            for ssid in self._spec_side_sessions.get(spec_slug, []):
                ss = self._sessions.get(ssid)
                if ss is not None:
                    ordered.append(ss)
        return [s.to_summary() for s in ordered]

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            if s.compute_live_status() != "exited":
                self.sync_session_from_pid_file(s)
        return [s.to_summary() for s in sessions]

    def write_input(
        self, session_id: str, data: str, *, human: bool = True,
        expected_input: int | None = None,
    ) -> None:
        session = self.get_session(session_id)
        if not session:
            raise KeyError(f"Session '{session_id}' not found")
        # Serialize the check and PTY write, but never block typing during a paste delay.
        with session.input_lock:
            if session.compute_live_status() == "exited":
                raise RuntimeError(f"Session '{session_id}' has already exited")
            if expected_input is not None and (session.input_revision != expected_input or session.status == "waiting"):
                raise RuntimeError("终端输入或审批状态已变化，已取消自动提交")
            report = human and TERMINAL_REPORTS.fullmatch(data)
            if report and session.profile.agent == "codex":
                # Late xterm foreground/background replies reach Codex via ConPTY
                # as Escape (interrupt) followed by literal prompt text.
                data = CODEX_COLOR_REPLY.sub("", data)
                if not data:
                    return
            if human and data and not report:
                with session.lock:
                    session.pending_input = data not in ("\x03", "\x15")
                    session.input_revision += 1
                    if data.endswith(("\r", "\n")):
                        session.submitted_revision = session.input_revision
            if not human and data != "\r":
                # A cancelled paste remains in the TUI until explicitly submitted or cleared.
                with session.lock:
                    if session.pending_input:
                        raise RuntimeError("主会话有未提交输入")
                    session.pending_input = True
            session.terminal.write(data)
            if not human and data == "\r":
                with session.lock:
                    session.pending_input = False
        with session.lock:
            session.last_output_ts = time.monotonic()
            if session.status != "exited" and not session.hook_driven:
                session.status = "running"

    def submit_line(
        self,
        session_id: str,
        text: str,
        *,
        enter_delay: float | None = None,
        retry_enter_interval: float = 1.5,
        max_enter_retries: int = 2,
        expected_input: int | None = None,
        wait_for_enter: bool = False,
    ) -> None:
        """Write text to PTY then send CR separately so TUI apps (e.g. Claude Ink) submit it.

        For hook-driven Claude sessions, monitors `prompt_submit_count` after sending CR and
        retries CR up to `max_enter_retries` times if the prompt appears stuck in the input box.
        """
        body = text.rstrip("\r\n")
        session = self.get_session(session_id)
        if session is None:
            raise KeyError(f"Session not found: {session_id}")
        with session.lock:
            if expected_input is not None and session.input_revision != expected_input:
                raise RuntimeError("终端输入已变化，已取消自动提交")
            if session.pending_input or session.status == "waiting":
                raise RuntimeError("主会话有未提交输入")
            input_revision = session.input_revision
            baseline_submits = session.prompt_submit_count
            track_hook_ack = session.profile.agent == "claude" and bool(session.hook_driven or session.hook_settings_file)

        if body:
            self.write_input(session_id, body, human=False, expected_input=input_revision)
        if text.endswith(("\r", "\n")):
            eff_delay = (
                enter_delay
                if enter_delay is not None
                # Codex on ConPTY buffers rapid keystrokes as a paste. An
                # early Enter inserts a newline instead of submitting it.
                else 0.85 if session.profile.agent == "codex"
                else (0.35 if len(body) >= 120 else 0.20)
            )

            if wait_for_enter:
                if session.terminal.stop_event.wait(eff_delay):
                    raise RuntimeError("Session stopped before submission")
                self.write_input(session_id, "\r", human=False, expected_input=input_revision)
                return

            def _press_enter_with_ack() -> None:
                if eff_delay > 0 and session.terminal.stop_event.wait(eff_delay):
                    return
                try:
                    self.write_input(session_id, "\r", human=False, expected_input=input_revision)
                except Exception:
                    return

                if not track_hook_ack or max_enter_retries <= 0 or retry_enter_interval <= 0:
                    return

                for _ in range(max_enter_retries):
                    if session.terminal.stop_event.wait(retry_enter_interval):
                        return
                    if session.compute_live_status() == "exited":
                        return
                    with session.lock:
                        if not session.hook_driven:
                            return
                        if session.prompt_submit_count > baseline_submits:
                            return
                        if session.status != "idle":
                            return
                    try:
                        self.write_input(session_id, "\r", human=False, expected_input=input_revision)
                    except Exception:
                        return

            threading.Thread(target=_press_enter_with_ack, daemon=True).start()

    def resize(self, session_id: str, cols: int, rows: int) -> None:
        session = self.get_session(session_id)
        if not session or session.compute_live_status() == "exited":
            return
        session.terminal.resize(cols, rows)

    def stop_session(self, session_id: str, *, closed_by_user: bool = True) -> bool:
        session = self.get_session(session_id)
        if not session:
            return False
        # Flush authoritative sessionId snapshot before terminating the Claude process.
        try:
            self.sync_session_from_pid_file(session, force_persist=True)
        except Exception:
            pass
        session.terminal.stop()
        if session.watcher and session.watcher is not threading.current_thread():
            session.watcher.join(timeout=2)
        if session.compute_live_status() != "exited":
            session.notify_exit()
        if (session.is_side_tab or session.draft_history) and session.spec_slug:
            with self._lock:
                slist = self._spec_side_sessions.get(session.spec_slug)
                if slist:
                    remaining = [sid for sid in slist if sid != session_id]
                    if remaining:
                        self._spec_side_sessions[session.spec_slug] = remaining
                    else:
                        self._spec_side_sessions.pop(session.spec_slug, None)
        try:
            self.bindings.record_status(
                session_id,
                "exited",
                ended=True,
                closed_by_user=True if closed_by_user else None,
            )
        except Exception:
            pass
        return True

    def close_all(self) -> None:
        self._shutting_down = True
        self._snapshot_stop.set()
        if self._snapshot_thread.ident is not None:
            self._snapshot_thread.join(timeout=2)
        try:
            self.snapshot_all_sessions(force_persist=True)
        except Exception:
            pass
        with self._lock:
            live_sids = [
                sid
                for sid, sess in self._sessions.items()
                if sess.compute_live_status() != "exited"
            ]
        for sid in live_sids:
            try:
                self.stop_session(sid, closed_by_user=False)
            except OSError:
                logging.getLogger(__name__).error("Unable to stop terminal %s during shutdown", sid)
        # An independently exited process may still be committing its last update.
        for session in list(self._sessions.values()):
            session.terminal.wait()
            if session.watcher and session.watcher is not threading.current_thread():
                session.watcher.join(timeout=2)
