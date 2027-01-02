from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from spec_hub.api import _request_hook_base
from spec_hub.core import standards
from spec_hub.api.diff import _compute_file_git_diff
from spec_hub.core.workflow import initial_workflow_state
from spec_hub.core.workflow_prompts import render_implement_phase_prompt
from spec_hub.runtime.bindings import latest_threads

if TYPE_CHECKING:
    from spec_hub.app import Services


class SpecNewReq(BaseModel):
    slug: str
    project: str
    title: str | None = None
    no_hooks: bool = False


class SpecRegisterReq(BaseModel):
    file_path: str
    project: str
    slug: str | None = None
    status: str | None = None
    no_hooks: bool = False


class StatusUpdateReq(BaseModel):
    status: str
    content: str | None = None
    version: int | None = None
    no_hooks: bool = False


class TodoUpdateReq(BaseModel):
    checked: bool
    no_hooks: bool = False


class ControlReq(BaseModel):
    name: str = ""
    content: str | None = None
    action: str
    version: int
    session_id: str


class DispatchPhaseReq(BaseModel):
    content: str | None = None
    phase: str
    version: int | None = None
    repeat: bool = False
    recover_session_id: str | None = None
    cols: int = 120
    rows: int = 32


class PublishReq(BaseModel):
    target: dict[str, str]
    policy: str


class ArchiveReq(BaseModel):
    target: dict[str, str] | None = None
    force: bool = False
    content: str | None = None
    version: int | None = None
    no_hooks: bool = False
    exclude_from_search: bool = False


def _with_session(
    services, sp: dict[str, Any],
    *,
    wf_map: dict[str, dict[str, Any]] | None = None,
    threads: dict[int, str | None] | None = None,
    verifies: dict[int, list] | None = None,
    jobs: dict | None = None,
) -> dict[str, Any]:
    sessions = services.sessions
    archives = services.archives
    service = services.service
    verify_recovery = services.verify_recovery
    workflow = services.workflow
    sess = sessions.get_session_for_spec(sp["slug"])
    sp["session"] = sess.to_summary() if sess else None
    spec_id = sp["id"]
    if sp["status"] in ("in_progress", "archived"):
        job = (jobs if jobs is not None else archives.jobs(spec_id)).get(spec_id)
        if job and (job["state"] != "done" or (job.get("policy") == "local"
                                               and sessions.get_session(job.get("session_id")))):
            sp["archive_job"] = {k: v for k, v in job.items() if k not in ("nonce", "owner")}
    if threads is None:
        threads = latest_threads(service.store, [spec_id])
    sp["codex_thread_id"] = threads.get(spec_id)
    sp["sessions"] = sessions.list_sessions_for_spec(sp["slug"])
    if verifies is None:
        verifies = verify_recovery.resumable_verify_by_spec([spec_id])
    sp["resumable_verify_count"] = len(verifies.get(spec_id, []))
    if wf_map is not None:
        sp["workflow"] = wf_map.get(sp["slug"]) or initial_workflow_state(
            sp["slug"], kind=sp.get("kind") or "spec", status=sp.get("status") or "draft"
        ).to_dict()
    else:
        sp["workflow"] = workflow.get_state(
            sp["slug"], kind=sp.get("kind") or "spec", status=sp.get("status") or "draft"
        ).to_dict()
    return sp


def register(app: FastAPI, services: "Services") -> None:
    archives = services.archives
    service = services.service
    verify_recovery = services.verify_recovery
    distiller = services.distiller
    workflow = services.workflow
    coordinator = services.coordinator

    @app.get("/api/specs")
    def list_specs(
        request: Request,
        project: str | None = Query(default=None),
        status: str | None = Query(default=None),
        kind: str = Query(default="spec"),
        q: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        if _request_hook_base(request):
            distiller.recover()
        try:
            rows = (
                service.search_specs(
                    q.strip(), project=project, status=status, kind=kind, limit=limit
                )
                if q and q.strip()
                else service.list_specs(project=project, status=status, kind=kind)
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        wf_map = workflow.list_states_map()
        threads = latest_threads(service.store, [r["id"] for r in rows])
        verifies = verify_recovery.resumable_verify_by_spec([r["id"] for r in rows])
        jobs = archives.jobs()
        standards.preference_versions(service.store, rows)
        return [_with_session(services, r, wf_map=wf_map, threads=threads, verifies=verifies, jobs=jobs) for r in rows]

    @app.post("/api/specs")
    def new_spec(req: SpecNewReq):
        try:
            return _with_session(services,
                service.new_spec(
                    req.slug,
                    project_name=req.project,
                    title=req.title,
                    no_hooks=req.no_hooks,
                )
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (ValueError, FileExistsError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/specs/register")
    def register_spec(req: SpecRegisterReq):
        try:
            return _with_session(services,
                service.register_spec(
                    req.file_path,
                    project_name=req.project,
                    slug=req.slug,
                    status=req.status,
                    no_hooks=req.no_hooks,
                )
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/specs/{slug}")
    def show_spec(slug: str):
        try:
            doc = _with_session(services, service.show_spec(slug, include_content=True))
            if doc["status"] == "saved" and doc["kind"] == "spec":
                doc["prior_dispatch"] = workflow.prior_dispatch(doc["slug"])
            standards.preference_versions(service.store, [doc])
            doc["suggestion_ids"] = standards.pending_ids(service.store, doc)
            scope = standards.document_scope(doc)
            doc["applied_defaults"] = [
                f"当前适用 · Reviewer #{row['id']} · {'本项目' if row['local'] else '全局'} · {scope} · "
                f"{row['rule']}（例外：{row['exception']}）"
                for row in standards.active(service.store, doc["project"], scope)
            ] if doc["status"] != "archived" else []
            doc["diff"] = _compute_file_git_diff(doc.get("file_path"), doc["content"])
            return doc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/specs/{slug}/phases")
    def get_phases(slug: str):
        try:
            return service.get_phases(slug)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/specs/{slug}/todos/{phase_id}/{index}")
    def update_todo(slug: str, phase_id: str, index: int, req: TodoUpdateReq):
        try:
            return service.set_todo(
                slug, phase_id, index, checked=req.checked, no_hooks=req.no_hooks
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/specs/{slug}/status")
    def update_status(slug: str, req: StatusUpdateReq, request: Request):
        try:
            updated = service.set_status(slug, req.status, no_hooks=req.no_hooks,
                                         expected_content=req.content, expected_version=req.version)
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail="无法写入文档，请检查只读属性、文件占用和写入权限后重试") from exc
        except (RuntimeError, OSError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if updated.get("status") == "done" and updated.get("id") is not None:
            _request_hook_base(request)
            distiller.enqueue_pending_for_spec(updated["id"])
        return _with_session(services, updated)

    @app.post("/api/specs/{slug}/open-dir")
    def open_dir(slug: str):
        try:
            return service.open_dir(slug)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/specs/{slug}/open-doc")
    def open_doc(slug: str):
        try:
            return service.open_doc(slug)
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/specs/{slug}/dispatch-phase")
    def dispatch_phase(slug: str, req: DispatchPhaseReq, request: Request):
        try:
            spec, session, state, hooks = coordinator.dispatch_phase(
                slug, **req.model_dump(), hook_base_url=_request_hook_base(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"尚未开始，启动失败，请核对状态后重试：{exc}")
        return {
            "session": session.to_summary(),
            "phase": state.wf,
            "status": state.status,
            "workflow": state.to_dict(),
            "hook_results": hooks,
            "prompt_preview": render_implement_phase_prompt(spec=spec, phase_id=state.wf),
        }

    @app.post("/api/specs/{slug}/workflow/control")
    def control_workflow(slug: str, req: ControlReq):
        try:
            return coordinator.control(slug, **req.model_dump()).to_dict()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/specs/{slug}/workflow")
    def get_spec_workflow(slug: str, include_events: bool = Query(default=False)):
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        wf = workflow.get_state(
            spec["slug"], kind=spec.get("kind") or "spec", status=spec.get("status") or "draft"
        ).to_dict()
        if include_events:
            wf["events"] = workflow.list_events(spec["slug"])
        return wf

    @app.post("/api/specs/{slug}/reconcile")
    def reconcile(slug: str, req: ArchiveReq):
        try:
            return archives.reconcile(slug, req.content)
        except KeyError as exc:
            raise HTTPException(404, str(exc))

    @app.get("/api/specs/{slug}/publication")
    def preview_publication(slug: str, include_local: bool = False):
        try:
            return archives.preview(slug, include_local=include_local)
        except (KeyError, OSError) as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/specs/{slug}/publication", status_code=202)
    def start_publication(slug: str, req: PublishReq, request: Request):
        try:
            job = archives.start(slug, req.target, req.policy, _request_hook_base(request))
            return {"session_id": job.get("session_id"), "state": job["state"]}
        except (KeyError, OSError) as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/specs/{slug}/archive")
    def archive_spec(slug: str, request: Request, req: ArchiveReq | None = None):
        try:
            if req and req.content is not None:
                current = service.show_spec(slug)
                if (current["content"] != req.content or
                        workflow.get_state(current["slug"]).version != req.version):
                    raise RuntimeError("文档或审查结果已变化，请重新确认")
                if current["status"] == "in_progress" and not (req.force or req.exclude_from_search):
                    if archives.preview(slug, include_local=True)["target"] != req.target:
                        raise RuntimeError("归档目标已变化，请重新确认")
            archived = service.archive_spec(
                slug,
                no_hooks=req.no_hooks if req else False,
                exclude_from_search=req.exclude_from_search if req else False,
                force=req.force if req else False,
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        _request_hook_base(request)
        archives.after_archive(archived)
        return _with_session(services, archived)

    @app.delete("/api/specs/{slug}")
    def delete_lesson_endpoint(slug: str):
        try:
            existing = service.specs.get(slug)
            if not existing:
                raise KeyError(f"Lesson '{slug}' not found")
            if existing.get("kind") != "lesson":
                raise ValueError(f"Only lessons can be physically deleted (got '{existing['kind']}')")
            if existing.get("id") is not None:
                verify_recovery.mark_spec_verify_sessions_closed(existing["id"])
            deleted = service.lessons.delete(existing["slug"])
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "deleted": deleted}

    @app.post("/api/specs/{slug}/distill")
    def retry_distill(slug: str, request: Request):
        _request_hook_base(request)
        spec = service.specs.get(slug)
        if not spec or spec["ext_data"].get("distillation") not in ("failed", "paused"):
            raise RuntimeError("提炼状态已变化，请刷新后核对")
        if not distiller.queue_archive(spec, retry=True):
            raise RuntimeError("提炼已在执行，请查看记录")
        return {"status": "queued"}

    @app.get("/api/distiller/status")
    def get_distiller_status():
        return distiller.get_status()
