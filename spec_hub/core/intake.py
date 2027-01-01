"""SQLite-backed intake order pool, plugin pull cursors, and daemon settings."""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Callable

from spec_hub.core.hooks import HookDispatcher
from spec_hub.database import SQLiteStore, utc_now_iso

VALID_ORDER_STATUSES = ("queued", "claimed", "done", "dismissed", "error")

DEFAULT_POLL_INTERVAL_SECONDS = 60
DEFAULT_MAX_CONCURRENT = 2


def _row_to_order(row: sqlite3.Row) -> dict[str, Any]:
    try:
        ext_links = json.loads(row["ext_links_json"] or "[]")
        if not isinstance(ext_links, list):
            ext_links = []
    except (ValueError, TypeError):
        ext_links = []
    try:
        ext_data = json.loads(row["ext_data_json"] or "{}")
        if not isinstance(ext_data, dict):
            ext_data = {}
    except (ValueError, TypeError):
        ext_data = {}

    return {
        "id": int(row["id"]),
        "plugin_name": str(row["plugin_name"]),
        "external_id": str(row["external_id"]),
        "project_name": str(row["project_name"] or ""),
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "priority": int(row["priority"] or 0),
        "status": str(row["status"]),
        "spec_slug": row["spec_slug"],
        "ext_links": ext_links,
        "ext_data": ext_data,
        "reason": str(row["reason"] or ""),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _normalize_ext_links(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        label = str(item.get("label") or url).strip()
        if url:
            cleaned.append({"label": label, "url": url})
    return cleaned


def _normalize_ext_data(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


class IntakeRepository:
    """Persists intake orders, pull cursors, and daemon settings in `spec_hub.db`."""

    def __init__(self, store: SQLiteStore) -> None:
        self.store = store
        self._lock = threading.Lock()

    # ── Settings ────────────────────────────────────────────────────────────────

    def get_settings(self) -> dict[str, Any]:
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT enabled, poll_interval_seconds, max_concurrent, updated_at
                FROM intake_settings
                WHERE id = 1
                """
            ).fetchone()
        if not row:
            return {
                "enabled": False,
                "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
                "max_concurrent": DEFAULT_MAX_CONCURRENT,
                "updated_at": "",
            }
        return {
            "enabled": bool(row["enabled"]),
            "poll_interval_seconds": max(5, int(row["poll_interval_seconds"] or DEFAULT_POLL_INTERVAL_SECONDS)),
            "max_concurrent": max(1, int(row["max_concurrent"] or DEFAULT_MAX_CONCURRENT)),
            "updated_at": str(row["updated_at"] or ""),
        }

    def update_settings(
        self,
        *,
        enabled: bool | None = None,
        poll_interval_seconds: int | None = None,
        max_concurrent: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            cur = self.get_settings()
            new_enabled = cur["enabled"] if enabled is None else bool(enabled)
            new_interval = (
                cur["poll_interval_seconds"]
                if poll_interval_seconds is None
                else max(5, int(poll_interval_seconds))
            )
            new_max = (
                cur["max_concurrent"]
                if max_concurrent is None
                else max(1, int(max_concurrent))
            )
            now = utc_now_iso()
            with self.store.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO intake_settings(id, enabled, poll_interval_seconds, max_concurrent, updated_at)
                    VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        enabled = excluded.enabled,
                        poll_interval_seconds = excluded.poll_interval_seconds,
                        max_concurrent = excluded.max_concurrent,
                        updated_at = excluded.updated_at
                    """,
                    (1 if new_enabled else 0, new_interval, new_max, now),
                )
            return self.get_settings()

    # ── Cursors ─────────────────────────────────────────────────────────────────

    def get_cursor(self, plugin_name: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT plugin_name, cursor, last_pulled_at, last_error
                FROM intake_cursors
                WHERE plugin_name = ?
                """,
                (plugin_name,),
            ).fetchone()
        if not row:
            return {
                "plugin_name": plugin_name,
                "cursor": "",
                "last_pulled_at": "",
                "last_error": "",
            }
        return {
            "plugin_name": str(row["plugin_name"]),
            "cursor": str(row["cursor"] or ""),
            "last_pulled_at": str(row["last_pulled_at"] or ""),
            "last_error": str(row["last_error"] or ""),
        }

    def save_cursor(
        self,
        plugin_name: str,
        *,
        cursor: str | None = None,
        last_error: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            existing = self.get_cursor(plugin_name)
            next_cursor = existing["cursor"] if cursor is None else str(cursor)
            with self.store.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO intake_cursors(plugin_name, cursor, last_pulled_at, last_error)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(plugin_name) DO UPDATE SET
                        cursor = excluded.cursor,
                        last_pulled_at = excluded.last_pulled_at,
                        last_error = excluded.last_error
                    """,
                    (plugin_name, next_cursor, now, str(last_error or "")),
                )
            return self.get_cursor(plugin_name)

    # ── Orders: Ingestion & Queries ─────────────────────────────────────────────

    def ingest_items(
        self,
        plugin_name: str,
        items: list[dict[str, Any]],
        *,
        registered_projects: set[str],
    ) -> dict[str, Any]:
        """Idempotently ingest plugin-pulled items into `intake_orders`.

        - Deduplicates strictly on `(plugin_name, external_id)`.
        - Existing `claimed / done / dismissed` orders are never re-queued.
        - Missing/unregistered `project` or empty `title` is persisted with
          `status = 'error'` and an explicit `reason` (never guessed or blocking).
        """
        inserted = 0
        updated = 0
        skipped = 0
        errors = 0
        ingested: list[dict[str, Any]] = []

        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                for raw in items:
                    if not isinstance(raw, dict):
                        skipped += 1
                        continue
                    ext_id = str(raw.get("external_id") or "").strip()
                    if not ext_id:
                        skipped += 1
                        continue

                    project_name = str(raw.get("project") or "").strip()
                    title = str(raw.get("title") or "").strip()
                    description = str(raw.get("description") or "").strip()
                    try:
                        priority = int(raw.get("priority") or 0)
                    except (ValueError, TypeError):
                        priority = 0
                    ext_links = _normalize_ext_links(raw.get("ext_links"))
                    ext_data = _normalize_ext_data(raw.get("ext_data"))

                    reason = ""
                    target_status = "queued"
                    if not title:
                        target_status = "error"
                        reason = "插件返回条目缺少非空 title"
                    elif not project_name:
                        target_status = "error"
                        reason = "插件返回条目缺少 project 映射"
                    elif project_name not in registered_projects:
                        target_status = "error"
                        reason = f"目标项目 '{project_name}' 未在 Spec Hub 注册或不在插件作用域内"

                    existing = conn.execute(
                        """
                        SELECT * FROM intake_orders
                        WHERE plugin_name = ? AND external_id = ?
                        """,
                        (plugin_name, ext_id),
                    ).fetchone()

                    if existing is None:
                        if target_status == "error":
                            errors += 1
                        cur = conn.execute(
                            """
                            INSERT INTO intake_orders(
                                plugin_name, external_id, project_name, title, description,
                                priority, status, spec_slug, ext_links_json, ext_data_json,
                                reason, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                            """,
                            (
                                plugin_name,
                                ext_id,
                                project_name,
                                title or f"({ext_id})",
                                description,
                                priority,
                                target_status,
                                json.dumps(ext_links, ensure_ascii=False),
                                json.dumps(ext_data, ensure_ascii=False),
                                reason,
                                now,
                                now,
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM intake_orders WHERE id = ?",
                            (cur.lastrowid,),
                        ).fetchone()
                        inserted += 1
                        if row is not None:
                            ingested.append(_row_to_order(row))
                    else:
                        cur_status = str(existing["status"])
                        if cur_status in ("claimed", "done", "dismissed"):
                            skipped += 1
                            continue
                        if target_status == "error":
                            errors += 1
                        # Refresh queued/error entries in place (e.g. project later registered or title fixed).
                        conn.execute(
                            """
                            UPDATE intake_orders
                            SET project_name = ?,
                                title = ?,
                                description = ?,
                                priority = ?,
                                status = ?,
                                ext_links_json = ?,
                                ext_data_json = ?,
                                reason = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                project_name,
                                title or str(existing["title"]),
                                description or str(existing["description"] or ""),
                                priority,
                                target_status,
                                json.dumps(ext_links, ensure_ascii=False),
                                json.dumps(ext_data, ensure_ascii=False),
                                reason,
                                now,
                                existing["id"],
                            ),
                        )
                        row = conn.execute(
                            "SELECT * FROM intake_orders WHERE id = ?",
                            (existing["id"],),
                        ).fetchone()
                        updated += 1
                        if row is not None:
                            ingested.append(_row_to_order(row))

        return {
            "plugin": plugin_name,
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "orders": ingested,
        }

    def get(self, order_id: int) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM intake_orders WHERE id = ?",
                (int(order_id),),
            ).fetchone()
        return _row_to_order(row) if row is not None else None

    def get_by_spec_slug(self, spec_slug: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM intake_orders WHERE spec_slug = ?",
                (spec_slug,),
            ).fetchone()
        return _row_to_order(row) if row is not None else None

    def list_orders(
        self,
        *,
        status: str | None = None,
        project: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            if status not in VALID_ORDER_STATUSES:
                raise ValueError(
                    f"Invalid intake order status '{status}'; must be one of {VALID_ORDER_STATUSES}"
                )
            clauses.append("status = ?")
            params.append(status)
        if project:
            clauses.append("project_name = ?")
            params.append(project)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM intake_orders
            {where}
            ORDER BY
                CASE status
                    WHEN 'queued' THEN 0
                    WHEN 'error' THEN 1
                    WHEN 'claimed' THEN 2
                    WHEN 'done' THEN 3
                    ELSE 4
                END ASC,
                priority DESC,
                created_at ASC,
                id ASC
            LIMIT ?
        """
        params.append(max(1, int(limit)))
        with self.store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_order(r) for r in rows]

    # ── Atomic Claim, Dismiss & Terminal Sync ───────────────────────────────────

    def claim_next_queued(
        self,
        *,
        spec_slug: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim the highest-priority `queued` order."""
        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM intake_orders
                    WHERE status = 'queued' AND project_name != ''
                    ORDER BY priority DESC, created_at ASC, id ASC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    return None
                cur = conn.execute(
                    """
                    UPDATE intake_orders
                    SET status = 'claimed',
                        spec_slug = ?,
                        updated_at = ?
                    WHERE id = ? AND status = 'queued'
                    """,
                    (spec_slug, now, row["id"]),
                )
                if cur.rowcount == 1:
                    updated = conn.execute(
                        "SELECT * FROM intake_orders WHERE id = ?",
                        (row["id"],),
                    ).fetchone()
                    return _row_to_order(updated) if updated is not None else None
        return None

    def bind_spec_slug(self, order_id: int, spec_slug: str) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE intake_orders
                    SET spec_slug = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (spec_slug, now, int(order_id)),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"Intake order {order_id} not found")
                row = conn.execute(
                    "SELECT * FROM intake_orders WHERE id = ?",
                    (int(order_id),),
                ).fetchone()
                return _row_to_order(row)

    def requeue_or_fail(self, order_id: int, *, status: str, reason: str = "") -> dict[str, Any]:
        if status not in ("queued", "error"):
            raise ValueError("Rollback status must be 'queued' or 'error'")
        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE intake_orders
                    SET status = ?, spec_slug = NULL, reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, str(reason or ""), now, int(order_id)),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"Intake order {order_id} not found")
                row = conn.execute(
                    "SELECT * FROM intake_orders WHERE id = ?",
                    (int(order_id),),
                ).fetchone()
                return _row_to_order(row)

    def dismiss(self, order_id: int, *, reason: str = "") -> dict[str, Any]:
        """Dismiss a `queued` or `error` order that has not yet been claimed into a Spec."""
        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                row = conn.execute(
                    "SELECT * FROM intake_orders WHERE id = ?",
                    (int(order_id),),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Intake order {order_id} not found")
                cur_status = str(row["status"])
                if cur_status not in ("queued", "error"):
                    raise ValueError(
                        f"Only 'queued' or 'error' orders can be dismissed (current: '{cur_status}')"
                    )
                conn.execute(
                    """
                    UPDATE intake_orders
                    SET status = 'dismissed',
                        reason = CASE WHEN ? != '' THEN ? ELSE reason END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (str(reason or ""), str(reason or ""), now, int(order_id)),
                )
                updated = conn.execute(
                    "SELECT * FROM intake_orders WHERE id = ?",
                    (int(order_id),),
                ).fetchone()
                return _row_to_order(updated)

    def mark_done_by_spec_slug(self, spec_slug: str) -> dict[str, Any] | None:
        """One-way terminal sync called when a bound Spec is archived or marked `done`."""
        now = utc_now_iso()
        with self._lock:
            with self.store.connect() as conn:
                row = conn.execute(
                    "SELECT * FROM intake_orders WHERE spec_slug = ?",
                    (spec_slug,),
                ).fetchone()
                if row is None:
                    return None
                if str(row["status"]) != "done":
                    conn.execute(
                        """
                        UPDATE intake_orders
                        SET status = 'done', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, row["id"]),
                    )
                    row = conn.execute(
                        "SELECT * FROM intake_orders WHERE id = ?",
                        (row["id"],),
                    ).fetchone()
                return _row_to_order(row) if row is not None else None


def pull_intake_plugins(
    *,
    repo: IntakeRepository,
    dispatcher: HookDispatcher,
    registered_projects: list[str],
    plugin_name: str | None = None,
) -> dict[str, Any]:
    """Pull items from enabled `intake_pull` plugins, persist cursors, and ingest idempotently."""
    entries = dispatcher.list_intake_plugins(plugin_name=plugin_name)
    if plugin_name and not entries:
        # Delegate directly so caller receives a clear not-installed / disabled / missing-hook error.
        cur_state = repo.get_cursor(plugin_name)
        res = dispatcher.pull_intake(
            plugin_name=plugin_name,
            projects=registered_projects,
            cursor=cur_state["cursor"],
        )
        repo.save_cursor(plugin_name, last_error=res.get("message") or "pull failed")
        return {
            "plugins": [
                {
                    "plugin": plugin_name,
                    "ok": False,
                    "message": res.get("message") or "",
                    "inserted": 0,
                    "updated": 0,
                    "skipped": 0,
                    "errors": 0,
                }
            ],
            "total_inserted": 0,
            "total_updated": 0,
            "total_errors": 0,
        }

    project_set = set(registered_projects)
    plugin_results: list[dict[str, Any]] = []
    total_inserted = 0
    total_updated = 0
    total_errors = 0

    for entry in entries:
        name = str(entry["name"])
        cur_state = repo.get_cursor(name)
        pull_res = dispatcher.pull_intake(
            plugin_name=name,
            projects=registered_projects,
            cursor=cur_state["cursor"],
        )
        if not pull_res["ok"]:
            repo.save_cursor(name, last_error=pull_res.get("message") or "intake_pull failed")
            plugin_results.append(
                {
                    "plugin": name,
                    "ok": False,
                    "message": pull_res.get("message") or "",
                    "cursor": cur_state["cursor"],
                    "inserted": 0,
                    "updated": 0,
                    "skipped": 0,
                    "errors": 0,
                }
            )
            continue

        scope = entry.get("projects") or []
        allowed_projects = {p for p in project_set if not scope or p in scope}
        ing = repo.ingest_items(
            name,
            pull_res.get("items") or [],
            registered_projects=allowed_projects,
        )
        new_cursor = str(pull_res.get("cursor") or "")
        repo.save_cursor(name, cursor=new_cursor, last_error="")

        total_inserted += ing["inserted"]
        total_updated += ing["updated"]
        total_errors += ing["errors"]
        plugin_results.append(
            {
                "plugin": name,
                "ok": True,
                "message": pull_res.get("message") or "",
                "cursor": new_cursor,
                "inserted": ing["inserted"],
                "updated": ing["updated"],
                "skipped": ing["skipped"],
                "errors": ing["errors"],
            }
        )

    return {
        "plugins": plugin_results,
        "total_inserted": total_inserted,
        "total_updated": total_updated,
        "total_errors": total_errors,
    }


class IntakeDaemon:
    """Poll enabled plugins and claim queued orders for the application."""

    def __init__(
        self,
        *,
        repo: IntakeRepository,
        dispatcher: HookDispatcher,
        list_projects: Callable,
        launch: Callable,
        auto_start: bool = True,
    ) -> None:
        self.repo = repo
        self.dispatcher = dispatcher
        self.list_projects = list_projects
        self.launch = launch

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._tick_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_tick_at = ""
        self._last_error = ""

        if auto_start:
            self.start()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="spechub-intake-daemon",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join()

    def get_status(self) -> dict[str, Any]:
        settings = self.repo.get_settings()
        return {
            "enabled": settings["enabled"],
            "poll_interval_seconds": settings["poll_interval_seconds"],
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "last_tick_at": self._last_tick_at,
            "last_error": self._last_error,
        }

    def set_enabled(
        self,
        enabled: bool,
        *,
        poll_interval_seconds: int | None = None,
        max_concurrent: int | None = None,
    ) -> dict[str, Any]:
        self.repo.update_settings(
            enabled=enabled,
            poll_interval_seconds=poll_interval_seconds,
            max_concurrent=max_concurrent,
        )
        if enabled:
            self._wake_event.set()
        return self.get_status()

    def pull_now(self, plugin_name: str | None = None) -> dict[str, Any]:
        """Trigger an immediate pull from enabled `intake_pull` plugins."""
        registered = [p["name"] for p in self.list_projects()]
        return pull_intake_plugins(
            repo=self.repo,
            dispatcher=self.dispatcher,
            registered_projects=registered,
            plugin_name=plugin_name,
        )

    def _claim_and_launch_one(self, *, command: str | None = None) -> tuple[bool, dict[str, Any] | None]:
        order = self.repo.claim_next_queued()
        if order is None:
            return False, None

        try:
            return True, self.launch(order, command=command)
        except Exception as exc:
            self.repo.requeue_or_fail(order["id"], status="error", reason=f"接单启动失败: {exc}")
            return True, None

    def run_once(
        self,
        *,
        pull: bool = True,
        claim: bool = True,
        command: str | None = None,
    ) -> dict[str, Any]:
        """Execute one deterministic daemon cycle (pull plugins + claim available capacity)."""
        with self._tick_lock:
            self._last_tick_at = utc_now_iso()
            pull_summary: dict[str, Any] | None = None
            claimed_list: list[dict[str, Any]] = []
            try:
                if pull:
                    pull_summary = self.pull_now()
                if claim:
                    while not self._stop_event.is_set():
                        had_order, claimed = self._claim_and_launch_one(command=command)
                        if not had_order:
                            break
                        if claimed is not None:
                            claimed_list.append(claimed)
                self._last_error = ""
            except Exception as exc:
                self._last_error = str(exc)
            return {
                "pulled": pull_summary,
                "claimed": claimed_list,
                "status": self.get_status(),
            }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            settings = self.repo.get_settings()
            interval = max(5, int(settings["poll_interval_seconds"]))
            if settings["enabled"]:
                self.run_once(pull=True, claim=True)
            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
