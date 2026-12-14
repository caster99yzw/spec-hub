"""Project workspace registration and lookup."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from spec_hub.storage import SQLiteStore, utc_now_iso


class ProjectRegistry:
    def __init__(self, store: SQLiteStore) -> None:
        self.store = store

    def register(
        self,
        name: str,
        root_path: str | Path,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved = Path(root_path).expanduser().resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"Project root_path does not exist: {resolved}")

        now = utc_now_iso()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        with self.store.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM projects WHERE name = ?", (name,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE projects SET root_path = ?, metadata_json = ? WHERE id = ?",
                    (str(resolved), meta_json, existing["id"]),
                )
                row = conn.execute(
                    "SELECT * FROM projects WHERE id = ?", (existing["id"],)
                ).fetchone()
            else:
                cur = conn.execute(
                    "INSERT INTO projects(name, root_path, metadata_json, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (name, str(resolved), meta_json, now),
                )
                row = conn.execute(
                    "SELECT * FROM projects WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
        return self._to_dict(row)

    def get(self, name: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE name = ?", (name,)
            ).fetchone()
        return self._to_dict(row) if row else None

    def require(self, name: str) -> dict[str, Any]:
        proj = self.get(name)
        if not proj:
            raise KeyError(f"Project '{name}' not found")
        return proj

    def list_all(self) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*, COUNT(s.id) AS spec_count
                FROM projects p
                LEFT JOIN specs s ON s.project_id = p.id
                GROUP BY p.id
                ORDER BY p.name ASC
                """
            ).fetchall()
        out = []
        for r in rows:
            d = self._to_dict(r)
            d["spec_count"] = r["spec_count"]
            out.append(d)
        return out

    def rename(self, old_name: str, new_name: str) -> dict[str, Any]:
        """Rename a registered project and update its FTS index entries."""
        cleaned = new_name.strip()
        if not cleaned:
            raise ValueError("Project name cannot be empty")
        proj = self.require(old_name)
        if cleaned == old_name:
            return proj
        with self.store.connect() as conn:
            conflict = conn.execute(
                "SELECT id FROM projects WHERE name = ? AND id != ?",
                (cleaned, proj["id"]),
            ).fetchone()
            if conflict:
                raise ValueError(f"Project '{cleaned}' already exists")
            conn.execute(
                "UPDATE projects SET name = ? WHERE id = ?",
                (cleaned, proj["id"]),
            )
            spec_ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM specs WHERE project_id = ?", (proj["id"],)
                ).fetchall()
            ]
            for sid in spec_ids:
                conn.execute(
                    "UPDATE specs_fts SET project_name = ? WHERE spec_id = ?",
                    (cleaned, sid),
                )
            row = conn.execute(
                "SELECT * FROM projects WHERE id = ?", (proj["id"],)
            ).fetchone()
        return self._to_dict(row)

    def remove(self, name: str) -> dict[str, Any]:
        """Remove a project and its indexed specs/sessions from DB (never deletes user source files)."""
        proj = self.require(name)
        with self.store.connect() as conn:
            spec_rows = conn.execute(
                "SELECT id FROM specs WHERE project_id = ?", (proj["id"],)
            ).fetchall()
            spec_ids = [r["id"] for r in spec_rows]
            for sid in spec_ids:
                conn.execute("DELETE FROM specs_fts WHERE spec_id = ?", (sid,))
            conn.execute("DELETE FROM sessions WHERE project_id = ?", (proj["id"],))
            conn.execute("DELETE FROM specs WHERE project_id = ?", (proj["id"],))
            conn.execute("DELETE FROM projects WHERE id = ?", (proj["id"],))
        return {"name": name, "removed_specs": len(spec_ids)}

    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "root_path": row["root_path"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "created_at": row["created_at"],
        }
