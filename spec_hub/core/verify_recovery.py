"""Restore eligible verification tabs in launch order without replacing the main session."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from spec_hub.core.verify_run import VerifyRun
from spec_hub.runtime import claude_transcript as transcript
from spec_hub.runtime.codex_rollout import find_rollouts, sessions_root
from spec_hub.runtime.settings import Profile


if TYPE_CHECKING:
    from spec_hub.runtime.agent import AgentRuntime
    from spec_hub.runtime.session import AgentSession


class VerifyRecovery:
    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime
        self.store = runtime.store
        self._restore_lock = threading.Lock()
        self._rollout_paths: dict[str, Path] = {}

    def mark_session_closed_by_user(self, session_id: str) -> None:
        with self.store.connect() as conn:
            conn.execute("UPDATE sessions SET closed_by_user = 1 WHERE id = ?", (session_id,))

    def mark_spec_verify_sessions_closed(self, spec_id: int) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE sessions SET closed_by_user = 1 WHERE spec_id = ? AND mode = 'verify'",
                (spec_id,),
            )

    def list_resumable_verify_sessions(self, spec_id: int) -> list[dict[str, Any]]:
        return self.resumable_verify_by_spec([spec_id]).get(spec_id, [])

    def resumable_verify_by_spec(self, spec_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not spec_ids:
            return {}
        placeholders = ",".join("?" for _ in spec_ids)
        with self.store.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.id, s.spec_id, s.project_id, p.name AS project_name, p.root_path AS project_root,
                       s.label, s.cwd, s.output_dir, s.claude_session_id, s.started_at, b.thread_id, b.profile
                FROM sessions s
                LEFT JOIN agent_bindings b ON b.session_id=s.id
                JOIN projects p ON p.id = s.project_id
                JOIN specs d ON d.id = s.spec_id
                WHERE d.status NOT IN ('archived', 'done')
                  AND s.rowid IN (
                      -- A restart can interrupt retirement of the previous row. Check closure
                      -- only on the latest session for each run. Legacy tabs reuse the native ID.
                      SELECT MAX(v.rowid) FROM sessions v
                      LEFT JOIN agent_bindings a ON a.session_id = v.id
                      WHERE v.spec_id IN ({placeholders}) AND v.mode = 'verify'
                      GROUP BY v.spec_id, v.cwd, NULLIF(v.output_dir, ''),
                               CASE WHEN NULLIF(v.output_dir, '') IS NULL THEN
                                   COALESCE(NULLIF(a.thread_id, ''), NULLIF(v.claude_session_id, ''), v.id)
                               END
                  )
                  AND s.closed_by_user = 0
                  AND (s.claude_session_id != '' OR b.thread_id IS NOT NULL)
                ORDER BY s.started_at ASC, s.rowid ASC
                """,
                spec_ids,
            ).fetchall()

        live_csids = {
            (s["spec_id"], s["thread_id"] or s["claude_session_id"])
            for s in self.runtime.live_summaries()
            if s["mode"] == "verify"
        }

        threads = {
            r["thread_id"] for r in rows
            if r["thread_id"] and (r["spec_id"], r["thread_id"]) not in live_csids
        }
        rollouts = find_rollouts(sessions_root(os.environ), threads, known=self._rollout_paths)
        self._rollout_paths.update(rollouts)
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
            if r["output_dir"] and not os.path.isdir(r["output_dir"]):
                continue
            if r["thread_id"]:
                if csid not in rollouts:
                    continue
            elif not transcript._claude_session_transcript_exists(csid, cwd=cwd):
                continue
            # A workspace child shares the registered parent ID but runs in its own directory.
            project_name = r["project_name"] if Path(cwd) == Path(r["project_root"]) else Path(cwd).name
            seen_csids.add(key)
            resumable.setdefault(r["spec_id"], []).append(
                {
                    "prior_session_id": str(r["id"]),
                    "spec_id": int(r["spec_id"]),
                    "project_id": int(r["project_id"]),
                    "project_name": project_name,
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
        with self._restore_lock:
            candidates = self.list_resumable_verify_sessions(spec_id)
            restored: list[AgentSession] = []
            for item in candidates:
                prior_id = item["prior_session_id"]
                try:
                    sess = self.runtime.start_session(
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
                        output=VerifyRun(item["output_dir"]) if item["output_dir"] else None,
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
