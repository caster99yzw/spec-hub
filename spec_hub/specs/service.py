"""Spec lifecycle business service: create, register, sync, phases/TODO, status, archive."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from spec_hub.projects import ProjectRegistry, import_existing_specs
from spec_hub.specs.document import (
    default_lesson_template,
    default_spec_template,
    normalize_archived_spec_header,
    parse_spec_file,
    update_project_in_file,
    update_status_in_file,
    update_todo_in_file,
)
from spec_hub.specs.repository import VALID_KINDS, VALID_STATUSES, SpecRepository, normalize_slug
from spec_hub.storage import HubPaths, SQLiteStore, resolve_paths, utc_now_iso


class SpecService:
    """Facade for all deterministic Spec and Project operations."""

    def __init__(
        self,
        paths: HubPaths | None = None,
        store: SQLiteStore | None = None,
        hook_runner: Any | None = None,
    ) -> None:
        self.paths = paths or resolve_paths()
        self.store = store or SQLiteStore(self.paths)
        self.projects = ProjectRegistry(self.store)
        self.specs = SpecRepository(self.store)
        self._hook_runner = hook_runner

    def _dispatch_hooks(
        self,
        event: str,
        *,
        spec: dict[str, Any],
        project: dict[str, Any],
        changes: dict[str, Any] | None = None,
        no_hooks: bool = False,
    ) -> list[dict[str, Any]]:
        if no_hooks:
            return []
        if self._hook_runner is None:
            from spec_hub.plugins import HookDispatcher

            self._hook_runner = HookDispatcher(self.paths)
        return self._hook_runner.dispatch(
            event=event,
            spec=spec,
            project=project,
            changes=changes or {},
            specs_repo=self.specs,
        )

    # ── Projects ──────────────────────────────────────────────────────────

    def add_project(self, name: str, root_path: str | Path) -> dict[str, Any]:
        return self.projects.register(name, root_path)

    def rename_project(self, old_name: str, new_name: str) -> dict[str, Any]:
        return self.projects.rename(old_name, new_name)

    def remove_project(self, name: str) -> dict[str, Any]:
        return self.projects.remove(name)

    def list_projects(self) -> list[dict[str, Any]]:
        return self.projects.list_all()

    def import_project_specs(
        self, project_name: str, *, no_hooks: bool = False
    ) -> dict[str, Any]:
        result = import_existing_specs(
            project_name, projects=self.projects, specs=self.specs
        )
        if no_hooks or not result.get("imported"):
            return result
        project = self.projects.require(project_name)
        for item in result["imported"]:
            rec = self.specs.get(item["slug"])
            if not rec:
                continue
            self._dispatch_hooks(
                "after_save",
                spec=rec,
                project=project,
                changes={"action": "import"},
                no_hooks=False,
            )
            refreshed = self.specs.get(item["slug"])
            if refreshed:
                item["ext_links"] = refreshed["ext_links"]
        return result

    # ── Incremental File Sync ─────────────────────────────────────────────

    def sync_spec(self, slug: str, *, force: bool = False) -> dict[str, Any]:
        spec = self.specs.get_by_ref(slug)
        if not spec:
            raise KeyError(f"Spec '{slug}' not found")
        path = Path(spec["file_path"])
        if not path.exists():
            return spec
        mtime_ns = path.stat().st_mtime_ns
        facets_missing = not spec.get("facets")
        if not force and not facets_missing and mtime_ns == spec["file_mtime_ns"]:
            return spec

        parsed = parse_spec_file(path)
        content = path.read_text(encoding="utf-8")
        return self.specs.save(
            slug=spec["slug"],
            title=parsed.title,
            project_id=spec["project_id"],
            project_name=spec["project"],
            status=spec["status"],
            storage_mode=spec["storage_mode"],
            file_path=str(path),
            phases=parsed.phases_as_dicts(),
            facets=parsed.facets,
            content=content,
            file_mtime_ns=mtime_ns,
            archived_at=spec["archived_at"],
            doc_date=parsed.doc_date or None,
            kind=spec.get("kind") or "spec",
        )

    def sync_all(self, *, project: str | None = None, kind: str = "all") -> int:
        updated = 0
        for sp in self.specs.list_all(project=project, kind=kind):
            p = Path(sp["file_path"])
            if not p.exists():
                continue
            facets_missing = not sp.get("facets")
            if facets_missing or p.stat().st_mtime_ns != sp["file_mtime_ns"]:
                self.sync_spec(sp["slug"], force=True)
                updated += 1
        return updated

    # ── Create & Register ─────────────────────────────────────────────────

    def new_spec(
        self,
        slug: str,
        *,
        project_name: str,
        title: str | None = None,
        content: str | None = None,
        no_hooks: bool = False,
    ) -> dict[str, Any]:
        project = self.projects.require(project_name)
        norm_slug = normalize_slug(slug)
        if self.specs.get(norm_slug):
            raise FileExistsError(f"Spec '{norm_slug}' already exists")

        proj_dir = self.paths.specs_dir / project["name"]
        proj_dir.mkdir(parents=True, exist_ok=True)
        target = proj_dir / f"{norm_slug}.md"
        date_str = datetime.now().strftime("%Y-%m-%d")
        eff_title = title or norm_slug
        body = (
            content
            if content is not None
            else default_spec_template(
                eff_title,
                date_str,
                project_name=project["name"],
                project_root=project["root_path"],
            )
        )

        provisional = {
            "slug": norm_slug,
            "title": eff_title,
            "project": project["name"],
            "status": "draft",
            "storage_mode": "central",
            "file_path": str(target.resolve()),
            "ext_data": {},
        }
        before = self._dispatch_hooks(
            "before_save",
            spec=provisional,
            project=project,
            changes={"action": "new"},
            no_hooks=no_hooks,
        )

        target.write_text(body, encoding="utf-8")
        parsed = parse_spec_file(target)
        rec = self.specs.save(
            slug=norm_slug,
            title=parsed.title,
            project_id=project["id"],
            project_name=project["name"],
            status="draft",
            storage_mode="central",
            file_path=str(target.resolve()),
            phases=parsed.phases_as_dicts(),
            facets=parsed.facets,
            content=body,
            file_mtime_ns=target.stat().st_mtime_ns,
            doc_date=parsed.doc_date or date_str,
        )
        after = self._dispatch_hooks(
            "after_save",
            spec=rec,
            project=project,
            changes={"action": "new"},
            no_hooks=no_hooks,
        )
        rec = self.specs.get(norm_slug) or rec
        rec["hook_results"] = before + after
        return rec

    def register_spec(
        self,
        file_path: str | Path,
        *,
        project_name: str,
        slug: str | None = None,
        status: str | None = None,
        no_hooks: bool = False,
    ) -> dict[str, Any]:
        project = self.projects.require(project_name)
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Spec file not found: {p}")

        parsed = parse_spec_file(p)
        content = p.read_text(encoding="utf-8")
        existing = self.specs.get_by_file_path(str(p))

        if slug:
            norm_slug = normalize_slug(slug)
        elif existing:
            norm_slug = existing["slug"]
        else:
            norm_slug = self.specs.allocate_unique_slug(normalize_slug(p.stem), project_name)

        eff_status = status or parsed.inferred_status or "draft"
        if eff_status not in VALID_STATUSES:
            raise ValueError(f"Invalid status: {eff_status}")

        provisional = {
            "slug": norm_slug,
            "title": parsed.title,
            "project": project["name"],
            "status": eff_status,
            "storage_mode": "linked",
            "file_path": str(p),
            "ext_data": existing["ext_data"] if existing else {},
        }
        before = self._dispatch_hooks(
            "before_save",
            spec=provisional,
            project=project,
            changes={"action": "register"},
            no_hooks=no_hooks,
        )
        rec = self.specs.save(
            slug=norm_slug,
            title=parsed.title,
            project_id=project["id"],
            project_name=project["name"],
            status=eff_status,
            storage_mode="linked",
            file_path=str(p),
            phases=parsed.phases_as_dicts(),
            facets=parsed.facets,
            content=content,
            file_mtime_ns=p.stat().st_mtime_ns,
            doc_date=parsed.doc_date or None,
        )
        after = self._dispatch_hooks(
            "after_save",
            spec=rec,
            project=project,
            changes={"action": "register"},
            no_hooks=no_hooks,
        )
        rec = self.specs.get(norm_slug) or rec
        rec["hook_results"] = before + after
        return rec

    # ── Query / Search / Phases ───────────────────────────────────────────

    def list_specs(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        kind: str = "spec",
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        if sync:
            self.sync_all(project=project, kind=kind)
        return self.specs.list_all(project=project, status=status, kind=kind)

    def search_specs(
        self,
        query: str,
        *,
        project: str | None = None,
        status: str | None = None,
        kind: str = "spec",
        limit: int = 20,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        if sync:
            self.sync_all(project=project, kind=kind)
        return self.specs.search(query, project=project, status=status, kind=kind, limit=limit)

    def show_spec(self, slug: str, *, include_content: bool = True) -> dict[str, Any]:
        rec = self.sync_spec(slug)
        if include_content:
            p = Path(rec["file_path"])
            rec["content"] = p.read_text(encoding="utf-8") if p.exists() else ""
        return rec

    # ── Unified Semantic Catalog & LESSON Assets ────────────────────────────────

    def catalog(
        self,
        *,
        project: str | None = None,
        kind: str = "all",
        status: str | None = None,
        path_substr: str | None = None,
        query: str | None = None,
        compact: bool = False,
        include_excluded: bool = False,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        if kind not in ("all", *VALID_KINDS):
            raise ValueError(f"Invalid kind: {kind} (expected spec | lesson | all)")
        if sync:
            self.sync_all(project=project, kind=kind)
        rows = self.specs.list_all(project=project, status=status, kind=kind)
        needle = (path_substr or "").strip().replace("\\", "/").lower()
        q_tokens = [tok.lower() for tok in (query or "").strip().split() if tok.strip()]
        items: list[dict[str, Any]] = []
        for r in rows:
            if not include_excluded and (r.get("ext_data") or {}).get("exclude_from_search"):
                continue
            facets = r.get("facets") or {}
            touched_paths = list(facets.get("touched_paths") or [])
            if needle and not any(needle in str(tp).lower() for tp in touched_paths):
                continue
            category = (r.get("ext_data") or {}).get("category") or ""
            goal_summary = facets.get("goal_summary") or ""
            boundary_summary = facets.get("boundary_summary") or ""
            if q_tokens:
                haystack = " ".join(
                    [
                        r["code"],
                        r["slug"],
                        r["project"],
                        r["title"],
                        category,
                        goal_summary,
                        boundary_summary,
                        " ".join(str(tp) for tp in touched_paths),
                    ]
                ).lower()
                if not all(tok in haystack for tok in q_tokens):
                    continue
            if compact:
                item: dict[str, Any] = {
                    "kind": r.get("kind") or "spec",
                    "code": r["code"],
                    "slug": r["slug"],
                    "project": r["project"],
                    "status": r["status"],
                    "doc_date": r["doc_date"],
                    "title": r["title"],
                    "goal_summary": (
                        goal_summary[:119].rstrip() + "…"
                        if len(goal_summary) > 120
                        else goal_summary
                    ),
                    "touched_paths": touched_paths[:5],
                }
                if category:
                    item["category"] = category
                items.append(item)
            else:
                items.append(
                    {
                        "kind": r.get("kind") or "spec",
                        "code": r["code"],
                        "slug": r["slug"],
                        "project": r["project"],
                        "status": r["status"],
                        "doc_date": r["doc_date"],
                        "title": r["title"],
                        "category": category,
                        "file_path": r["file_path"],
                        "goal_summary": goal_summary,
                        "boundary_summary": boundary_summary,
                        "touched_paths": touched_paths,
                        "source_spec_id": r.get("source_spec_id"),
                        "source_session_id": r.get("source_session_id"),
                    }
                )
        return items

    def create_lesson(
        self,
        *,
        project_name: str,
        title: str,
        content: str | None = None,
        status: str = "saved",
        category: str = "",
        source_spec_slug: str | None = None,
        source_session_id: str | None = None,
        trigger_scene: str = "",
        redlines: str = "",
        pitfalls: str = "",
        touched_paths: list[str] | None = None,
        existing_code: str | None = None,
    ) -> dict[str, Any]:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid lesson status: {status}")
        project = self.projects.require(project_name)
        source_spec: dict[str, Any] | None = None
        if source_spec_slug:
            source_spec = self.specs.get_by_ref(source_spec_slug)
            if not source_spec:
                raise KeyError(f"Source spec '{source_spec_slug}' not found")

        code = existing_code.strip().upper() if existing_code else self.specs.next_code(kind="lesson")
        slug = code.lower()
        date_str = datetime.now().strftime("%Y-%m-%d")

        proj_dir = self.paths.lessons_dir / project["name"]
        proj_dir.mkdir(parents=True, exist_ok=True)
        target = proj_dir / f"{code}.md"

        body = (
            content
            if content is not None
            else default_lesson_template(
                code=code,
                title=title.strip() or code,
                project_name=project["name"],
                project_root=project["root_path"],
                date_str=date_str,
                status=status,
                category=category.strip(),
                source_spec_code=source_spec["code"] if source_spec else "",
                source_spec_slug=source_spec["slug"] if source_spec else "",
                source_session_id=source_session_id or "",
                trigger_scene=trigger_scene,
                redlines=redlines,
                pitfalls=pitfalls,
                touched_paths=touched_paths,
            )
        )
        target.write_text(body, encoding="utf-8")
        parsed = parse_spec_file(target)
        ext_data = {"category": category.strip()} if category.strip() else None
        return self.specs.save(
            slug=slug,
            code=code,
            kind="lesson",
            title=parsed.title or title.strip() or code,
            project_id=project["id"],
            project_name=project["name"],
            status=status,
            storage_mode="central",
            file_path=str(target.resolve()),
            phases=parsed.phases_as_dicts(),
            facets=parsed.facets,
            ext_data=ext_data,
            content=body,
            file_mtime_ns=target.stat().st_mtime_ns,
            doc_date=parsed.doc_date or date_str,
            source_spec_id=source_spec["id"] if source_spec else None,
            source_session_id=source_session_id,
        )

    def list_lessons(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        if sync:
            self.sync_all(project=project, kind="lesson")
        return self.specs.list_all(project=project, status=status, kind="lesson")

    def show_lesson(self, ref: str, *, include_content: bool = True) -> dict[str, Any]:
        rec = self.specs.get_by_ref(ref)
        if not rec or rec.get("kind") != "lesson":
            raise KeyError(f"Lesson '{ref}' not found")
        rec = self.sync_spec(rec["slug"])
        if include_content:
            p = Path(rec["file_path"])
            rec["content"] = p.read_text(encoding="utf-8") if p.exists() else ""
        return rec

    def list_spec_sessions(self, ref: str) -> list[dict[str, Any]]:
        spec = self.specs.get_by_ref(ref)
        if not spec:
            raise KeyError(f"Spec '{ref}' not found")
        return self.specs.list_spec_claude_sessions(spec["id"])

    def get_phases(self, slug: str) -> dict[str, Any]:
        rec = self.sync_spec(slug)
        phases = rec["phases"]
        return {
            "slug": rec["slug"],
            "title": rec["title"],
            "project": rec["project"],
            "status": rec["status"],
            "done": sum(ph.get("done", 0) for ph in phases),
            "total": sum(ph.get("total", 0) for ph in phases),
            "phases": phases,
        }

    # ── TODO / Status / Archive ───────────────────────────────────────────

    def set_todo(
        self,
        slug: str,
        phase_id: str,
        todo_index: int,
        *,
        checked: bool,
        no_hooks: bool = False,
    ) -> dict[str, Any]:
        rec = self.sync_spec(slug)
        p = Path(rec["file_path"])
        if not p.exists():
            raise FileNotFoundError(f"Spec file missing: {p}")

        todo_item, updated_phase, just_completed = update_todo_in_file(
            p, phase_id, todo_index, checked=checked
        )
        updated_spec = self.sync_spec(slug, force=True)

        hook_results: list[dict[str, Any]] = []
        if just_completed:
            project = self.projects.get(updated_spec["project"])
            if project:
                hook_results = self._dispatch_hooks(
                    "after_phase_done",
                    spec=updated_spec,
                    project=project,
                    changes={
                        "phase_id": updated_phase.id,
                        "phase_title": updated_phase.title,
                    },
                    no_hooks=no_hooks,
                )
                updated_spec = self.specs.get(slug) or updated_spec

        return {
            "slug": updated_spec["slug"],
            "phase": updated_phase.to_dict(),
            "todo": todo_item.to_dict(),
            "phase_just_completed": just_completed,
            "phases": updated_spec["phases"],
            "hook_results": hook_results,
        }

    def _sync_intake_order_done(self, spec_slug: str) -> None:
        """One-way terminal sync: mark any bound intake order `done` when its Spec finishes/archives."""
        slug = str(spec_slug or "").strip()
        if not slug:
            return
        from spec_hub.intake import IntakeRepository

        IntakeRepository(self.store).mark_done_by_spec_slug(slug)

    def _sync_workflow_lifecycle(self, spec: dict[str, Any], new_status: str) -> None:
        """Keep `workflow_states` synchronized whenever `specs.status` changes via CLI or API."""
        slug = str(spec.get("slug") or "").strip()
        if not slug:
            return
        from spec_hub.workflow import WorkflowEvent, WorkflowStore

        WorkflowStore(self.store).dispatch(
            slug,
            WorkflowEvent("LifecycleChanged", {"status": new_status}),
            kind=str(spec.get("kind") or "spec"),
            status=new_status,
        )

    def set_status(
        self,
        slug: str,
        new_status: str,
        *,
        no_hooks: bool = False,
    ) -> dict[str, Any]:
        if new_status not in ("draft", "saved", "in_progress", "done"):
            raise ValueError(
                "status must be one of draft | saved | in_progress | done (use archive for archived)"
            )
        rec = self.sync_spec(slug)
        old_status = rec["status"]
        project = self.projects.require(rec["project"])

        before = self._dispatch_hooks(
            "before_status_change",
            spec=rec,
            project=project,
            changes={"from_status": old_status, "to_status": new_status},
            no_hooks=no_hooks,
        )

        p = Path(rec["file_path"])
        mtime_ns = rec["file_mtime_ns"]
        if p.exists():
            update_status_in_file(p, new_status, datetime.now().strftime("%Y-%m-%d"))
            mtime_ns = p.stat().st_mtime_ns

        updated = self.specs.update_status(slug, new_status, file_mtime_ns=mtime_ns)
        if p.exists():
            updated = self.sync_spec(slug, force=True)

        after = self._dispatch_hooks(
            "after_status_change",
            spec=updated,
            project=project,
            changes={"from_status": old_status, "to_status": new_status},
            no_hooks=no_hooks,
        )
        updated = self.specs.get(slug) or updated
        self._sync_workflow_lifecycle(updated, new_status)
        if new_status == "done":
            self._sync_intake_order_done(updated["slug"])
        updated["hook_results"] = before + after
        return updated

    def move_spec(
        self,
        slug: str,
        *,
        project_name: str,
        no_hooks: bool = False,
    ) -> dict[str, Any]:
        rec = self.sync_spec(slug)
        target_project = self.projects.require(project_name)
        old_project_name = rec["project"]
        if old_project_name == target_project["name"]:
            rec["hook_results"] = []
            return rec

        src_path = Path(rec["file_path"])
        if rec["storage_mode"] == "central":
            base_dir = (
                self.paths.lessons_dir
                if rec.get("kind") == "lesson"
                else (
                    self.paths.archive_dir
                    if rec["status"] == "archived"
                    else self.paths.specs_dir
                )
            )
            dest_dir = base_dir / target_project["name"]
            dest_path = dest_dir / src_path.name
            if dest_path.exists() and dest_path.resolve() != src_path.resolve():
                raise FileExistsError(f"Target spec file already exists: {dest_path}")
        else:
            dest_path = src_path

        changes = {
            "action": "move",
            "from_project": old_project_name,
            "to_project": target_project["name"],
            "from_file_path": str(src_path),
            "to_file_path": str(dest_path.resolve()),
        }
        before = self._dispatch_hooks(
            "before_save",
            spec=rec,
            project=target_project,
            changes=changes,
            no_hooks=no_hooks,
        )

        if rec["storage_mode"] == "central" and src_path.exists() and src_path.resolve() != dest_path.resolve():
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_path), str(dest_path))

        if dest_path.exists():
            update_project_in_file(
                dest_path,
                project_name=target_project["name"],
                project_root=target_project["root_path"],
            )
            parsed = parse_spec_file(dest_path)
            content = dest_path.read_text(encoding="utf-8")
            mtime_ns = dest_path.stat().st_mtime_ns
        else:
            parsed = None
            content = ""
            mtime_ns = rec["file_mtime_ns"]

        updated = self.specs.save(
            slug=rec["slug"],
            title=parsed.title if parsed else rec["title"],
            project_id=target_project["id"],
            project_name=target_project["name"],
            status=rec["status"],
            storage_mode=rec["storage_mode"],
            file_path=str(dest_path.resolve()),
            phases=parsed.phases_as_dicts() if parsed else rec["phases"],
            facets=parsed.facets if parsed else rec.get("facets"),
            content=content,
            file_mtime_ns=mtime_ns,
            archived_at=rec["archived_at"],
            doc_date=(parsed.doc_date if parsed and parsed.doc_date else rec["doc_date"]) or None,
            kind=rec.get("kind") or "spec",
        )
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE sessions SET project_id = ? WHERE spec_id = ?",
                (target_project["id"], rec["id"]),
            )

        after = self._dispatch_hooks(
            "after_save",
            spec=updated,
            project=target_project,
            changes=changes,
            no_hooks=no_hooks,
        )
        updated = self.specs.get(rec["slug"]) or updated
        updated["hook_results"] = before + after
        return updated

    def archive_spec(
        self,
        slug: str,
        *,
        no_hooks: bool = False,
        exclude_from_search: bool = False,
        publish: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        rec = self.sync_spec(slug)
        if not publish:
            with self.store.connect() as conn:
                active = conn.execute(
                    "SELECT 1 FROM archive_jobs WHERE spec_id=? AND state IN ('reviewing','publishing')",
                    (rec["id"],),
                ).fetchone()
            if active:
                raise RuntimeError("归档任务正在运行")
        project = self.projects.require(rec["project"])
        old_status = rec["status"]
        src_path = Path(rec["file_path"])

        before = self._dispatch_hooks(
            "before_archive",
            spec=rec,
            project=project,
            changes={"from_status": old_status, "to_status": "archived"},
            no_hooks=no_hooks,
        )

        archive_dir = self.paths.archive_dir / project["name"]
        archive_dir.mkdir(parents=True, exist_ok=True)
        dest_path = archive_dir / f"{rec['slug']}.md"

        date_str = datetime.now().strftime("%Y-%m-%d")
        if dest_path.exists() and dest_path.resolve() != src_path.resolve():
            dest_path = archive_dir / f"{rec['slug']}-{date_str}.md"
            idx = 2
            while dest_path.exists():
                dest_path = archive_dir / f"{rec['slug']}-{date_str}-{idx}.md"
                idx += 1

        if not src_path.exists():
            # Fallback: if an external tool/skill already moved the file into
            # `<project>/.claude/spec/archive/<filename>`, recover it into central archive.
            fallback_candidates = [
                Path(project["root_path"]) / ".claude" / "spec" / "archive" / src_path.name,
                Path(project["root_path"]) / ".claude" / "spec" / "archive" / f"{rec['slug']}.md",
            ]
            for cand in fallback_candidates:
                if cand.is_file():
                    src_path = cand
                    break

        # Run blocking hooks and check the document before making any remote changes.
        if publish and not src_path.is_file():
            raise FileNotFoundError(str(src_path))
        release = publish() if publish else None
        if src_path.exists() and src_path.resolve() != dest_path.resolve():
            shutil.move(str(src_path), str(dest_path))

        from_draft = old_status == "draft"
        if dest_path.exists():
            normalize_archived_spec_header(
                dest_path,
                code=rec["code"],
                project_name=project["name"],
                project_root=project["root_path"],
                date_str=date_str,
                from_draft=from_draft,
            )
            parsed = parse_spec_file(dest_path)
            content = dest_path.read_text(encoding="utf-8")
            mtime_ns = dest_path.stat().st_mtime_ns
        else:
            parsed = None
            content = ""
            mtime_ns = rec["file_mtime_ns"]

        latest = self.specs.get(rec["slug"]) or rec
        ext_data = dict(latest.get("ext_data") or {})
        if release:
            ext_data["release"] = release
        if from_draft:
            ext_data["archived_from"] = "draft"
            ext_data["exclude_from_search"] = True
        if exclude_from_search:
            ext_data["exclude_from_search"] = True

        updated = self.specs.save(
            slug=rec["slug"],
            code=rec["code"],
            kind=rec["kind"],
            title=parsed.title if parsed else rec["title"],
            project_id=rec["project_id"],
            project_name=rec["project"],
            status="archived",
            storage_mode="central",
            file_path=str(dest_path.resolve()),
            phases=parsed.phases_as_dicts() if parsed else rec["phases"],
            facets=parsed.facets if parsed else rec.get("facets"),
            content=content,
            file_mtime_ns=mtime_ns,
            ext_data=ext_data,
            archived_at=utc_now_iso(),
            doc_date=date_str,
        )
        after = self._dispatch_hooks(
            "after_archive",
            spec=updated,
            project=project,
            changes={
                "from_status": old_status,
                "to_status": "archived",
                "archived_path": str(dest_path.resolve()),
            },
            no_hooks=no_hooks,
        )
        updated = self.specs.get(slug) or updated
        self._sync_workflow_lifecycle(updated, "archived")
        self._sync_intake_order_done(updated["slug"])
        updated["hook_results"] = before + after
        return updated

    def delete_lesson(self, ref: str) -> dict[str, Any]:
        """Physically delete a discarded LESSON (both markdown file and SQLite records)."""
        deleted = self.specs.delete_lesson(ref)
        file_path = Path(deleted["file_path"])
        if file_path.is_file():
            try:
                file_path.unlink()
            except OSError:
                pass
        return deleted

    # ── Local OS Shortcuts ────────────────────────────────────────────────

    def open_dir(self, slug: str) -> dict[str, Any]:
        rec = self.specs.get(slug)
        if not rec:
            raise KeyError(f"Spec '{slug}' not found")
        target = Path(rec["project_root_path"])
        if not target.exists():
            raise FileNotFoundError(f"Project directory not found: {target}")
        self._open_os_path(target)
        return {"slug": slug, "opened": str(target)}

    def open_doc(self, slug: str) -> dict[str, Any]:
        rec = self.specs.get(slug)
        if not rec:
            raise KeyError(f"Spec '{slug}' not found")
        target = Path(rec["file_path"])
        if not target.exists():
            raise FileNotFoundError(f"Spec file not found: {target}")
        self._open_os_path(target)
        return {"slug": slug, "opened": str(target)}

    @staticmethod
    def _open_os_path(path: Path) -> None:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
