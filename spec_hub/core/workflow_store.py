"""SQLite-backed single-source-of-truth WorkflowStore with flat current snapshot & event log."""

from __future__ import annotations

import json
import threading
from typing import Any

from spec_hub.core.workflow import (
    WorkflowEffect,
    WorkflowEvent,
    WorkflowState,
    initial_workflow_state,
    reduce_workflow,
    replay_workflow,
)
from spec_hub.database import SQLiteStore, utc_now_iso


class WorkflowStore:
    """Persists flat current workflow snapshots and replayable event streams in `spec_hub.db`."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self._lock = threading.Lock()

    def get_state(
        self,
        slug: str,
        *,
        kind: str = "spec",
        status: str = "draft",
    ) -> WorkflowState:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM workflow_states WHERE slug = ?",
                (slug,),
            ).fetchone()
        if row and row["state_json"]:
            try:
                parsed = json.loads(row["state_json"])
                if isinstance(parsed, dict) and parsed.get("slug"):
                    return WorkflowState.from_dict(parsed)
            except (ValueError, TypeError):
                pass
        return initial_workflow_state(slug, kind=kind, status=status)

    def list_states_map(self) -> dict[str, dict[str, Any]]:
        """Return `{slug: flat_state_dict}` for batch-attaching workflow projections to `/api/specs`."""
        with self.store.connect() as conn:
            rows = conn.execute("SELECT slug, state_json FROM workflow_states").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                parsed = json.loads(r["state_json"])
                if isinstance(parsed, dict):
                    out[str(r["slug"])] = WorkflowState.from_dict(parsed).to_dict()
            except (ValueError, TypeError):
                continue
        return out

    def prior_dispatch(self, slug):
        with self.store.connect() as conn:
            row = conn.execute("""SELECT json_extract(payload_json,'$.phase_id') FROM workflow_events
                                  WHERE slug=? AND event_type='PhaseDispatched' ORDER BY seq DESC LIMIT 1""",
                               (slug,)).fetchone()
        return row[0] if row else None

    def list_events(self, slug: str) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                """
                SELECT seq, event_type, payload_json, created_at
                FROM workflow_events
                WHERE slug = ?
                ORDER BY seq ASC
                """,
                (slug,),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
            except (ValueError, TypeError):
                payload = {}
            events.append(
                {
                    "seq": int(r["seq"]),
                    "event_type": str(r["event_type"]),
                    "payload": payload,
                    "created_at": str(r["created_at"]),
                }
            )
        return events

    def replay(
        self,
        slug: str,
        *,
        kind: str = "spec",
        initial_status: str = "draft",
    ) -> WorkflowState:
        """Reconstruct `WorkflowState` strictly by replaying persisted `workflow_events`."""
        raw = self.list_events(slug)
        domain_events = [
            WorkflowEvent(event_type=item["event_type"], payload=item["payload"])
            for item in raw
        ]
        return replay_workflow(
            slug,
            domain_events,
            kind=kind,
            initial_status=initial_status,
        )

    def dispatch(
        self,
        slug: str,
        event: WorkflowEvent,
        *,
        kind: str = "spec",
        status: str = "draft",
        expected_version: int | None = None,
    ) -> tuple[WorkflowState, list[WorkflowEffect]]:
        """Atomically reduce `event`, append to `workflow_events`, and update `workflow_states`."""
        with self._lock:
            current = self.get_state(slug, kind=kind, status=status)
            if expected_version is not None and current.version != expected_version:
                raise RuntimeError("工作流已变化，请刷新后核对派发状态")
            if current.version == 0 and (current.kind != kind or current.status != status):
                current = initial_workflow_state(slug, kind=kind, status=status)
            next_state, effects = reduce_workflow(current, event)
            if next_state == current and not effects:
                return current, []

            now = utc_now_iso()
            state_json = json.dumps(next_state.to_dict(), ensure_ascii=False)
            payload_json = json.dumps(event.payload, ensure_ascii=False)
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT version FROM workflow_states WHERE slug=?", (slug,)).fetchone()
                if (row["version"] if row else 0) != current.version:
                    raise RuntimeError("工作流已变化，请刷新后重试")
                if event.event_type == "AgentTurnFinished" and event.payload.get("turn_id"):
                    duplicate = conn.execute(
                        """SELECT 1 FROM workflow_events
                           WHERE slug=? AND event_type='AgentTurnFinished'
                             AND json_extract(payload_json, '$.turn_id')=? LIMIT 1""",
                        (slug, event.payload["turn_id"]),
                    ).fetchone()
                    if duplicate:
                        return current, []
                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM workflow_events WHERE slug = ?",
                    (slug,),
                ).fetchone()
                next_seq = int(seq_row["next_seq"]) if seq_row else 1
                conn.execute(
                    """
                    INSERT INTO workflow_events(slug, seq, event_type, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (slug, next_seq, event.event_type, payload_json, now),
                )
                conn.execute(
                    """
                    INSERT INTO workflow_states(
                        slug, kind, lifecycle, active_unit, state_json, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        kind = excluded.kind,
                        lifecycle = excluded.lifecycle,
                        active_unit = excluded.active_unit,
                        state_json = excluded.state_json,
                        version = excluded.version,
                        updated_at = excluded.updated_at
                    """,
                    (
                        slug,
                        next_state.kind,
                        next_state.status,
                        next_state.wf or None,
                        state_json,
                        next_state.version,
                        now,
                    ),
                )
            return next_state, effects
