"""Session identity, native resume candidates and immutable launch settings."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from spec_hub.database import SQLiteStore, utc_now_iso
from spec_hub.runtime import claude_transcript as transcript

if TYPE_CHECKING:
    from spec_hub.runtime.session import AgentSession

VALID_SESSION_STATUSES = ("running", "waiting", "idle", "exited")


def binding(store, slug, cwd, role):
    with store.connect() as conn:
        return conn.execute(
            """SELECT b.profile, b.thread_id, s.mode
               FROM agent_bindings b LEFT JOIN sessions s ON s.id=b.session_id
               WHERE b.slug=? AND b.cwd=? AND b.role=?
                 AND (b.role='reviewer' OR s.spec_id=(SELECT id FROM specs WHERE slug=b.slug))
               ORDER BY b.rowid DESC LIMIT 1""", (slug, cwd, role)
        ).fetchone()


def latest_threads(store, spec_ids: list[int]) -> dict[int, str | None]:
    """Use the newest main binding even when a Claude session superseded Codex."""
    if not spec_ids:
        return {}
    slots = ",".join("?" for _ in spec_ids)
    with store.connect() as conn:
        rows = conn.execute(
            f"""SELECT s.spec_id, b.thread_id
                FROM sessions s JOIN agent_bindings b ON b.session_id=s.id
                JOIN specs d ON d.id=s.spec_id JOIN projects p ON p.id=d.project_id
                WHERE s.spec_id IN ({slots}) AND b.cwd=p.root_path AND b.slug=d.slug
                  AND b.role=CASE WHEN d.kind='lesson' THEN 'lesson' ELSE 'main' END
                ORDER BY b.rowid""", spec_ids,
        )
        return {r["spec_id"]: r["thread_id"] for r in rows}


class AgentBindings:
    def __init__(self, store: SQLiteStore):
        self.store = store

    def record_start(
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

    def record_status(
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
        if saved and transcript._claude_session_transcript_exists(saved, cwd=cwd):
            return saved
        return None

    def record_claude_session_id(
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

    def record_spec_claude_session(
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

    def resolve_resumable_claude_session_id(
        self,
        *,
        spec_id: int | None,
        saved_csid: str | None,
        cwd: str,
        mode: str | None = None,
    ) -> str | None:
        """Return the latest Claude session UUID for this spec that actually has a transcript in `cwd`."""
        if mode is None and saved_csid and transcript._claude_session_transcript_exists(saved_csid, cwd=cwd):
            return saved_csid
        if spec_id is None:
            return None
        with self.store.connect() as conn:
            rows = conn.execute(
                """
                SELECT claude_session_id
                FROM sessions
                WHERE spec_id = ?
                  AND mode IN ('create', 'implement') AND (? IS NULL OR mode=?) AND cwd=?
                  AND claude_session_id IS NOT NULL
                  AND claude_session_id != ''
                ORDER BY started_at DESC
                LIMIT 30
                """,
                (spec_id, mode, mode, cwd),
            ).fetchall()
        seen: set[str] = set()
        for r in rows:
            cand = str(r["claude_session_id"]).strip()
            if not cand or cand in seen:
                continue
            seen.add(cand)
            if transcript._claude_session_transcript_exists(cand, cwd=cwd):
                return cand
        return None

    def bind(self, session: AgentSession) -> None:
        with self.store.connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO agent_bindings(session_id, slug, cwd, role, profile, thread_id)
                   VALUES(?,?,?,?,?,?)""",
                (session.session_id, session.spec_slug, session.cwd, session.role,
                 session.profile.model_dump_json(), session.thread_id),
            )
