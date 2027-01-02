"""Spec persistence and FTS5 trigram full-text search repository."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from spec_hub.database import SQLiteStore, utc_now_iso

VALID_STATUSES = ("draft", "saved", "in_progress", "done", "archived")
VALID_STORAGE_MODES = ("central", "linked")
VALID_KINDS = ("spec", "lesson")
SLUG_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def normalize_slug(raw: str) -> str:
    slug = SLUG_CLEAN_RE.sub("-", raw.strip()).strip("-").lower()
    if not slug:
        raise ValueError(f"Invalid slug: {raw!r}")
    return slug


def _escape_fts_trigram(query: str) -> str:
    tokens = [tok.strip() for tok in query.strip().split() if tok.strip()]
    if not tokens:
        return ""
    return " AND ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


class SpecRepository:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def _next_code_conn(self, conn: sqlite3.Connection, *, kind: str = "spec") -> str:
        prefix = "LESSON" if kind == "lesson" else "SPEC"
        existing = {
            r["code"]
            for r in conn.execute("SELECT code FROM specs WHERE code != ''").fetchall()
        }
        n = 1
        while f"{prefix}-{n:03d}" in existing:
            n += 1
        return f"{prefix}-{n:03d}"

    def next_code(self, *, kind: str = "spec") -> str:
        if kind not in VALID_KINDS:
            raise ValueError(f"Invalid kind: {kind}")
        with self.store.connect() as conn:
            return self._next_code_conn(conn, kind=kind)

    def save(
        self,
        *,
        slug: str,
        title: str,
        project_id: int,
        project_name: str,
        status: str,
        storage_mode: str,
        file_path: str,
        phases: list[dict[str, Any]],
        content: str,
        file_mtime_ns: int,
        ext_data: dict[str, Any] | None = None,
        archived_at: str | None = None,
        doc_date: str | None = None,
        code: str | None = None,
        kind: str = "spec",
        facets: dict[str, Any] | None = None,
        source_spec_id: int | None = None,
        source_session_id: str | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        if storage_mode not in VALID_STORAGE_MODES:
            raise ValueError(f"Invalid storage_mode: {storage_mode}")
        if kind not in VALID_KINDS:
            raise ValueError(f"Invalid kind: {kind}")

        now = utc_now_iso()
        phases_json = json.dumps(phases, ensure_ascii=False)
        facets_json = json.dumps(facets, ensure_ascii=False) if facets is not None else None
        with self.store.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM specs WHERE slug = ?", (slug,)
            ).fetchone()
            if existing:
                eff_kind = existing["kind"] or kind
                eff_code = code or existing["code"] or self._next_code_conn(conn, kind=eff_kind)
                eff_doc_date = doc_date if doc_date is not None else (existing["doc_date"] or "")
                eff_facets_json = (
                    facets_json
                    if facets_json is not None
                    else (existing["facets_json"] or "{}")
                )
                eff_source_spec_id = (
                    source_spec_id
                    if source_spec_id is not None
                    else existing["source_spec_id"]
                )
                eff_source_session_id = (
                    source_session_id
                    if source_session_id is not None
                    else existing["source_session_id"]
                )
                merged_ext = (
                    ext_data
                    if ext_data is not None
                    else json.loads(existing["ext_data_json"] or "{}")
                )
                ext_json = json.dumps(merged_ext, ensure_ascii=False)
                eff_archived_at = (
                    archived_at
                    if archived_at is not None
                    else (existing["archived_at"] if status == "archived" else None)
                )
                conn.execute(
                    """
                    UPDATE specs
                    SET code = ?, kind = ?, title = ?, project_id = ?, status = ?, storage_mode = ?,
                        file_path = ?, phases_json = ?, facets_json = ?, ext_data_json = ?,
                        source_spec_id = ?, source_session_id = ?,
                        doc_date = ?, file_mtime_ns = ?, updated_at = ?, archived_at = ?
                    WHERE id = ?
                    """,
                    (
                        eff_code,
                        eff_kind,
                        title,
                        project_id,
                        status,
                        storage_mode,
                        file_path,
                        phases_json,
                        eff_facets_json,
                        ext_json,
                        eff_source_spec_id,
                        eff_source_session_id,
                        eff_doc_date,
                        file_mtime_ns,
                        now,
                        eff_archived_at,
                        existing["id"],
                    ),
                )
                spec_id = existing["id"]
            else:
                eff_code = code or self._next_code_conn(conn, kind=kind)
                eff_doc_date = doc_date or now[:10]
                eff_facets_json = facets_json if facets_json is not None else "{}"
                ext_json = json.dumps(ext_data or {}, ensure_ascii=False)
                eff_archived_at = archived_at or (now if status == "archived" else None)
                cur = conn.execute(
                    """
                    INSERT INTO specs(
                        code, kind, slug, title, project_id, status, storage_mode, file_path,
                        phases_json, facets_json, ext_data_json,
                        source_spec_id, source_session_id, doc_date, file_mtime_ns,
                        created_at, updated_at, archived_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eff_code,
                        kind,
                        slug,
                        title,
                        project_id,
                        status,
                        storage_mode,
                        file_path,
                        phases_json,
                        eff_facets_json,
                        ext_json,
                        source_spec_id,
                        source_session_id,
                        eff_doc_date,
                        file_mtime_ns,
                        now,
                        now,
                        eff_archived_at,
                    ),
                )
                spec_id = cur.lastrowid

            conn.execute("DELETE FROM specs_fts WHERE spec_id = ?", (spec_id,))
            effective_ext = merged_ext if existing else (ext_data or {})
            if not effective_ext.get("exclude_from_search"):
                conn.execute(
                    "INSERT INTO specs_fts(spec_id, slug, title, project_name, content) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (spec_id, f"{eff_code} {slug}", title, project_name, content),
                )
            row = self._fetch_one(conn, "s.id = ?", (spec_id,))
        return self._to_dict(row)

    def get(self, slug: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = self._fetch_one(conn, "s.slug = ?", (slug,))
        return self._to_dict(row) if row else None

    def get_by_id(self, spec_id: int) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = self._fetch_one(conn, "s.id = ?", (spec_id,))
        return self._to_dict(row) if row else None

    def get_by_code(self, code: str) -> dict[str, Any] | None:
        norm = code.strip().upper()
        if not norm:
            return None
        with self.store.connect() as conn:
            row = self._fetch_one(conn, "UPPER(s.code) = ?", (norm,))
        return self._to_dict(row) if row else None

    def get_by_ref(self, ref: str) -> dict[str, Any] | None:
        return self.get(ref) or self.get_by_code(ref)

    def get_by_file_path(self, file_path: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = self._fetch_one(conn, "s.file_path = ?", (file_path,))
        return self._to_dict(row) if row else None

    def allocate_unique_slug(self, base_slug: str, project_name: str) -> str:
        if not self.get(base_slug):
            return base_slug
        prefixed = normalize_slug(f"{project_name}-{base_slug}")
        if not self.get(prefixed):
            return prefixed
        idx = 2
        while True:
            cand = f"{prefixed}-{idx}"
            if not self.get(cand):
                return cand
            idx += 1

    def list_all(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        kind: str | None = "spec",
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if kind and kind != "all":
            if kind not in VALID_KINDS:
                raise ValueError(f"Invalid kind: {kind}")
            clauses.append("s.kind = ?")
            params.append(kind)
        if project:
            clauses.append("p.name = ?")
            params.append(project)
        if status:
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status: {status}")
            clauses.append("s.status = ?")
            params.append(status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT s.*, p.name AS project_name, p.root_path AS project_root_path
            FROM specs s
            JOIN projects p ON p.id = s.project_id
            {where_sql}
            ORDER BY
                CASE s.status
                    WHEN 'draft' THEN 1
                    WHEN 'saved' THEN 2
                    WHEN 'in_progress' THEN 3
                    WHEN 'done' THEN 4
                    WHEN 'archived' THEN 5
                END,
                s.updated_at DESC
        """
        with self.store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._to_dict(r) for r in rows]

    def update_status(
        self,
        slug: str,
        status: str,
        *,
        file_path: str | None = None,
        storage_mode: str | None = None,
        archived_at: str | None = None,
        file_mtime_ns: int | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        now = utc_now_iso()
        with self.store.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM specs WHERE slug = ?", (slug,)
            ).fetchone()
            if not existing:
                raise KeyError(f"Spec '{slug}' not found")
            conn.execute(
                """
                UPDATE specs
                SET status = ?, file_path = ?, storage_mode = ?,
                    archived_at = ?, file_mtime_ns = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    file_path if file_path is not None else existing["file_path"],
                    storage_mode if storage_mode is not None else existing["storage_mode"],
                    archived_at if archived_at is not None else (now if status == "archived" else None),
                    file_mtime_ns if file_mtime_ns is not None else existing["file_mtime_ns"],
                    now,
                    existing["id"],
                ),
            )
            row = self._fetch_one(conn, "s.id = ?", (existing["id"],))
        return self._to_dict(row)

    def delete_lesson(self, ref: str, *, reason="discarded_by_user") -> dict[str, Any]:
        """Physically delete a LESSON record, its FTS index, and workflow rows; mark source session skipped."""
        rec = self.get(ref)
        if not rec:
            raise KeyError(f"Lesson '{ref}' not found")
        if rec.get("kind") != "lesson":
            raise ValueError(f"Refusing to delete non-lesson spec '{rec['slug']}'")
        lesson_id = rec["id"]
        slug = rec["slug"]
        with self.store.connect() as conn:
            conn.execute(
                """
                UPDATE spec_claude_sessions
                SET distill_status = 'skipped',
                    distill_error = ?,
                    lesson_id = NULL
                WHERE lesson_id = ?
                """,
                (reason, lesson_id),
            )
            if rec.get("source_spec_id") and rec.get("source_session_id"):
                conn.execute(
                    """
                    UPDATE spec_claude_sessions
                    SET distill_status = 'skipped',
                        distill_error = ?,
                        lesson_id = NULL
                    WHERE spec_id = ? AND claude_session_id = ?
                    """,
                    (reason, rec["source_spec_id"], rec["source_session_id"]),
                )
            if rec.get("source_spec_id"):
                status, message = ("empty", "无新增教训") if reason == "NO_LESSON" else ("discarded", "已丢弃")
                conn.execute("""UPDATE specs SET ext_data_json=json_set(ext_data_json,'$.distillation',?,
                              '$.distill_error',?, '$.distill_lesson',NULL)
                              WHERE id=? AND json_extract(ext_data_json,'$.distill_lesson')=?""",
                             (status, message, rec["source_spec_id"], slug))
            conn.execute("DELETE FROM specs_fts WHERE spec_id = ?", (lesson_id,))
            conn.execute("DELETE FROM workflow_states WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM workflow_events WHERE slug = ?", (slug,))
            conn.execute("DELETE FROM specs WHERE id = ?", (lesson_id,))
        return rec

    def merge_ext_data(
        self,
        slug: str,
        *,
        ext_links: list[dict[str, str]] | None = None,
        ext_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.store.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM specs WHERE slug = ?", (slug,)
            ).fetchone()
            if not existing:
                raise KeyError(f"Spec '{slug}' not found")
            current = json.loads(existing["ext_data_json"] or "{}")
            if ext_data:
                for k, v in ext_data.items():
                    if k != "ext_links":
                        current[k] = v
            if ext_links:
                by_url = {
                    lnk.get("url"): lnk
                    for lnk in (current.get("ext_links") or [])
                    if lnk.get("url")
                }
                for lnk in ext_links:
                    url = lnk.get("url")
                    if url:
                        by_url[url] = {"label": str(lnk.get("label") or url), "url": str(url)}
                current["ext_links"] = list(by_url.values())

            conn.execute(
                "UPDATE specs SET ext_data_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(current, ensure_ascii=False), now, existing["id"]),
            )
            row = self._fetch_one(conn, "s.id = ?", (existing["id"],))
        return self._to_dict(row)

    def search(
        self,
        query: str,
        *,
        project: str | None = None,
        status: str | None = None,
        kind: str | None = "spec",
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return self.list_all(project=project, status=status, kind=kind)[:limit]

        tokens = [t for t in q.split() if t]
        can_use_trigram = all(len(t) >= 3 for t in tokens)

        filters: list[str] = []
        filter_params: list[Any] = []
        if kind and kind != "all":
            if kind not in VALID_KINDS:
                raise ValueError(f"Invalid kind: {kind}")
            filters.append("s.kind = ?")
            filter_params.append(kind)
        if project:
            filters.append("p.name = ?")
            filter_params.append(project)
        if status:
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status: {status}")
            filters.append("s.status = ?")
            filter_params.append(status)
        extra_where = f" AND {' AND '.join(filters)}" if filters else ""

        with self.store.connect() as conn:
            if can_use_trigram:
                sql = f"""
                    SELECT s.*, p.name AS project_name, p.root_path AS project_root_path,
                           snippet(specs_fts, 4, '[', ']', '...', 18) AS snippet,
                           bm25(specs_fts) AS score
                    FROM specs_fts
                    JOIN specs s ON s.id = specs_fts.spec_id
                    JOIN projects p ON p.id = s.project_id
                    WHERE specs_fts MATCH ?{extra_where}
                    ORDER BY score ASC, s.updated_at DESC
                    LIMIT ?
                """
                rows = conn.execute(
                    sql, [_escape_fts_trigram(q), *filter_params, limit]
                ).fetchall()
            else:
                like_clauses = []
                like_params: list[Any] = []
                for tok in tokens:
                    pat = f"%{tok}%"
                    like_clauses.append(
                        "(specs_fts.title LIKE ? OR specs_fts.slug LIKE ? "
                        "OR specs_fts.project_name LIKE ? OR specs_fts.content LIKE ?)"
                    )
                    like_params.extend([pat, pat, pat, pat])
                sql = f"""
                    SELECT s.*, p.name AS project_name, p.root_path AS project_root_path,
                           specs_fts.content AS raw_content
                    FROM specs_fts
                    JOIN specs s ON s.id = specs_fts.spec_id
                    JOIN projects p ON p.id = s.project_id
                    WHERE {' AND '.join(like_clauses)}{extra_where}
                    ORDER BY s.updated_at DESC
                    LIMIT ?
                """
                rows = conn.execute(
                    sql, [*like_params, *filter_params, limit]
                ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            d = self._to_dict(r)
            if can_use_trigram:
                d["snippet"] = r["snippet"] or ""
                d["score"] = r["score"]
            else:
                d["snippet"] = self._make_snippet(r["raw_content"] or "", tokens[0])
                d["score"] = 0.0
            results.append(d)
        return results

    @staticmethod
    def _fetch_one(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> sqlite3.Row | None:
        return conn.execute(
            f"""
            SELECT s.*, p.name AS project_name, p.root_path AS project_root_path
            FROM specs s
            JOIN projects p ON p.id = s.project_id
            WHERE {where}
            """,
            params,
        ).fetchone()

    @staticmethod
    def _make_snippet(content: str, token: str, radius: int = 60) -> str:
        idx = content.lower().find(token.lower())
        if idx < 0:
            return content[: radius * 2].replace("\n", " ").strip()
        start = max(0, idx - radius)
        end = min(len(content), idx + len(token) + radius)
        prefix = "..." if start > 0 else ""
        suffix = "..." if end < len(content) else ""
        body = (
            content[start:idx]
            + "[" + content[idx : idx + len(token)] + "]"
            + content[idx + len(token) : end]
        )
        return (prefix + body + suffix).replace("\n", " ").strip()

    def set_claude_session_id(self, slug: str, claude_session_id: str | None) -> None:
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE specs SET claude_session_id = ?, updated_at = ? WHERE slug = ?",
                (claude_session_id, utc_now_iso(), slug),
            )

    def record_spec_claude_session(
        self,
        *,
        spec_id: int,
        claude_session_id: str,
        transcript_path: str | None = None,
        mode: str = "",
        cwd: str = "",
    ) -> dict[str, Any]:
        csid = claude_session_id.strip()
        if not csid:
            raise ValueError("claude_session_id must be non-empty")
        tpath = (transcript_path or "").strip()
        now = utc_now_iso()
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
            row = conn.execute(
                """
                SELECT scs.*, l.code AS lesson_code, l.slug AS lesson_slug
                FROM spec_claude_sessions scs
                LEFT JOIN specs l ON l.id = scs.lesson_id
                WHERE scs.spec_id = ? AND scs.claude_session_id = ?
                """,
                (spec_id, csid),
            ).fetchone()
        return self._session_link_to_dict(row)

    def list_spec_claude_sessions(self, spec_id: int) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                """
                SELECT scs.*, l.code AS lesson_code, l.slug AS lesson_slug
                FROM spec_claude_sessions scs
                LEFT JOIN specs l ON l.id = scs.lesson_id
                WHERE scs.spec_id = ?
                ORDER BY scs.first_seen_at ASC, scs.id ASC
                """,
                (spec_id,),
            ).fetchall()
        return [self._session_link_to_dict(r) for r in rows]

    def get_spec_claude_session(
        self, spec_id: int, claude_session_id: str
    ) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                """
                SELECT scs.*, l.code AS lesson_code, l.slug AS lesson_slug
                FROM spec_claude_sessions scs
                LEFT JOIN specs l ON l.id = scs.lesson_id
                WHERE scs.spec_id = ? AND scs.claude_session_id = ?
                """,
                (spec_id, claude_session_id.strip()),
            ).fetchone()
        return self._session_link_to_dict(row) if row else None

    def update_spec_claude_session_distill(
        self,
        *,
        spec_id: int,
        claude_session_id: str,
        distill_status: str,
        lesson_id: int | None = None,
        distill_error: str | None = None,
        transcript_path: str | None = None,
    ) -> None:
        clauses = ["distill_status = ?", "distill_error = ?"]
        params: list[Any] = [distill_status, distill_error]
        if lesson_id is not None:
            clauses.append("lesson_id = ?")
            params.append(lesson_id)
        if transcript_path:
            clauses.append("transcript_path = ?")
            params.append(transcript_path)
        params.extend([spec_id, claude_session_id.strip()])
        with self.store.connect() as conn:
            conn.execute(
                f"UPDATE spec_claude_sessions SET {', '.join(clauses)} "
                "WHERE spec_id = ? AND claude_session_id = ?",
                tuple(params),
            )

    @staticmethod
    def _session_link_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "spec_id": row["spec_id"],
            "claude_session_id": row["claude_session_id"],
            "transcript_path": row["transcript_path"] or "",
            "mode": row["mode"] or "",
            "cwd": row["cwd"] or "",
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
            "distill_status": row["distill_status"],
            "distill_error": row["distill_error"],
            "lesson_id": row["lesson_id"],
            "lesson_code": row["lesson_code"],
            "lesson_slug": row["lesson_slug"],
        }

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
        ext_data = json.loads(row["ext_data_json"] or "{}")
        doc_date = row["doc_date"] or (row["created_at"][:10] if row["created_at"] else "")
        kind = row["kind"] if "kind" in row.keys() and row["kind"] else "spec"
        facets = json.loads(row["facets_json"] or "{}") if "facets_json" in row.keys() else {}
        prefix = "LESSON" if kind == "lesson" else "SPEC"
        return {
            "id": row["id"],
            "code": row["code"] or f"{prefix}-{row['id']:03d}",
            "kind": kind,
            "slug": row["slug"],
            "title": row["title"],
            "project_id": row["project_id"],
            "project": row["project_name"],
            "project_root_path": row["project_root_path"],
            "status": row["status"],
            "storage_mode": row["storage_mode"],
            "file_path": row["file_path"],
            "phases": json.loads(row["phases_json"] or "[]"),
            "facets": facets,
            "ext_data": ext_data,
            "ext_links": ext_data.get("ext_links") or [],
            "claude_session_id": row["claude_session_id"],
            "source_spec_id": row["source_spec_id"] if "source_spec_id" in row.keys() else None,
            "source_session_id": (
                row["source_session_id"] if "source_session_id" in row.keys() else None
            ),
            "doc_date": doc_date,
            "file_mtime_ns": row["file_mtime_ns"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "archived_at": row["archived_at"],
        }
