"""Concurrent Claude CLI session management (Windows ConPTY + keep-alive ring buffer)."""

from __future__ import annotations

import asyncio
import collections
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from spec_hub.storage import SQLiteStore, utc_now_iso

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


@dataclass
class ClaudeSession:
    session_id: str
    spec_id: int | None
    spec_slug: str | None
    project_id: int
    project_name: str
    mode: str  # create | implement
    cwd: str
    command: str
    pty: Any
    claude_session_id: str | None = None
    resumed: bool = False
    cols: int = 120
    rows: int = 32
    status: str = "running"
    last_output_ts: float = field(default_factory=time.monotonic)
    created_at: float = field(default_factory=time.time)
    ring_buffer: collections.deque[str] = field(
        default_factory=lambda: collections.deque(maxlen=4000)
    )
    buffer_chars: int = 0
    max_buffer_chars: int = 256_000
    subscribers: set[asyncio.Queue[str | None]] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop_event: threading.Event = field(default_factory=threading.Event)
    reader_thread: threading.Thread | None = None
    loop: asyncio.AbstractEventLoop | None = None

    def append_output(self, chunk: str) -> None:
        if not chunk:
            return
        with self.lock:
            self.ring_buffer.append(chunk)
            self.buffer_chars += len(chunk)
            while self.buffer_chars > self.max_buffer_chars and len(self.ring_buffer) > 1:
                self.buffer_chars -= len(self.ring_buffer.popleft())
            self.last_output_ts = time.monotonic()
            if self.status != "exited":
                clean = ANSI_ESCAPE_RE.sub("", chunk).lower()
                self.status = (
                    "waiting" if any(h in clean for h in WAITING_HINTS) else "running"
                )
            subs = list(self.subscribers)
            loop = self.loop

        if loop and not loop.is_closed():
            for q in subs:
                loop.call_soon_threadsafe(self._safe_put, q, chunk)

    def compute_live_status(self) -> str:
        with self.lock:
            if self.status == "exited":
                return "exited"
            if self.status == "waiting":
                return "waiting"
            return "idle" if (time.monotonic() - self.last_output_ts) >= 2.5 else "running"

    def snapshot_buffer(self) -> str:
        with self.lock:
            return "".join(self.ring_buffer)

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[str | None]:
        q: asyncio.Queue[str | None] = asyncio.Queue(maxsize=512)
        with self.lock:
            self.loop = loop
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str | None]) -> None:
        with self.lock:
            self.subscribers.discard(q)

    def notify_exit(self) -> None:
        with self.lock:
            self.status = "exited"
            subs = list(self.subscribers)
            loop = self.loop
        if loop and not loop.is_closed():
            for q in subs:
                loop.call_soon_threadsafe(self._safe_put, q, None)

    @staticmethod
    def _safe_put(q: asyncio.Queue[str | None], item: str | None) -> None:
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
            "resumed": self.resumed,
            "spec_id": self.spec_id,
            "spec_slug": self.spec_slug,
            "project_id": self.project_id,
            "project": self.project_name,
            "mode": self.mode,
            "cwd": self.cwd,
            "status": self.compute_live_status(),
            "cols": self.cols,
            "rows": self.rows,
            "created_at": self.created_at,
        }


def _resolve_default_command() -> str:
    override = os.environ.get("SPECHUB_PTY_CMD")
    if override:
        return override
    return shutil.which("claude") or shutil.which("cmd.exe") or "cmd.exe"


def _claude_session_transcript_exists(session_uuid: str) -> bool:
    """Check if Claude CLI has persisted a transcript file for this session UUID.

    Claude CLI only creates `<uuid>.jsonl` after the first message is sent; calling
    `claude --resume <uuid>` before that exits immediately with "No conversation found".
    """
    if not session_uuid:
        return False
    projects_dir = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    if not os.path.isdir(projects_dir):
        return False
    target_name = f"{session_uuid}.jsonl"
    try:
        for entry in os.scandir(projects_dir):
            if entry.is_dir():
                if os.path.isfile(os.path.join(entry.path, target_name)):
                    return True
    except OSError:
        return False
    return False


class SessionManager:
    """Manages multiple concurrent Claude CLI sessions with clean process teardown."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self._sessions: dict[str, ClaudeSession] = {}
        self._spec_session_index: dict[str, str] = {}
        self._lock = threading.Lock()

    def _record_start(
        self,
        *,
        session_id: str,
        claude_session_id: str | None,
        spec_id: int | None,
        project_id: int,
        mode: str,
        cwd: str,
    ) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions(id, spec_id, project_id, mode, cwd, status, claude_session_id, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, 'running', ?, ?, NULL)
                """,
                (session_id, spec_id, project_id, mode, cwd, claude_session_id, utc_now_iso()),
            )

    def _record_status(self, session_id: str, status: str, *, ended: bool = False) -> None:
        if status not in VALID_SESSION_STATUSES:
            return
        with self.store.connect() as conn:
            if ended:
                conn.execute(
                    "UPDATE sessions SET status = ?, ended_at = ? WHERE id = ?",
                    (status, utc_now_iso(), session_id),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET status = ? WHERE id = ?",
                    (status, session_id),
                )

    def start_session(
        self,
        *,
        project_id: int,
        project_name: str,
        cwd: str,
        mode: str = "implement",
        spec_id: int | None = None,
        spec_slug: str | None = None,
        command: str | None = None,
        claude_session_id: str | None = None,
        resume: bool = False,
        initial_input: str | None = None,
        cols: int = 120,
        rows: int = 32,
        reuse_existing: bool = True,
    ) -> ClaudeSession:
        if reuse_existing and spec_slug:
            existing = self.get_session_for_spec(spec_slug)
            if existing and existing.compute_live_status() != "exited":
                if initial_input:
                    self.submit_line(existing.session_id, initial_input)
                return existing

        from winpty import PtyProcess

        base_cmd = command or _resolve_default_command()
        if not os.path.isdir(cwd):
            raise FileNotFoundError(f"Session cwd does not exist: {cwd}")

        # Attach deterministic Claude session UUID so next open can `--resume <uuid>`.
        # Only pass `--resume` if Claude actually persisted the transcript file on disk;
        # otherwise reuse `--session-id <uuid>` so it starts cleanly without immediate exit.
        is_claude_bin = "claude" in os.path.basename(base_cmd).lower()
        eff_claude_sid = claude_session_id
        did_resume = False
        spawn_cmd: str | list[str] = base_cmd
        if is_claude_bin:
            if resume and eff_claude_sid and _claude_session_transcript_exists(eff_claude_sid):
                spawn_cmd = [base_cmd, "--resume", eff_claude_sid]
                did_resume = True
            else:
                eff_claude_sid = eff_claude_sid or str(uuid.uuid4())
                spawn_cmd = [base_cmd, "--session-id", eff_claude_sid]

        env = os.environ.copy()
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("COLORTERM", "truecolor")
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)

        # Allow installed lifecycle plugins to contribute session environment variables
        from spec_hub.plugins import HookDispatcher

        hook_results = HookDispatcher(self.store.paths).dispatch(
            event="before_session_start",
            spec={"slug": spec_slug or "", "project": project_name},
            project={"id": project_id, "name": project_name, "root_path": cwd},
            changes={"mode": mode, "command": base_cmd, "cwd": cwd},
        )
        for hr in hook_results:
            if hr.get("ok") and isinstance(hr.get("env"), dict):
                for k, v in hr["env"].items():
                    env.setdefault(str(k), str(v))

        pty = PtyProcess.spawn(spawn_cmd, cwd=cwd, dimensions=(rows, cols), env=env)
        session_id = uuid.uuid4().hex[:12]

        session = ClaudeSession(
            session_id=session_id,
            spec_id=spec_id,
            spec_slug=spec_slug,
            project_id=project_id,
            project_name=project_name,
            mode=mode,
            cwd=cwd,
            command=base_cmd,
            pty=pty,
            claude_session_id=eff_claude_sid,
            resumed=did_resume,
            cols=cols,
            rows=rows,
        )
        self._record_start(
            session_id=session_id,
            claude_session_id=eff_claude_sid,
            spec_id=spec_id,
            project_id=project_id,
            mode=mode,
            cwd=cwd,
        )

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
                self._spec_session_index[spec_slug] = session_id
        t.start()

        if initial_input:
            def _send_delayed() -> None:
                time.sleep(0.35)
                if session.compute_live_status() != "exited":
                    try:
                        self.submit_line(session_id, initial_input)
                    except Exception:
                        pass

            threading.Thread(target=_send_delayed, daemon=True).start()

        return session

    def _reader_loop(self, session: ClaudeSession) -> None:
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
                self._record_status(session.session_id, "exited", ended=True)
            except Exception:
                pass

    def get_session(self, session_id: str) -> ClaudeSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def get_session_for_spec(self, spec_slug: str) -> ClaudeSession | None:
        with self._lock:
            sid = self._spec_session_index.get(spec_slug)
            return self._sessions.get(sid) if sid else None

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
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
            if session.status != "exited":
                session.status = "running"

    def submit_line(self, session_id: str, text: str, *, enter_delay: float = 0.15) -> None:
        """Write text to PTY then send CR separately so TUI apps (e.g. Claude Ink) submit it."""
        body = text.rstrip("\r\n")
        if body:
            self.write_input(session_id, body)
        if text.endswith(("\r", "\n")):
            def _press_enter() -> None:
                time.sleep(enter_delay)
                try:
                    self.write_input(session_id, "\r")
                except Exception:
                    pass

            threading.Thread(target=_press_enter, daemon=True).start()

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

    def stop_session(self, session_id: str) -> bool:
        session = self.get_session(session_id)
        if not session:
            return False
        session.stop_event.set()
        try:
            if session.pty.isalive():
                session.pty.terminate(force=True)
        except Exception:
            try:
                session.pty.close(force=True)
            except Exception:
                pass
        session.notify_exit()
        try:
            self._record_status(session_id, "exited", ended=True)
        except Exception:
            pass
        return True

    def close_all(self) -> None:
        with self._lock:
            sids = list(self._sessions.keys())
        for sid in sids:
            self.stop_session(sid)
