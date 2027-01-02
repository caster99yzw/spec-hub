"""Lesson documents and visible extraction sessions."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from spec_hub.core.delivery import document_key
from spec_hub.core.document import default_lesson_template, parse_spec_text
from spec_hub.core.records import VALID_STATUSES
from spec_hub.core.workflow import WorkflowEvent
from spec_hub.core.workflow_prompts import build_lesson_distill_kickstart_line

if TYPE_CHECKING:
    from spec_hub.core.spec import SpecService


class Lessons:
    def __init__(self, documents: SpecService):
        self.documents = documents

    def create(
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
        project = self.documents.projects.require(project_name)
        source_spec: dict[str, Any] | None = None
        if source_spec_slug:
            source_spec = self.documents.specs.get_by_ref(source_spec_slug)
            if not source_spec:
                raise KeyError(f"Source spec '{source_spec_slug}' not found")

        code = existing_code.strip().upper() if existing_code else self.documents.specs.next_code(kind="lesson")
        slug = code.lower()
        date_str = datetime.now().strftime("%Y-%m-%d")

        proj_dir = self.documents.paths.lessons_dir / project["name"]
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
        parsed = parse_spec_text(body, fallback_title=target.stem)
        ext_data = {"category": category.strip()} if category.strip() else None
        return self.documents.specs.save(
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

    def list_all(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        if sync:
            self.documents.sync_all(project=project, kind="lesson")
        return self.documents.specs.list_all(project=project, status=status, kind="lesson")

    def show(self, ref: str, *, include_content: bool = True) -> dict[str, Any]:
        rec = self.documents.specs.get_by_ref(ref)
        if not rec or rec.get("kind") != "lesson":
            raise KeyError(f"Lesson '{ref}' not found")
        return self.documents.sync_record(rec, include_content=include_content)

    def delete(self, ref: str, *, reason="discarded_by_user") -> dict[str, Any]:
        """Physically delete a discarded LESSON (both markdown file and SQLite records)."""
        deleted = self.documents.specs.delete_lesson(ref, reason=reason)
        file_path = Path(deleted["file_path"])
        if file_path.is_file():
            try:
                file_path.unlink()
            except OSError:
                pass
        return deleted

    def start_visible(
        self, sessions, workflow,
        *,
        spec: dict[str, Any],
        claude_session_id: str,
        transcript_path: str,
        extra_transcript_paths: list[str] | None = None,
        command: str | None = None,
    ) -> dict[str, Any] | None:
        """Resume the same draft after an interrupted extraction."""
        if not sessions.server_base_url:
            return None
        lesson = next((row for row in self.list_all(project=spec["project"], sync=False)
                       if row["source_spec_id"] == spec["id"] and row["status"] == "draft"), None)
        if lesson:
            live = sessions.get_session_for_spec(lesson["slug"])
            if live and live.compute_live_status() != "exited":
                if live.compute_live_status() != "idle" or live.pending_input:
                    raise RuntimeError("提炼会话仍在运行或有未提交输入，请先核对")
                sessions.stop_session(live.session_id)
        else:
            lesson = self.create(
                project_name=spec["project"],
                title=f"提炼自 {spec['code']}：{spec['title']}"[:60],
                status="draft",
                source_spec_slug=spec["slug"],
                source_session_id=claude_session_id,
                trigger_scene="（正在从源会话对话记录中自动提炼…）",
                redlines="- （提炼中…）",
                pitfalls="- （提炼中…）",
            )
            self.documents.specs.merge_ext_data(lesson["slug"], ext_data={
                "placeholder": document_key(Path(lesson["file_path"]).read_text(encoding="utf-8"))
            })
        with self.documents.store.connect() as conn:
            conn.execute("""UPDATE specs SET ext_data_json=json_set(ext_data_json,'$.distill_lesson',?)
                            WHERE id=? AND json_extract(ext_data_json,'$.distillation')='running'""",
                         (lesson["slug"], spec["id"]))
            conn.execute("""UPDATE spec_claude_sessions SET lesson_id=?,distill_status='running',distill_error=NULL
                            WHERE spec_id=? AND (distill_status IS NULL OR distill_status IN ('pending','running','failed','paused'))""",
                         (lesson["id"], spec["id"]))
        slug = lesson["slug"]
        workflow.dispatch(
            slug,
            WorkflowEvent("LessonDistillStarted", {"self_check": True}),
            kind="lesson",
            status="draft",
        )
        kickstart = build_lesson_distill_kickstart_line(
            claude_session_id=claude_session_id,
            transcript_path=transcript_path,
            spec_code=spec["code"],
            spec_file_path=spec["file_path"],
            lesson_file_path=lesson["file_path"],
            extra_transcript_paths=extra_transcript_paths,
        )
        sess = sessions.start_session(
            project_id=lesson["project_id"],
            project_name=lesson["project"],
            cwd=lesson["project_root_path"],
            mode="create",
            spec_id=lesson["id"],
            role="lesson",
            spec_slug=slug,
            command=command,
            initial_input=kickstart,
            reuse_existing=False,
            hook_base_url=sessions.server_base_url,
        )
        return {
            "lesson": lesson,
            "session": sess.to_summary(),
        }
