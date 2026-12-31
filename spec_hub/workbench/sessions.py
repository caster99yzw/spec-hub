"""Concurrent Claude Code and Codex sessions, workflow events and terminal replay."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from spec_hub.agents import codex
from spec_hub.agents.settings import Profile, binding, load_settings
from spec_hub.storage import SQLiteStore, utc_now_iso
from spec_hub.verifies import VERIFY_OUTPUT_DIR_ENV

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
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
VALID_SESSION_STATUSES = ("running", "waiting", "idle", "exited")

_CLAUDE_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
)


_CLAUDE_CONFIG_LOCK = threading.Lock()


def _claude_project_config_key(cwd: str) -> str:
    """Normalize `cwd` to the POSIX-slash absolute path key Claude CLI uses in `~/.claude.json`."""
    norm = os.path.normpath(os.path.abspath(cwd))
    if sys.platform == "win32":
        norm = norm.replace("\\", "/")
        if len(norm) >= 2 and norm[1] == ":":
            norm = norm[0].upper() + norm[1:]
    if len(norm) > 1 and not (len(norm) == 3 and norm[1:3] == ":/"):
        norm = norm.rstrip("/")
    return norm


def _ensure_claude_workspace_trusted(
    cwd: str,
    *,
    claude_json_path: str | Path | None = None,
) -> bool:
    """Ensure `cwd` has `hasTrustDialogAccepted = True` in `~/.claude.json`.

    Prevents newly registered projects, worktrees, or nested repositories from
    blocking on Claude CLI's first-run interactive trust dialog when launched inside
    the Spec Hub workbench.

    Returns True if `~/.claude.json` was created or updated, False otherwise.
    Best-effort: never raises on malformed JSON or I/O errors.
    """
    cfg_path = (
        Path(claude_json_path)
        if claude_json_path is not None
        else Path(os.path.expanduser("~")) / ".claude.json"
    )
    target_key = _claude_project_config_key(cwd)
    if not target_key:
        return False

    with _CLAUDE_CONFIG_LOCK:
        data: dict[str, Any]
        if cfg_path.is_file():
            try:
                raw = cfg_path.read_text(encoding="utf-8")
                parsed = json.loads(raw) if raw.strip() else {}
            except (OSError, ValueError, TypeError):
                return False
            if not isinstance(parsed, dict):
                return False
            data = parsed
        else:
            data = {}

        projects = data.get("projects")
        if not isinstance(projects, dict):
            projects = {}
            data["projects"] = projects

        changed = False
        matched_keys: list[str] = []
        if sys.platform == "win32":
            target_lower = target_key.lower()
            for existing_key in list(projects.keys()):
                if not isinstance(existing_key, str):
                    continue
                if existing_key.replace("\\", "/").rstrip("/").lower() == target_lower:
                    matched_keys.append(existing_key)
        elif target_key in projects:
            matched_keys.append(target_key)

        if target_key not in matched_keys:
            matched_keys.append(target_key)

        for key in matched_keys:
            entry = projects.get(key)
            if not isinstance(entry, dict):
                entry = {}
                projects[key] = entry
                changed = True
            if entry.get("hasTrustDialogAccepted") is not True:
                entry["hasTrustDialogAccepted"] = True
                changed = True

        if not changed:
            return False

        tmp_path: str | None = None
        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=".claude.json.spechub-",
                suffix=".tmp",
                dir=str(cfg_path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
            os.replace(tmp_path, str(cfg_path))
            return True
        except OSError:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False


def _claude_project_slug(cwd: str) -> str:
    """Encode a working directory the same way Claude CLI names `~/.claude/projects/<slug>`."""
    norm = os.path.normpath(os.path.abspath(cwd))
    return re.sub(r"[^A-Za-z0-9]", "-", norm)


def _claude_session_transcript_exists(session_uuid: str, cwd: str | None = None) -> bool:
    """Check if Claude CLI has persisted a transcript file for this session UUID.

    When `cwd` is provided, checks the cwd-specific project directory first so
    `claude --resume <uuid>` is never invoked for a transcript belonging to a
    different working directory.
    """
    if not session_uuid:
        return False
    projects_dir = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    if not os.path.isdir(projects_dir):
        return False
    target_name = f"{session_uuid}.jsonl"

    if cwd:
        expected_dir = os.path.join(projects_dir, _claude_project_slug(cwd))
        if os.path.isdir(expected_dir):
            return os.path.isfile(os.path.join(expected_dir, target_name))
        # On Windows drive-letter casing can differ; match case-insensitively before falling back.
        expected_lower = _claude_project_slug(cwd).lower()
        try:
            for entry in os.scandir(projects_dir):
                if entry.is_dir() and entry.name.lower() == expected_lower:
                    return os.path.isfile(os.path.join(entry.path, target_name))
        except OSError:
            return False
        return False

    try:
        for entry in os.scandir(projects_dir):
            if entry.is_dir():
                if os.path.isfile(os.path.join(entry.path, target_name)):
                    return True
    except OSError:
        return False
    return False


def _read_claude_pid_session_file(pid: int | None) -> dict[str, Any] | None:
    """Read Claude CLI's authoritative per-PID metadata at `~/.claude/sessions/<pid>.json`.

    Claude CLI updates this file immediately whenever the user switches sessions
    interactively (e.g. `/resume`, `/clear`, `/compact`) — even when `SessionStart`
    hooks do not re-fire.
    """
    if not pid:
        return None
    p = os.path.join(os.path.expanduser("~"), ".claude", "sessions", f"{int(pid)}.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _build_claude_hook_settings_file() -> str:
    """Write a temporary Claude `--settings` JSON file wiring official hooks to `hook_bridge.py`."""
    bridge_path = str((Path(__file__).resolve().parent / "hook_bridge.py").resolve())
    python_exe = sys.executable or "python"
    cmd = f'"{python_exe}" "{bridge_path}"'

    hooks_cfg: dict[str, list[dict[str, Any]]] = {}
    for ev in _CLAUDE_HOOK_EVENTS:
        entry: dict[str, Any] = {
            "hooks": [{"type": "command", "command": cmd, "timeout": 3}],
        }
        if ev in ("PreToolUse", "PostToolUse", "PermissionRequest", "Notification"):
            entry["matcher"] = "*"
        hooks_cfg[ev] = [entry]

    fd, tmp_path = tempfile.mkstemp(prefix="spechub-claude-hooks-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"hooks": hooks_cfg}, fh, ensure_ascii=False)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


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
    pty: Any
    profile: Profile = Profile(agent="claude")
    role: str = "main"
    thread_id: str | None = None
    document: Path | None = None
    document_state: tuple[int, int] | None = None
    label: str = ""
    output_dir: str | None = None
    report_path: str | None = None
    terminal_log_path: str | None = None
    claude_session_id: str | None = None
    transcript_path: str | None = None
    resumed: bool = False
    cols: int = 120
    rows: int = 32
    status: str = "running"
    hook_driven: bool = False
    active_tool: str | None = None
    active_subagents: set[str] = field(default_factory=set)
    last_hook_event: str | None = None
    hook_settings_file: str | None = None
    stop_report_reminded: bool = False
    _log_fh: Any = field(default=None, repr=False)
    last_output_ts: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    ring_buffer: collections.deque[tuple[int, str]] = field(
        default_factory=lambda: collections.deque(maxlen=20_000)
    )
    output_seq: int = 0
    buffer_chars: int = 0
    max_buffer_chars: int = 2_000_000
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    ready_event: threading.Event = field(default_factory=threading.Event)
    on_turn_end: Callable | None = field(default=None, repr=False)
    prompt_submit_count: int = 0
    reader_thread: threading.Thread | None = None
    loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_verify(self) -> bool:
        return self.mode == "verify"

    @property
    def is_side_tab(self) -> bool:
        """True for extra per-spec tabs (`verify`, `chat`) that never overwrite the main session."""
        return self.mode in ("verify", "chat")

    @property
    def has_active_subagents(self) -> bool:
        with self.lock:
            return bool(self.active_subagents)

    def _broadcast(self, event: dict[str, Any] | None) -> None:
        with self.lock:
            subs = list(self.subscribers)
            loop = self.loop
        if loop and not loop.is_closed():
            for q in subs:
                loop.call_soon_threadsafe(self._safe_put, q, event)

    def append_output(self, chunk: str) -> None:
        if not chunk:
            return
        with self.lock:
            self.output_seq += 1
            seq = self.output_seq
            self.ring_buffer.append((seq, chunk))
            self.buffer_chars += len(chunk)
            while self.buffer_chars > self.max_buffer_chars and len(self.ring_buffer) > 1:
                _, dropped = self.ring_buffer.popleft()
                self.buffer_chars -= len(dropped)
            self.last_output_ts = time.monotonic()
            clean_text: str | None = None
            if self._log_fh is not None:
                clean_text = ANSI_ESCAPE_RE.sub("", chunk).replace("\r\n", "\n")
                try:
                    self._log_fh.write(clean_text)
                    self._log_fh.flush()
                except OSError:
                    pass
            # Only use heuristic text scanning when official Claude hooks are not active.
            if self.status != "exited" and not self.hook_driven:
                clean = (clean_text if clean_text is not None else ANSI_ESCAPE_RE.sub("", chunk)).lower()
                self.status = (
                    "waiting" if any(h in clean for h in WAITING_HINTS) else "running"
                )
        self._broadcast({"type": "output", "data": chunk, "seq": seq})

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
                report_missing = False
                if (
                    self.is_verify
                    and self.report_path
                    and not self.stop_report_reminded
                    and not stop_hook_active
                ):
                    try:
                        report_ok = (
                            os.path.isfile(self.report_path)
                            and os.path.getsize(self.report_path) > 0
                        )
                    except OSError:
                        report_ok = False
                    if not report_ok:
                        report_missing = True
                        self.stop_report_reminded = True
                        self.status = "running"
                        hook_output = {
                            "decision": "block",
                            "reason": (
                                "请先将本次验证的结论报告（总体结论 Pass/Fail、关键指标/问题与产物路径）"
                                f"写入 `{self.report_path}`，然后再结束回复。"
                            ),
                        }
                if not report_missing:
                    # Keep session running while background subagents are still active.
                    self.status = "running" if self.active_subagents else "idle"
                self.active_tool = None
            elif event_name == "SessionEnd":
                # Interactive `/clear` or `/resume` fires SessionEnd while the PTY
                # process stays alive and immediately follows with SessionStart.
                # Only treat SessionEnd as exited when the PTY process is actually gone.
                pty_alive = False
                try:
                    pty_alive = bool(self.pty and self.pty.isalive())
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

        self._broadcast(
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

    def snapshot_buffer(self) -> str:
        with self.lock:
            return "".join(chunk for _, chunk in self.ring_buffer)

    def snapshot_since(self, since_seq: int) -> tuple[str, int, bool]:
        """Return `(data, latest_seq, truncated)` for chunks strictly newer than `since_seq`.

        If `since_seq <= 0`, returns the full ring buffer with `truncated=False`.
        If `since_seq` is older than the earliest retained chunk, returns the full
        retained ring buffer with `truncated=True` so the client can reset and repaint.
        """
        with self.lock:
            latest = self.output_seq
            if since_seq <= 0:
                return "".join(chunk for _, chunk in self.ring_buffer), latest, False
            if since_seq >= latest or not self.ring_buffer:
                return "", latest, False
            earliest_seq = self.ring_buffer[0][0]
            if since_seq < earliest_seq - 1:
                return "".join(chunk for _, chunk in self.ring_buffer), latest, True
            chunks = [chunk for seq, chunk in self.ring_buffer if seq > since_seq]
            return "".join(chunks), latest, False

    def subscribe(
        self, loop: asyncio.AbstractEventLoop
    ) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        with self.lock:
            self.loop = loop
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self.lock:
            self.subscribers.discard(q)

    def notify_exit(self) -> None:
        settings_file: str | None = None
        log_fh: Any = None
        with self.lock:
            self.status = "exited"
            self.active_tool = None
            settings_file = self.hook_settings_file
            self.hook_settings_file = None
            log_fh = self._log_fh
            self._log_fh = None
        if log_fh is not None:
            try:
                log_fh.flush()
                log_fh.close()
            except OSError:
                pass
        if settings_file:
            try:
                os.unlink(settings_file)
            except OSError:
                pass
        self._broadcast(None)

    @staticmethod
    def _safe_put(
        q: asyncio.Queue[dict[str, Any] | None], item: dict[str, Any] | None
    ) -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(item)
            except Exception:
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
            "label": self.label,
            "output_dir": self.output_dir,
            "report_path": self.report_path,
            "terminal_log_path": self.terminal_log_path,
            "cwd": self.cwd,
            "status": self.compute_live_status(),
            "hook_driven": self.hook_driven,
            "active_tool": self.active_tool,
            "cols": self.cols,
            "rows": self.rows,
            "created_at": self.created_at,
        }


# Public name retained for integrations written before multi-agent support.
ClaudeSession = AgentSession


def _spawn_pty(
    spawn_cmd: str | list[str],
    *,
    cwd: str,
    dimensions: tuple[int, int],
    env: dict[str, str],
) -> Any:
    """Thin seam around ConPTY `PtyProcess.spawn` (replaceable by `FakePtyProcess` in unit tests)."""
    from winpty import PtyProcess

    return PtyProcess.spawn(spawn_cmd, cwd=cwd, dimensions=dimensions, env=env)


class SessionManager:
    """Manages multiple concurrent Claude CLI sessions with clean process teardown."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        on_session_end: Callable[[int, str], None] | None = None,
        on_session_stop: Callable[[AgentSession, dict[str, Any]], None] | None = None,
        on_user_prompt: Callable[[AgentSession, dict[str, Any]], None] | None = None,
    ) -> None:
        self.store = store
        self.on_session_end = on_session_end
        self.on_session_stop = on_session_stop
        self.on_user_prompt = on_user_prompt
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
        self._snapshot_thread.start()

    def _snapshot_loop(self) -> None:
        while not self._snapshot_stop.wait(2.0):
            try:
                self.snapshot_all_sessions()
            except Exception:
                pass

    def sync_session_from_pid_file(
        self, session: AgentSession, *, force_persist: bool = False
    ) -> str | None:
        """Sync authoritative `sessionId` from `~/.claude/sessions/<pid>.json` into memory and DB."""
        if session.profile.agent == "codex":
            return None
        pid = getattr(session.pty, "pid", None)
        meta = _read_claude_pid_session_file(pid)
        if not meta:
            return None
        real_sid = str(meta.get("sessionId") or "").strip()
        if not real_sid:
            return None

        changed = False
        with session.lock:
            if real_sid != session.claude_session_id:
                session.claude_session_id = real_sid
                changed = True
            cur_status = session.status
            cur_tool = session.active_tool

        if changed or force_persist:
            has_transcript = _claude_session_transcript_exists(real_sid, cwd=session.cwd)
            # Side-tab sessions (`verify`, `chat`) must never overwrite `specs.claude_session_id`.
            persist_to_spec = False if session.is_side_tab else bool(changed or has_transcript)
            try:
                self._record_claude_session_id(
                    session.session_id,
                    real_sid,
                    session.spec_slug,
                    persist_to_spec=persist_to_spec,
                    mode=session.mode,
                )
                if session.spec_id is not None:
                    self._record_spec_claude_session(
                        spec_id=session.spec_id,
                        claude_session_id=real_sid,
                        transcript_path=session.transcript_path,
                        mode=session.mode,
                        cwd=session.cwd,
                    )
            except Exception:
                pass
            if changed:
                session._broadcast(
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

    def _record_start(
        self,
        *,
        session_id: str,
        claude_session_id: str | None,
        spec_id: int | None,
        project_id: int | None,
        mode: str,
        label: str,
        cwd: str,
        output_dir: str | None = None,
    ) -> None:
        if project_id is None or mode == "reviewer":
            return
        with self.store.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions(
                    id, spec_id, project_id, mode, label, cwd, output_dir,
                    status, claude_session_id, started_at, ended_at, closed_by_user
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, NULL, 0)
                """,
                (
                    session_id,
                    spec_id,
                    project_id,
                    mode,
                    label,
                    cwd,
                    output_dir,
                    claude_session_id,
                    utc_now_iso(),
                ),
            )

    def _record_status(
        self,
        session_id: str,
        status: str,
        *,
        ended: bool = False,
        closed_by_user: bool | None = None,
    ) -> None:
        if status not in VALID_SESSION_STATUSES:
            return
        clauses = ["status = ?"]
        params: list[Any] = [status]
        if ended:
            clauses.append("ended_at = ?")
            params.append(utc_now_iso())
        if closed_by_user is not None:
            clauses.append("closed_by_user = ?")
            params.append(1 if closed_by_user else 0)
        params.append(session_id)
        with self.store.connect() as conn:
            conn.execute(
                f"UPDATE sessions SET {', '.join(clauses)} WHERE id = ?",
                tuple(params),
            )

    def mark_session_closed_by_user(self, session_id: str) -> None:
        with self.store.connect() as conn:
            conn.execute("UPDATE sessions SET closed_by_user = 1 WHERE id = ?", (session_id,))

    def mark_spec_verify_sessions_closed(self, spec_id: int) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE sessions SET closed_by_user = 1 WHERE spec_id = ? AND mode = 'verify'",
                (spec_id,),
            )

    def _reviewer_state_path(self) -> Path:
        return self.store.paths.data_dir / "reviewer_state.json"

    def get_saved_reviewer_session_id(self) -> str | None:
        """Read persisted Reviewer Persona Claude session UUID from `data/reviewer_state.json`."""
        p = self._reviewer_state_path()
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                csid = str(data.get("claude_session_id") or "").strip()
                return csid or None
        except (OSError, ValueError, TypeError):
            pass
        return None

    def save_reviewer_session_id(self, claude_session_id: str | None) -> None:
        """Persist Reviewer Persona Claude session UUID independently of `specs` table."""
        p = self._reviewer_state_path()
        csid = (claude_session_id or "").strip()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(
                    {
                        "claude_session_id": csid or None,
                        "updated_at": utc_now_iso(),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def resolve_resumable_reviewer_session_id(self, cwd: str) -> str | None:
        """Return saved Reviewer Claude session UUID only if its transcript actually exists on disk."""
        saved = self.get_saved_reviewer_session_id()
        if saved and _claude_session_transcript_exists(saved, cwd=cwd):
            return saved
        return None

    def _record_claude_session_id(
        self,
        session_id: str,
        claude_session_id: str,
        spec_slug: str | None,
        *,
        persist_to_spec: bool = False,
        mode: str | None = None,
    ) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE sessions SET claude_session_id = ? WHERE id = ?",
                (claude_session_id, session_id),
            )
            if persist_to_spec and spec_slug and mode != "reviewer":
                conn.execute(
                    "UPDATE specs SET claude_session_id = ? WHERE slug = ?",
                    (claude_session_id, spec_slug),
                )
        if persist_to_spec and mode == "reviewer":
            self.save_reviewer_session_id(claude_session_id)

    def _record_spec_claude_session(
        self,
        *,
        spec_id: int,
        claude_session_id: str,
        transcript_path: str | None = None,
        mode: str = "",
        cwd: str = "",
    ) -> None:
        csid = (claude_session_id or "").strip()
        if not csid:
            return
        now = utc_now_iso()
        tpath = (transcript_path or "").strip()
        with self.store.connect() as conn:
            conn.execute(
                """
                INSERT INTO spec_claude_sessions(
                    spec_id, claude_session_id, transcript_path, mode, cwd,
                    first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(spec_id, claude_session_id) DO UPDATE SET
                    transcript_path = CASE
                        WHEN excluded.transcript_path != '' THEN excluded.transcript_path
                        ELSE spec_claude_sessions.transcript_path
                    END,
                    mode = CASE
                        WHEN excluded.mode != '' THEN excluded.mode
                        ELSE spec_claude_sessions.mode
                    END,
                    cwd = CASE
                        WHEN excluded.cwd != '' THEN excluded.cwd
                        ELSE spec_claude_sessions.cwd
                    END,
                    last_seen_at = excluded.last_seen_at
                """,
                (spec_id, csid, tpath, mode or "", cwd or "", now, now),
            )

    def _notify_session_end(self, spec_id: int | None, claude_session_id: str | None) -> None:
        if self.on_session_end is None or spec_id is None or not claude_session_id:
            return
        try:
            self.on_session_end(spec_id, claude_session_id)
        except Exception:
            pass

    def _notify_session_stop(self, session: AgentSession, payload: dict[str, Any]) -> None:
        if self.on_session_stop is None or session.is_side_tab:
            return
        try:
            self.on_session_stop(session, payload)
        except Exception:
            pass

    def _notify_user_prompt(self, session: AgentSession, payload: dict[str, Any]) -> None:
        if self.on_user_prompt is None or session.is_side_tab:
            return
        try:
            self.on_user_prompt(session, payload)
        except Exception:
            pass

    def resolve_resumable_claude_session_id(
        self,
        *,
        spec_id: int | None,
        saved_csid: str | None,
        cwd: str,
    ) -> str | None:
        """Return the latest Claude session UUID for this spec that actually has a transcript in `cwd`."""
        if saved_csid and _claude_session_transcript_exists(saved_csid, cwd=cwd):
            return saved_csid
        if spec_id is None:
            return None
        with self.store.connect() as conn:
            rows = conn.execute(
                """
                SELECT claude_session_id
                FROM sessions
                WHERE spec_id = ?
                  AND mode IN ('create', 'implement')
                  AND claude_session_id IS NOT NULL
                  AND claude_session_id != ''
                ORDER BY started_at DESC
                LIMIT 30
                """,
                (spec_id,),
            ).fetchall()
        seen: set[str] = set()
        for r in rows:
            cand = str(r["claude_session_id"]).strip()
            if not cand or cand in seen:
                continue
            seen.add(cand)
            if _claude_session_transcript_exists(cand, cwd=cwd):
                return cand
        return None

    def handle_claude_hook(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Process an official Claude Code hook callback and persist authoritative state."""
        session = self.get_session(session_id)
        if not session:
            return {"ok": False, "error": "session_not_found"}
        if session.profile.agent == "codex":
            return {"ok": False, "error": "not_claude"}
        event_name = str(payload.get("hook_event_name") or payload.get("event") or "").strip()
        result = session.apply_hook_event(payload)
        try:
            self._record_status(
                session_id,
                result["status"],
                ended=(result["status"] == "exited"),
            )
            csid = str(result.get("claude_session_id") or "").strip()
            if csid:
                # Always append-only record into `spec_claude_sessions` so `/clear` never loses prior UUIDs.
                if session.spec_id is not None:
                    self._record_spec_claude_session(
                        spec_id=session.spec_id,
                        claude_session_id=csid,
                        transcript_path=session.transcript_path,
                        mode=session.mode,
                        cwd=session.cwd,
                    )
                # Only overwrite `specs.claude_session_id` once the session actually has
                # real conversation activity or a persisted transcript on disk, so opening
                # an empty session and closing it never clobbers a prior resumable session.
                has_transcript = (
                    (bool(session.transcript_path) and os.path.isfile(session.transcript_path))
                    or _claude_session_transcript_exists(csid, cwd=session.cwd)
                )
                has_activity = event_name in ("UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse")
                persist_to_spec = (
                    False
                    if session.is_side_tab
                    else bool(
                        has_activity
                        or has_transcript
                        or (event_name == "SessionStart" and bool(result.get("sid_changed")))
                    )
                )
                if result.get("sid_changed") or persist_to_spec:
                    self._record_claude_session_id(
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
            if event_name == "Stop" and session.on_turn_end and result["status"] == "idle":
                session.on_turn_end(session, payload)
            if event_name == "UserPromptSubmit" and not session.is_side_tab:
                self._notify_user_prompt(session, payload)
            if (
                event_name == "Stop"
                and not session.is_side_tab
                and result.get("status") == "idle"
                and "hook_output" not in result
            ):
                self._notify_session_stop(session, payload)
        except Exception:
            pass
        return {"ok": True, **result}

    def _bind(self, session: AgentSession) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO agent_bindings(session_id, slug, cwd, role, profile, thread_id)
                   VALUES(?,?,?,?,?,?)""",
                (session.session_id, session.spec_slug, session.cwd, session.role,
                 session.profile.model_dump_json(), session.thread_id),
            )

    @staticmethod
    def _document_state(path: Path | None) -> tuple[int, int] | None:
        if path is not None:
            try:
                stat = path.stat()
                return stat.st_mtime_ns, stat.st_size
            except OSError:
                pass
        return None

    def _follow_codex(self, session: AgentSession, rollout: codex.Rollout) -> None:
        while not session.stop_event.wait(0.35) and session.pty.isalive():
            try:
                for event, payload in rollout.events():
                    self._codex_event(session, event, payload)
            except (OSError, ValueError, KeyError):
                logging.getLogger(__name__).exception("Cannot read Codex rollout")
                session.stop_event.wait(2)

    def _codex_event(self, session: AgentSession, event: str, payload: dict[str, Any]) -> None:
        if session.stop_event.is_set():
            return
        if event == "ThreadPersisted":
            session.thread_id = payload["thread_id"]
            session.transcript_path = payload["path"]
            self._bind(session)
            if session.spec_id is not None and not session.is_side_tab:
                self._record_spec_claude_session(
                    spec_id=session.spec_id, claude_session_id="codex-" + session.thread_id,
                    transcript_path=session.transcript_path, mode=session.mode, cwd=session.cwd,
                )
            return
        # A shell command can update a central Spec outside the worktree diff.
        if event == "Stop":
            current = self._document_state(session.document)
            if session.document_state != current:
                payload["mutated"] = True
            session.document_state = current
        result = session.apply_hook_event({"event": event, **payload})
        self._record_status(session.session_id, result["status"])
        if event == "Stop" and "hook_output" in result and not payload.get("interrupted"):
            self.submit_line(session.session_id, result["hook_output"]["reason"] + "\r")
        if event == "Stop" and session.on_turn_end:
            session.on_turn_end(session, payload)
        if session.is_side_tab or session.mode == "reviewer":
            return
        if event == "UserPromptSubmit":
            self._notify_user_prompt(session, payload)
        elif event == "Stop":
            self._notify_session_stop(session, payload)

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
        output_dir: str | Path | None = None,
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
            thread_id = previous["thread_id"]
        elif command:
            profile = Profile(agent="codex" if Path(command).stem.lower() == "codex" else "claude")
        elif resume and claude_session_id and not profile:
            profile = Profile(agent="claude")
        profile = profile or load_settings(self.store).resolve(role)
        is_codex = profile.agent == "codex"
        base_cmd = command or shutil.which(profile.agent)
        if not base_cmd:
            raise FileNotFoundError(f"未找到 {profile.agent}，请检查 PATH 或 Agent 设置")
        if not os.path.isdir(cwd):
            raise FileNotFoundError(f"Session cwd does not exist: {cwd}")

        cols = max(20, min(int(cols or 120), 400))
        rows = max(5, min(int(rows or 32), 150))
        session_id = uuid.uuid4().hex[:12]

        # Attach deterministic Claude session UUID so next open can `--resume <uuid>`.
        # Chat tabs always launch fresh; verify tabs can `--resume` when explicitly restoring a prior verify tab.
        is_claude_bin = "claude" in os.path.basename(base_cmd).lower()
        eff_claude_sid = claude_session_id if not is_codex and (not is_side_tab or mode == "verify") else None
        did_resume = False
        hook_settings_file: str | None = None
        spawn_cmd: str | list[str] = base_cmd
        if is_claude_bin:
            _ensure_claude_workspace_trusted(cwd)
            if resume and mode == "verify":
                resumable_sid = (
                    eff_claude_sid
                    if (
                        eff_claude_sid
                        and _claude_session_transcript_exists(eff_claude_sid, cwd=cwd)
                    )
                    else None
                )
            elif resume and mode == "reviewer":
                resumable_sid = self.resolve_resumable_reviewer_session_id(cwd)
            elif resume and not is_side_tab:
                resumable_sid = self.resolve_resumable_claude_session_id(
                    spec_id=spec_id,
                    saved_csid=eff_claude_sid,
                    cwd=cwd,
                )
            else:
                resumable_sid = None
            if resumable_sid:
                eff_claude_sid = resumable_sid
                spawn_cmd = [base_cmd, "--resume", eff_claude_sid]
                did_resume = True
            else:
                eff_claude_sid = str(uuid.uuid4())
                spawn_cmd = [base_cmd, "--session-id", eff_claude_sid]

            spawn_cmd.extend(profile.cli_args())
            eff_hook_base = (hook_base_url or self.server_base_url or "").rstrip("/")
            if eff_hook_base:
                try:
                    hook_settings_file = _build_claude_hook_settings_file()
                    spawn_cmd.extend(["--settings", hook_settings_file])
                except Exception:
                    hook_settings_file = None

            if append_system_prompt:
                spawn_cmd.extend(["--append-system-prompt", append_system_prompt])
        else:
            eff_hook_base = ""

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

        resolved_output_dir: str | None = None
        report_path: str | None = None
        terminal_log_path: str | None = None
        log_fh: Any = None
        if output_dir is not None:
            out_path = Path(output_dir).expanduser().resolve()
            out_path.mkdir(parents=True, exist_ok=True)
            resolved_output_dir = str(out_path)
            report_path = str(out_path / "report.md")
            terminal_log_path = str(out_path / "terminal.log")
            env[VERIFY_OUTPUT_DIR_ENV] = resolved_output_dir
            try:
                log_fh = open(terminal_log_path, "a", encoding="utf-8", errors="replace")
            except OSError:
                log_fh = None

        if extra_env:
            for k, v in extra_env.items():
                env[str(k)] = str(v)

        # Allow installed lifecycle plugins to contribute session environment variables
        from spec_hub.plugins import HookDispatcher

        hook_results = HookDispatcher(self.store.paths).dispatch(
            event="before_session_start",
            spec={"slug": spec_slug or "", "project": project_name},
            project={"id": project_id, "name": project_name, "root_path": cwd},
            changes={"mode": mode, "label": label, "command": base_cmd, "cwd": cwd},
        )
        for hr in hook_results:
            if hr.get("ok") and isinstance(hr.get("env"), dict):
                for k, v in hr["env"].items():
                    env.setdefault(str(k), str(v))

        try:
            if is_codex:
                thread_id = thread_id if resume else None
                did_resume = bool(thread_id)
                rollout = codex.Rollout(env, session_id, thread_id)
                spawn_cmd = [codex.executable(base_cmd), "--no-daemon"]
                if thread_id:
                    spawn_cmd.extend(["resume", thread_id])
                spawn_cmd.extend(profile.cli_args())
                if append_system_prompt:
                    spawn_cmd.extend(["-c", "developer_instructions=" + json.dumps(
                        append_system_prompt, ensure_ascii=False)])
                if initial_input:
                    spawn_cmd.extend(["--", initial_input.rstrip("\r\n")])
            pty = _spawn_pty(spawn_cmd, cwd=cwd, dimensions=(rows, cols), env=env)
        except Exception:
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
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
            output_dir=resolved_output_dir,
            report_path=report_path,
            terminal_log_path=terminal_log_path,
            cwd=cwd,
            command=base_cmd,
            pty=pty,
            on_turn_end=on_turn_end,
            profile=profile,
            role=role,
            thread_id=thread_id if is_codex else None,
            transcript_path=str(rollout.path) if is_codex and rollout.path else None,
            claude_session_id=eff_claude_sid,
            resumed=did_resume,
            cols=cols,
            rows=rows,
            hook_settings_file=hook_settings_file,
            _log_fh=log_fh,
        )
        self._record_start(
            session_id=session_id,
            claude_session_id=eff_claude_sid,
            spec_id=spec_id,
            project_id=project_id,
            mode=mode,
            label=label,
            cwd=cwd,
            output_dir=resolved_output_dir,
        )
        if (not is_codex and is_claude_bin) or did_resume:
            self._bind(session)
        if is_codex:
            if spec_id is not None and not is_side_tab:
                with self.store.connect() as conn:
                    doc = conn.execute("SELECT file_path FROM specs WHERE id=?", (spec_id,)).fetchone()
                    if doc:
                        session.document = Path(doc["file_path"])
                        session.document_state = self._document_state(session.document)
            session.apply_hook_event({"event": "SessionStart"})
        if spec_id is not None and eff_claude_sid:
            try:
                self._record_spec_claude_session(
                    spec_id=spec_id,
                    claude_session_id=eff_claude_sid,
                    mode=mode,
                    cwd=cwd,
                )
            except Exception:
                pass

        t = threading.Thread(
            target=self._reader_loop,
            args=(session,),
            name=f"spechub-pty-{session_id}",
            daemon=True,
        )
        session.reader_thread = t
        with self._lock:
            self._sessions[session_id] = session
            if spec_slug:
                if is_side_tab:
                    self._spec_side_sessions.setdefault(spec_slug, []).append(session_id)
                else:
                    self._spec_session_index[spec_slug] = session_id
        t.start()

        if is_codex:
            threading.Thread(target=self._follow_codex, args=(session, rollout),
                             name=f"spechub-codex-{session_id}", daemon=True).start()
        elif initial_input:
            expect_hook_ready = bool(hook_settings_file)

            def _send_when_ready() -> None:
                if expect_hook_ready:
                    # Wait for Claude CLI SessionStart hook (ConPTY cold start takes 2-5s on Windows);
                    # fall back after 8s so non-hook or slow environments never hang silently.
                    session.ready_event.wait(timeout=8.0)
                    time.sleep(0.25)
                else:
                    time.sleep(0.35)
                if session.compute_live_status() != "exited":
                    try:
                        self.submit_line(session_id, initial_input)
                    except Exception:
                        pass

            threading.Thread(target=_send_when_ready, daemon=True).start()

        return session

    def _reader_loop(self, session: AgentSession) -> None:
        pty = session.pty
        try:
            while not session.stop_event.is_set():
                try:
                    data = pty.read(4096)
                except (EOFError, OSError):
                    break
                if not data:
                    if not pty.isalive():
                        break
                    time.sleep(0.02)
                    continue
                session.append_output(data)
        finally:
            session.notify_exit()
            try:
                if session.on_turn_end:
                    session.on_turn_end(session, {"interrupted": True})
                self._record_status(session.session_id, "exited", ended=True)
                if session.spec_id is not None and session.claude_session_id:
                    self._record_spec_claude_session(
                        spec_id=session.spec_id,
                        claude_session_id=session.claude_session_id,
                        transcript_path=session.transcript_path,
                        mode=session.mode,
                        cwd=session.cwd,
                    )
                if (
                    not session.is_side_tab
                    and session.spec_slug
                    and session.claude_session_id
                    and _claude_session_transcript_exists(session.claude_session_id, cwd=session.cwd)
                ):
                    self._record_claude_session_id(
                        session.session_id,
                        session.claude_session_id,
                        session.spec_slug,
                        persist_to_spec=True,
                        mode=session.mode,
                    )
            except Exception:
                pass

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

    def write_input(self, session_id: str, data: str) -> None:
        session = self.get_session(session_id)
        if not session:
            raise KeyError(f"Session '{session_id}' not found")
        if session.compute_live_status() == "exited":
            raise RuntimeError(f"Session '{session_id}' has already exited")
        session.pty.write(data)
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
            baseline_submits = session.prompt_submit_count
            track_hook_ack = session.profile.agent == "claude" and bool(session.hook_driven or session.hook_settings_file)

        if body:
            self.write_input(session_id, body)
        if text.endswith(("\r", "\n")):
            eff_delay = (
                enter_delay
                if enter_delay is not None
                # Codex on ConPTY buffers rapid keystrokes as a paste. An
                # early Enter inserts a newline instead of submitting it.
                else 0.85 if session.profile.agent == "codex"
                else (0.35 if len(body) >= 120 else 0.20)
            )

            def _press_enter_with_ack() -> None:
                if eff_delay > 0:
                    time.sleep(eff_delay)
                try:
                    self.write_input(session_id, "\r")
                except Exception:
                    return

                if not track_hook_ack or max_enter_retries <= 0 or retry_enter_interval <= 0:
                    return

                for _ in range(max_enter_retries):
                    time.sleep(retry_enter_interval)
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
                        self.write_input(session_id, "\r")
                    except Exception:
                        return

            threading.Thread(target=_press_enter_with_ack, daemon=True).start()

    def resize(self, session_id: str, cols: int, rows: int) -> None:
        session = self.get_session(session_id)
        if not session or session.compute_live_status() == "exited":
            return
        new_cols = max(20, min(cols, 400))
        new_rows = max(5, min(rows, 150))
        if session.cols == new_cols and session.rows == new_rows:
            return
        session.cols = new_cols
        session.rows = new_rows
        try:
            session.pty.setwinsize(session.rows, session.cols)
        except Exception:
            pass

    def list_resumable_verify_sessions(self, spec_id: int) -> list[dict[str, Any]]:
        return self.resumable_verify_by_spec([spec_id]).get(spec_id, [])

    def resumable_verify_by_spec(self, spec_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not spec_ids:
            return {}
        placeholders = ",".join("?" for _ in spec_ids)
        with self.store.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.id, s.spec_id, s.project_id, p.name AS project_name,
                       s.label, s.cwd, s.output_dir, s.claude_session_id, s.started_at, b.thread_id, b.profile
                FROM sessions s
                LEFT JOIN agent_bindings b ON b.session_id=s.id
                JOIN projects p ON p.id = s.project_id
                WHERE s.spec_id IN ({placeholders})
                  AND s.mode = 'verify'
                  AND s.closed_by_user = 0
                  AND (s.claude_session_id != '' OR b.thread_id IS NOT NULL)
                ORDER BY s.started_at ASC, s.rowid ASC
                """,
                spec_ids,
            ).fetchall()

        with self._lock:
            live_csids = {
                (s.spec_id, s.thread_id or s.claude_session_id)
                for s in self._sessions.values()
                if s.is_verify
                and s.compute_live_status() != "exited"
                and (s.thread_id or s.claude_session_id)
            }

        resumable: dict[int, list[dict[str, Any]]] = {}
        seen_csids = live_csids
        for r in rows:
            csid = str(r["thread_id"] or r["claude_session_id"] or "").strip()
            cwd = str(r["cwd"] or "")
            key = (r["spec_id"], csid)
            if not csid or key in seen_csids:
                continue
            if not cwd or not os.path.isdir(cwd):
                continue
            if not r["thread_id"] and not _claude_session_transcript_exists(csid, cwd=cwd):
                continue
            seen_csids.add(key)
            resumable.setdefault(r["spec_id"], []).append(
                {
                    "prior_session_id": str(r["id"]),
                    "spec_id": int(r["spec_id"]),
                    "project_id": int(r["project_id"]),
                    "project_name": str(r["project_name"]),
                    "label": str(r["label"] or ""),
                    "cwd": cwd,
                    "output_dir": str(r["output_dir"]) if r["output_dir"] else None,
                    "claude_session_id": r["claude_session_id"],
                    "thread_id": r["thread_id"],
                    "profile": r["profile"],
                }
            )
        return resumable

    def restore_verify_sessions_for_spec(
        self,
        *,
        spec_id: int,
        spec_slug: str,
        command: str | None = None,
        cols: int = 120,
        rows: int = 32,
        hook_base_url: str | None = None,
    ) -> list[AgentSession]:
        """Re-spawn all unclosed, resumable `verify` tabs for a spec after workbench restart."""
        candidates = self.list_resumable_verify_sessions(spec_id)
        restored: list[AgentSession] = []
        for item in candidates:
            prior_id = item["prior_session_id"]
            try:
                sess = self.start_session(
                    project_id=item["project_id"],
                    project_name=item["project_name"],
                    cwd=item["cwd"],
                    mode="verify",
                    label=item["label"],
                    spec_id=spec_id,
                    spec_slug=spec_slug,
                    command=command,
                    claude_session_id=item["claude_session_id"],
                    thread_id=item["thread_id"],
                    profile=Profile.model_validate_json(item["profile"]) if item["profile"] else None,
                    resume=True,
                    reuse_existing=False,
                    cols=cols,
                    rows=rows,
                    hook_base_url=hook_base_url,
                    output_dir=item["output_dir"],
                )
            except Exception:
                continue
            # Retire the superseded DB row so a future restart restores only the new row.
            try:
                self.mark_session_closed_by_user(prior_id)
            except Exception:
                pass
            restored.append(sess)
        return restored

    def stop_session(self, session_id: str, *, closed_by_user: bool = True) -> bool:
        session = self.get_session(session_id)
        if not session:
            return False
        # Flush authoritative sessionId snapshot before terminating the Claude process.
        try:
            self.sync_session_from_pid_file(session, force_persist=True)
        except Exception:
            pass
        session.stop_event.set()
        try:
            if session.pty.isalive():
                session.pty.terminate(force=True)
        except Exception:
            try:
                session.pty.close(force=True)
            except Exception:
                pass
        # The reader flushes the last status to SQLite in its finally block.
        reader = session.reader_thread
        if reader and reader is not threading.current_thread():
            reader.join(timeout=2)
        if session.compute_live_status() != "exited":
            session.notify_exit()
        if session.is_side_tab and session.spec_slug:
            with self._lock:
                slist = self._spec_side_sessions.get(session.spec_slug)
                if slist:
                    remaining = [sid for sid in slist if sid != session_id]
                    if remaining:
                        self._spec_side_sessions[session.spec_slug] = remaining
                    else:
                        self._spec_side_sessions.pop(session.spec_slug, None)
        try:
            self._record_status(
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
            self.stop_session(sid, closed_by_user=False)
        # An independently exited process may still be committing its last update.
        for session in list(self._sessions.values()):
            reader = session.reader_thread
            if reader and reader.is_alive() and reader is not threading.current_thread():
                reader.join(timeout=2)
