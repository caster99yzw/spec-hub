"""Project registration and import of existing .claude/spec/ files."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from spec_hub.core.document import parse_spec_text
from spec_hub.core.records import SpecRepository, normalize_slug
from spec_hub.database import SQLiteStore, utc_now_iso

__all__ = ["ProjectRegistry", "import_existing_specs"]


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


def import_existing_specs(
    project_name: str,
    *,
    projects: ProjectRegistry,
    specs: SpecRepository,
) -> dict[str, Any]:
    """Link active specs in place and copy archived specs without changing source files."""
    project = projects.require(project_name)
    spec_root = Path(project["root_path"]) / ".claude" / "spec"
    if not spec_root.exists():
        return {
            "project": project_name,
            "spec_root": str(spec_root),
            "imported": [],
            "skipped": [],
            "count": 0,
        }

    candidates: list[tuple[Path, str]] = []
    skipped: list[str] = []

    draft_file = spec_root / "DRAFT.md"
    if draft_file.is_file():
        candidates.append((draft_file, "draft"))

    for subdir, default_status in (("requirements", "saved"), ("archive", "archived")):
        d = spec_root / subdir
        if not d.is_dir():
            continue
        for md in sorted(d.glob("*.md")):
            if md.name.upper() == "INDEX.MD":
                skipped.append(str(md))
                continue
            candidates.append((md, default_status))

    central_archive_dir = specs.store.paths.archive_dir / project["name"]
    imported: list[dict[str, Any]] = []

    for md_path, default_status in candidates:
        resolved_src = str(md_path.resolve())
        existing = specs.get_by_file_path(resolved_src)
        content = md_path.read_text(encoding="utf-8")
        parsed = parse_spec_text(content, fallback_title=md_path.stem)

        if existing:
            slug = existing["slug"]
            status = existing["status"]
        else:
            raw_slug = (
                f"{project_name}-draft"
                if md_path.name.upper() == "DRAFT.MD"
                else md_path.stem
            )
            base_slug = normalize_slug(raw_slug)
            # Re-importing already-centralized archive for same project should be idempotent
            existing_by_slug = specs.get(base_slug)
            if (
                default_status == "archived"
                and existing_by_slug
                and existing_by_slug["project"] == project["name"]
                and existing_by_slug["status"] == "archived"
            ):
                slug = existing_by_slug["slug"]
            else:
                slug = specs.allocate_unique_slug(base_slug, project_name)
            status = (
                default_status
                if default_status == "archived"
                else (parsed.inferred_status or default_status)
            )

        if status == "archived":
            central_archive_dir.mkdir(parents=True, exist_ok=True)
            dest_path = (central_archive_dir / f"{slug}.md").resolve()
            if md_path.resolve() != dest_path:
                shutil.copy2(md_path, dest_path)
            target_path = str(dest_path)
            storage_mode = "central"
            mtime_ns = dest_path.stat().st_mtime_ns
        else:
            target_path = resolved_src
            storage_mode = "linked"
            mtime_ns = md_path.stat().st_mtime_ns

        rec = specs.save(
            slug=slug,
            title=parsed.title,
            project_id=project["id"],
            project_name=project["name"],
            status=status,
            storage_mode=storage_mode,
            file_path=target_path,
            phases=parsed.phases_as_dicts(),
            facets=parsed.facets,
            content=content,
            file_mtime_ns=mtime_ns,
            doc_date=parsed.doc_date or None,
        )
        imported.append(
            {
                "slug": rec["slug"],
                "title": rec["title"],
                "status": rec["status"],
                "storage_mode": rec["storage_mode"],
                "file_path": rec["file_path"],
            }
        )

    return {
        "project": project_name,
        "spec_root": str(spec_root),
        "imported": imported,
        "skipped": skipped,
        "count": len(imported),
    }
