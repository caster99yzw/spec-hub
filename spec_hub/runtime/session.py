"""Session state, provider-independent turns and terminal output events."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from spec_hub.runtime.settings import Profile

if TYPE_CHECKING:
    from spec_hub.runtime.terminal import TerminalProcess


@dataclass(frozen=True)
class AgentTurn:
    last_assistant_text: str = ""
    last_user_text: str = ""
    user_interrupted: bool = False
    mutated_in_turn: bool = False
    turn_id: str = ""
    # A Stop delivered before the final message is persisted can only identify its prompt.
    prompt_id: str = ""


ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
# xterm sends terminal replies and keystrokes over the same input channel.
# Match complete reports only: CSI also introduces history and editing keys.
CODEX_COLOR_REPLY = re.compile(r"\x1b\]1[01];rgb:[0-9a-fA-F/]+(?:\x07|\x1b\\)")
TERMINAL_REPORTS = re.compile(
    r"(?:\x1b\[(?:[IO]|\?(?:2004|9001);[0-4]\$y|\??\d+;\d+R|[?>]?[0-9;]+c|0n|<\d+;\d+;\d+[Mm])"
    r"|\x1b\](?:4;\d+|1[012]);rgb:[0-9a-fA-F/]+(?:\x07|\x1b\\))+"
)
WAITING_HINTS = (
    "allow",
    "approve",
    "confirm",
    "(y/n)",
    "[y/n]",
    "press enter",
    "do you want to",
    "permission",
)


class SessionOutput(Protocol):
    output_dir: str
    report_path: str
    terminal_log_path: str

    def prepare(self, env: dict[str, str]) -> None: ...
    def write(self, text: str) -> None: ...
    def close(self) -> None: ...
    def check_stop(self, stop_hook_active: bool) -> dict[str, str] | None: ...


@dataclass
class AgentSession:
    session_id: str
    spec_id: int | None
    spec_slug: str | None
    project_id: int | None
    project_name: str
    mode: str  # create | implement | verify | chat | reviewer
    cwd: str
    command: str
    terminal: TerminalProcess
    profile: Profile = Profile(agent="claude")
    role: str = "main"
    thread_id: str | None = None
    document: Path | None = None
    document_state: bytes | None = None
    label: str = ""
    output: SessionOutput | None = None
    watcher: threading.Thread | None = None
    claude_session_id: str | None = None
    transcript_path: str | None = None
    resumed: bool = False
    status: str = "running"
    hook_driven: bool = False
    active_tool: str | None = None
    active_subagents: set[str] = field(default_factory=set)
    last_hook_event: str | None = None
    hook_settings_file: str | None = None
    last_output_ts: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)
    ready_event: threading.Event = field(default_factory=threading.Event)
    on_turn_end: Callable | None = field(default=None, repr=False)
    prompt_submit_count: int = 0
    input_lock: threading.Lock = field(default_factory=threading.Lock)
    input_revision: int = 0
    pending_input: bool = False
    submitted_revision: int | None = None
    draft_history: bool = False
    recovery_version: int | None = None

    @property
    def is_side_tab(self) -> bool:
        """True for extra per-spec tabs (`verify`, `chat`) that never overwrite the main session."""
        return self.mode in ("verify", "chat")

    @property
    def has_active_subagents(self) -> bool:
        with self.lock:
            return bool(self.active_subagents)

    def publish(self, event: dict[str, Any]) -> None:
        self.terminal.stream.broadcast(event)

    def observe_output(self, chunk: str) -> None:
        with self.lock:
            self.last_output_ts = time.monotonic()
            waiting_for_prompt = self.profile.agent == "codex" and not self.ready_event.is_set()
            clean = ANSI_ESCAPE_RE.sub("", chunk) if self.output or not self.hook_driven or waiting_for_prompt else ""
            if waiting_for_prompt and ("›" in clean or clean.rstrip().endswith(">")):
                self.ready_event.set()
            if self.output:
                self.output.write(clean.replace("\r\n", "\n"))
            # Only use heuristic text scanning when official Claude hooks are not active.
            if self.status != "exited" and not self.hook_driven:
                clean = clean.lower()
                self.status = (
                    "waiting" if any(h in clean for h in WAITING_HINTS) else "running"
                )

    def apply_hook_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Update deterministic session state from an official Claude Code hook payload."""
        event_name = str(payload.get("hook_event_name") or payload.get("event") or "").strip()
        real_sid = str(payload.get("session_id") or "").strip() or None
        transcript = str(payload.get("transcript_path") or "").strip() or None
        tool_name = str(payload.get("tool_name") or "").strip() or None
        agent_id = str(payload.get("agent_id") or payload.get("subagent_id") or "").strip() or None
        notif_type = str(payload.get("notification_type") or "").strip().lower()
        end_reason = str(payload.get("reason") or "").strip().lower()

        sid_changed = False
        hook_output: dict[str, Any] | None = None
        stop_hook_active = bool(payload.get("stop_hook_active"))
        with self.lock:
            if self.status == "exited":
                return {"sid_changed": False, "status": "exited"}
            self.hook_driven = True
            if event_name:
                self.last_hook_event = event_name
            if real_sid and real_sid != self.claude_session_id:
                self.claude_session_id = real_sid
                self.transcript_path = None
                sid_changed = True
            if transcript:
                self.transcript_path = transcript

            if event_name == "SessionStart":
                self.status = "idle"
                self.active_tool = None
                self.active_subagents.clear()
                self.ready_event.set()
            elif event_name == "UserPromptSubmit":
                self.status = "running"
                self.active_tool = None
                # An earlier prompt can be acknowledged after the user starts a new draft.
                if self.submitted_revision == self.input_revision:
                    self.pending_input = False
                self.submitted_revision = None
                self.prompt_submit_count += 1
                self.ready_event.set()
            elif event_name == "PreToolUse":
                self.status = "running"
                self.active_tool = tool_name
            elif event_name == "PostToolUse":
                self.status = "running"
                self.active_tool = None
            elif event_name == "SubagentStart":
                self.active_subagents.add(agent_id or f"anon-{len(self.active_subagents) + 1}")
                self.status = "running"
            elif event_name == "SubagentStop":
                if agent_id:
                    self.active_subagents.discard(agent_id)
                elif self.active_subagents:
                    self.active_subagents.pop()
            elif event_name == "PermissionRequest":
                self.status = "waiting"
                self.active_tool = tool_name
            elif event_name == "Notification":
                if notif_type in ("permission_prompt", "elicitation_dialog"):
                    self.status = "waiting"
                elif notif_type == "idle_prompt":
                    self.status = "idle"
                    self.active_tool = None
            elif event_name == "Stop":
                # An aborted Codex turn must not consume the next completion's reminder.
                if self.output and not (self.profile.agent == "codex" and payload.get("interrupted")):
                    hook_output = self.output.check_stop(stop_hook_active)
                self.status = "running" if hook_output or self.active_subagents else "idle"
                self.active_tool = None
            elif event_name == "SessionEnd":
                # Interactive `/clear` or `/resume` fires SessionEnd while the PTY
                # process stays alive and immediately follows with SessionStart.
                # Only treat SessionEnd as exited when the PTY process is actually gone.
                pty_alive = False
                try:
                    pty_alive = self.terminal.is_alive()
                except Exception:
                    pty_alive = False
                if pty_alive or end_reason in ("clear", "resume", "compact"):
                    self.status = "idle"
                else:
                    self.status = "exited"
                self.active_tool = None
                self.active_subagents.clear()

            new_status = self.status
            cur_tool = self.active_tool
            cur_csid = self.claude_session_id

        self.publish(
            {
                "type": "status",
                "status": new_status,
                "active_tool": cur_tool,
                "claude_session_id": cur_csid,
                "hook_event": event_name,
            }
        )
        res: dict[str, Any] = {
            "sid_changed": sid_changed,
            "claude_session_id": cur_csid,
            "status": new_status,
            "active_tool": cur_tool,
        }
        if hook_output is not None:
            res["hook_output"] = hook_output
        return res

    def compute_live_status(self) -> str:
        with self.lock:
            if self.status == "exited":
                return "exited"
            if self.hook_driven:
                return self.status
            if self.status == "waiting":
                return "waiting"
            return "idle" if (time.monotonic() - self.last_output_ts) >= 2.5 else "running"

    def notify_exit(self) -> None:
        settings_file: str | None = None
        with self.lock:
            self.status = "exited"
            self.active_tool = None
            settings_file = self.hook_settings_file
            self.hook_settings_file = None
            if self.output:
                self.output.close()
            self.ready_event.set()
        if settings_file:
            try:
                os.unlink(settings_file)
            except OSError:
                pass

    def to_summary(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "claude_session_id": self.claude_session_id,
            **self.profile.model_dump(),
            "thread_id": self.thread_id,
            "transcript_path": self.transcript_path,
            "resumed": self.resumed,
            "spec_id": self.spec_id,
            "spec_slug": self.spec_slug,
            "project_id": self.project_id,
            "project": self.project_name,
            "mode": self.mode,
            "draft_history": self.draft_history,
            "recovery_version": self.recovery_version,
            "label": self.label,
            "output_dir": self.output.output_dir if self.output else None,
            "report_path": self.output.report_path if self.output else None,
            "terminal_log_path": self.output.terminal_log_path if self.output else None,
            "cwd": self.cwd,
            "status": self.compute_live_status(),
            "hook_driven": self.hook_driven,
            "active_tool": self.active_tool,
            "cols": self.terminal.cols,
            "rows": self.terminal.rows,
            "created_at": self.created_at,
        }
