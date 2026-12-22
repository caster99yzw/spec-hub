"""Read-only importer for existing <project>/.claude/spec/ files.

- Active specs (DRAFT.md / requirements/*.md) are linked in place (`storage_mode='linked'`).
- Historical archived specs (archive/*.md) are copied into central `data/archive/<project>/`
  (`storage_mode='central'`) while leaving the original project files untouched.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from spec_hub.projects.registry import ProjectRegistry
from spec_hub.specs.document import parse_spec_file
from spec_hub.specs.repository import SpecRepository, normalize_slug


def import_existing_specs(
    project_name: str,
    *,
    projects: ProjectRegistry,
    specs: SpecRepository,
) -> dict[str, Any]:
    """Scan <project>/.claude/spec/ without modifying or deleting any source repo files."""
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
        parsed = parse_spec_file(md_path)
        content = md_path.read_text(encoding="utf-8")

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
