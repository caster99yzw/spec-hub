"""FastAPI 127.0.0.1 Web workbench — 1:1 HTTP/WebSocket surface over business services."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.plugins import HookBlockedError, PluginRegistry
from spec_hub.specs import SpecService
from spec_hub.storage import HubPaths, resolve_paths
from spec_hub.verifies import (
    VerifyScanner,
    discover_workspace_repos,
    find_project_verify,
    parse_csv_names,
    prepare_verify_output_dir,
)
from spec_hub.workbench.distiller import LessonDistiller
from spec_hub.workbench.prompts import (
    render_create_spec_prompt,
    render_enhance_spec_prompt,
    render_implement_phase_prompt,
    render_verify_case_prompt,
)
from spec_hub.workbench.sessions import SessionManager

STATIC_DIR = Path(__file__).resolve().parent / "static"

DRAFT_SYSTEM_GUARD = (
    "【Spec Hub 草稿阶段硬性约束】当前 Spec 处于草稿（draft）阶段："
    "禁止编写、修改或落地任何正式业务代码、工程配置或正式测试；"
    "仅允许只读勘探代码、完善 Spec 文档，以及在确实需要验证可行性时做隔离的临时原型验证（PoC），"
    "严禁把业务功能直接实现进项目源码。"
)


class ProjectAddReq(BaseModel):
    name: str | None = None
    root_path: str


class ProjectRenameReq(BaseModel):
    name: str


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
    no_hooks: bool = False


class TodoUpdateReq(BaseModel):
    checked: bool
    no_hooks: bool = False


class ArchiveReq(BaseModel):
    no_hooks: bool = False


class StartSpecSessionReq(BaseModel):
    phase: str | None = None
    command: str | None = None
    cols: int = 120
    rows: int = 32
    reuse_existing: bool = True
    resume: bool = True


class CreateSessionReq(BaseModel):
    project: str
    title: str = ""
    idea: str = ""
    command: str | None = None
    cols: int = 120
    rows: int = 32


class StartEnhanceSessionReq(BaseModel):
    command: str | None = None
    cols: int = 120
    rows: int = 32


class DispatchPhaseReq(BaseModel):
    phase: str
    cols: int = 120
    rows: int = 32


class VerifyItemReq(BaseModel):
    project: str
    name: str


class StartVerifySessionsReq(BaseModel):
    changed_projects: list[str] = []
    verifies: list[VerifyItemReq]
    note: str = ""
    command: str | None = None
    cols: int = 120
    rows: int = 32


class RestoreVerifySessionsReq(BaseModel):
    command: str | None = None
    cols: int = 120
    rows: int = 32


class StartChatSessionReq(BaseModel):
    label: str = ""
    command: str | None = None
    cols: int = 120
    rows: int = 32


class PluginInstallReq(BaseModel):
    source: str
    ref: str | None = None
    projects: list[str] | None = None


class PluginScopeReq(BaseModel):
    projects: list[str] = []
    all_projects: bool = False


def create_app(paths: HubPaths | None = None) -> FastAPI:
    cfg = paths or resolve_paths()
    service = SpecService(cfg)
    plugins = PluginRegistry(cfg)
    distiller = LessonDistiller(service, auto_start=True)
    sessions = SessionManager(
        service.store,
        on_session_end=lambda spec_id, csid: distiller.enqueue(spec_id, csid),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            sessions.close_all()
            distiller.stop()

    app = FastAPI(title="Spec Hub", version=__version__, lifespan=lifespan)
    app.state.paths = cfg
    app.state.service = service
    app.state.plugins = plugins
    app.state.sessions = sessions
    app.state.distiller = distiller

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _with_session(sp: dict[str, Any]) -> dict[str, Any]:
        sess = sessions.get_session_for_spec(sp["slug"])
        sp["session"] = sess.to_summary() if sess else None
        sp["sessions"] = sessions.list_sessions_for_spec(sp["slug"])
        sp["resumable_verify_count"] = (
            len(sessions.list_resumable_verify_sessions(sp["id"]))
            if sp.get("status") not in ("archived", "done") and sp.get("id") is not None
            else 0
        )
        return sp

    @app.exception_handler(HookBlockedError)
    async def _hook_blocked_handler(_req, exc: HookBlockedError):
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": str(exc),
                "blocked_by": exc.plugin_name,
                "event": exc.event,
                "reason": exc.reason,
                "hook_results": exc.results,
            },
        )

    @app.get("/")
    def index():
        index_html = STATIC_DIR / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=404, detail="index.html not found")
        return FileResponse(
            str(index_html),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/health")
    def health():
        win_build = None
        if sys.platform == "win32":
            try:
                win_build = int(sys.getwindowsversion().build)
            except Exception:
                win_build = None
        return {
            "ok": True,
            "data_dir": str(cfg.data_dir),
            "version": __version__,
            "release_date": __release_date__,
            "version_display": __version_display__,
            "platform": sys.platform,
            "windows_build": win_build,
        }

    # ── Projects ──────────────────────────────────────────────────────────

    @app.get("/api/projects")
    def list_projects():
        return service.list_projects()

    @app.post("/api/projects")
    def add_project(req: ProjectAddReq):
        root_str = req.root_path.strip()
        derived_name = (req.name or "").strip() or Path(root_str).expanduser().name
        if not derived_name:
            raise HTTPException(status_code=400, detail="Project name cannot be empty")
        try:
            return service.add_project(derived_name, root_str)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/projects/{name}")
    def rename_project(name: str, req: ProjectRenameReq):
        try:
            updated = service.rename_project(name, req.name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # Keep in-memory session summaries aligned with the new project name
        with sessions._lock:
            for s in sessions._sessions.values():
                if s.project_name == name:
                    s.project_name = updated["name"]
        return updated

    @app.post("/api/pick-directory")
    def pick_directory():
        picker = getattr(app.state, "pick_directory", None)
        if callable(picker):
            selected = picker()
            return {"path": selected or ""}
        # Fallback for browser-only (`spechub ui`) mode on Windows/desktop
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            selected = filedialog.askdirectory(title="选择项目根目录")
            root.destroy()
            return {"path": selected or ""}
        except Exception as exc:
            raise HTTPException(status_code=501, detail=f"系统目录选择器不可用: {exc}")

    @app.delete("/api/projects/{name}")
    def remove_project(name: str):
        # Stop any active sessions belonging to this project first
        for s in sessions.list_sessions():
            if s.get("project") == name and s.get("status") != "exited":
                sessions.stop_session(s["session_id"])
        try:
            return service.remove_project(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/projects/{name}/open-dir")
    def open_project_dir(name: str):
        proj = service.projects.get(name)
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{name}' not found")
        target = Path(proj["root_path"])
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"Directory not found: {target}")
        service._open_os_path(target)
        return {"project": name, "opened": str(target)}

    @app.post("/api/projects/{name}/import-specs")
    def import_project_specs(name: str):
        try:
            return service.import_project_specs(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ── Specs ─────────────────────────────────────────────────────────────

    @app.get("/api/specs")
    def list_specs(
        project: str | None = Query(default=None),
        status: str | None = Query(default=None),
        kind: str = Query(default="spec"),
        q: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ):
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
        return [_with_session(r) for r in rows]

    @app.post("/api/specs")
    def new_spec(req: SpecNewReq):
        try:
            return _with_session(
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
            return _with_session(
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
            return _with_session(service.show_spec(slug, include_content=True))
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
    def update_status(slug: str, req: StatusUpdateReq):
        try:
            updated = service.set_status(slug, req.status, no_hooks=req.no_hooks)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if updated.get("status") == "done" and updated.get("id") is not None:
            distiller.enqueue_pending_for_spec(updated["id"])
        return _with_session(updated)

    @app.post("/api/specs/{slug}/archive")
    def archive_spec(slug: str, req: ArchiveReq | None = None):
        try:
            archived = service.archive_spec(slug, no_hooks=req.no_hooks if req else False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        if archived.get("id") is not None:
            sessions.mark_spec_verify_sessions_closed(archived["id"])
            if not (archived.get("ext_data") or {}).get("exclude_from_search"):
                distiller.enqueue_pending_for_spec(archived["id"])
        return _with_session(archived)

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

    # ── Claude Sessions ───────────────────────────────────────────────────

    def _request_hook_base(request: Request) -> str | None:
        if sessions.server_base_url:
            return sessions.server_base_url
        host = request.url.hostname or ""
        if host in ("127.0.0.1", "localhost") and request.url.port:
            return f"{request.url.scheme}://{host}:{request.url.port}"
        return None

    @app.get("/api/distiller/status")
    def get_distiller_status():
        return distiller.get_status()

    @app.get("/api/sessions")
    def list_sessions():
        return sessions.list_sessions()

    @app.post("/api/sessions/{session_id}/hook")
    async def receive_session_hook(session_id: str, request: Request):
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        res = sessions.handle_claude_hook(session_id, payload)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        return res

    @app.post("/api/specs/{slug}/session")
    def start_spec_session(
        slug: str, request: Request, req: StartSpecSessionReq | None = None
    ):
        body = req or StartSpecSessionReq()
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        saved_csid = spec.get("claude_session_id")
        resumable_csid = (
            sessions.resolve_resumable_claude_session_id(
                spec_id=spec["id"],
                saved_csid=saved_csid,
                cwd=spec["project_root_path"],
            )
            if body.resume
            else None
        )
        should_resume = bool(resumable_csid)

        initial_prompt = None
        if body.phase and not should_resume:
            initial_prompt = (
                render_implement_phase_prompt(spec=spec, phase_id=body.phase).replace("\n", " ")
                + "\r"
            )

        is_draft = spec.get("status") == "draft"
        try:
            sess = sessions.start_session(
                project_id=spec["project_id"],
                project_name=spec["project"],
                cwd=spec["project_root_path"],
                mode="create" if is_draft else "implement",
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                command=body.command,
                claude_session_id=resumable_csid,
                resume=should_resume,
                initial_input=initial_prompt,
                cols=body.cols,
                rows=body.rows,
                reuse_existing=body.reuse_existing,
                hook_base_url=_request_hook_base(request),
                append_system_prompt=DRAFT_SYSTEM_GUARD if is_draft else None,
            )
            if sess.resumed and sess.claude_session_id and sess.claude_session_id != saved_csid:
                service.specs.set_claude_session_id(slug, sess.claude_session_id)
            return sess.to_summary()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/specs/{slug}/dispatch-phase")
    def dispatch_phase(slug: str, req: DispatchPhaseReq, request: Request):
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        # Auto-advance draft/saved spec to in_progress when dispatching a phase for execution
        if spec["status"] in ("draft", "saved"):
            spec = service.set_status(slug, "in_progress")

        prompt = render_implement_phase_prompt(spec=spec, phase_id=req.phase)
        one_line = (
            f"请开始实现 {spec['slug']} 的 {req.phase.upper()} 阶段"
            f"（Spec 路径：{spec['file_path']}），完成后用 spechub todo check 更新进度；"
            f"不要自动执行 git commit 或 git push，等人工 review 后再由用户发起提交。\r"
        )
        sess = sessions.get_session_for_spec(slug)
        if not sess or sess.compute_live_status() == "exited":
            saved_csid = spec.get("claude_session_id")
            resumable_csid = sessions.resolve_resumable_claude_session_id(
                spec_id=spec["id"],
                saved_csid=saved_csid,
                cwd=spec["project_root_path"],
            )
            sess = sessions.start_session(
                project_id=spec["project_id"],
                project_name=spec["project"],
                cwd=spec["project_root_path"],
                mode="implement",
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                claude_session_id=resumable_csid,
                resume=bool(resumable_csid),
                initial_input=one_line,
                cols=req.cols,
                rows=req.rows,
                reuse_existing=False,
                hook_base_url=_request_hook_base(request),
            )
            if sess.resumed and sess.claude_session_id and sess.claude_session_id != saved_csid:
                service.specs.set_claude_session_id(slug, sess.claude_session_id)
        else:
            sessions.submit_line(sess.session_id, one_line)
        return {
            "session": sess.to_summary(),
            "phase": req.phase.upper(),
            "status": spec["status"],
            "prompt_preview": prompt,
        }

    @app.post("/api/sessions/create-spec")
    def start_create_spec_session(req: CreateSessionReq, request: Request):
        import uuid as _uuid

        proj = service.projects.get(req.project)
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{req.project}' not found")

        # Immediately materialize a draft Spec record so it appears under "草稿" in the sidebar
        draft_title = (req.title or req.idea or f"{proj['name']} 新草稿").strip().splitlines()[0][:60]
        base_slug = f"{proj['name'].lower()}-draft-{_uuid.uuid4().hex[:6]}"
        draft_spec = service.new_spec(
            base_slug,
            project_name=proj["name"],
            title=draft_title,
        )

        prompt = render_create_spec_prompt(
            project_name=proj["name"],
            project_root=proj["root_path"],
            idea=req.idea,
        )
        kickstart = (
            f"请先运行 `spechub catalog --json` 自主检索跨项目历史 SPEC 与 LESSON（精读 0~3 篇最相关条目），"
            f"再帮我起草并完善 Spec「{draft_spec['code']}」（文件路径：{draft_spec['file_path']}），"
            f"初步想法：{req.idea or '待讨论'}。"
            f"注意：当前为草稿阶段，不要实现正式业务代码，仅限需求澄清、完善文档与必要的临时原型验证。\r"
        )
        try:
            sess = sessions.start_session(
                project_id=proj["id"],
                project_name=proj["name"],
                cwd=proj["root_path"],
                mode="create",
                spec_id=draft_spec["id"],
                spec_slug=draft_spec["slug"],
                command=req.command,
                initial_input=kickstart,
                cols=req.cols,
                rows=req.rows,
                reuse_existing=False,
                hook_base_url=_request_hook_base(request),
                append_system_prompt=DRAFT_SYSTEM_GUARD,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        draft_spec["session"] = sess.to_summary()
        return {
            "spec": draft_spec,
            "session": sess.to_summary(),
            "prompt": prompt,
        }

    @app.delete("/api/sessions/{session_id}")
    def stop_session(session_id: str):
        if not sessions.stop_session(session_id):
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        return {"ok": True, "session_id": session_id}

    # ── Verify Discovery & Parallel Verify Sessions ───────────────────────

    def _workspace_repo_map(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
        repos = discover_workspace_repos(
            spec["project"], spec["project_root_path"], include_verifies=False
        )
        return {r["name"]: r for r in repos}

    def _resolve_verify_target_project(
        spec: dict[str, Any], name: str, ws_map: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        if name in ws_map:
            r = ws_map[name]
            return {
                "id": spec["project_id"],
                "name": r["name"],
                "root_path": r["root_path"],
            }
        return service.projects.require(name)

    @app.get("/api/verifies")
    def list_verifies(projects: str | None = Query(default=None)):
        scanner = VerifyScanner(service.projects)
        project_filter = parse_csv_names(projects)
        try:
            return scanner.list_grouped_by_project(project_filter or None)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/api/specs/{slug}/verify-context")
    def get_spec_verify_context(slug: str):
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        repos = discover_workspace_repos(
            spec["project"], spec["project_root_path"], include_verifies=True
        )
        return {
            "spec_slug": spec["slug"],
            "root_project": spec["project"],
            "repos": repos,
        }

    @app.post("/api/specs/{slug}/verify-sessions")
    def start_verify_sessions(slug: str, req: StartVerifySessionsReq, request: Request):
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        if not req.verifies:
            raise HTTPException(status_code=400, detail="At least one verify case is required")

        ws_map = _workspace_repo_map(spec)

        # Validate changed_projects and all requested verify cases before spawning any PTY.
        try:
            changed_names = parse_csv_names(req.changed_projects)
            if changed_names:
                changed_projects = [
                    {"name": p["name"], "root_path": p["root_path"]}
                    for p in (_resolve_verify_target_project(spec, n, ws_map) for n in changed_names)
                ]
            else:
                changed_projects = [
                    {"name": spec["project"], "root_path": spec["project_root_path"]}
                ]

            resolved_targets: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for item in req.verifies:
                v_proj = _resolve_verify_target_project(spec, item.project, ws_map)
                v_case = find_project_verify(v_proj["name"], v_proj["root_path"], item.name)
                resolved_targets.append((v_proj, v_case))
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        hook_base = _request_hook_base(request)
        started_summaries: list[dict[str, Any]] = []
        started_ids: list[str] = []
        try:
            for v_proj, v_case in resolved_targets:
                output_dir = prepare_verify_output_dir(
                    v_proj["root_path"], v_case["name"], create=True
                )
                prompt = render_verify_case_prompt(
                    spec=spec,
                    verify_case=v_case,
                    verify_project_root=v_proj["root_path"],
                    changed_projects=changed_projects,
                    note=req.note,
                    output_dir=output_dir,
                )
                report_path = output_dir / "report.md"
                kickstart = (
                    f"请先完整阅读 {v_case['file_path']} 并立即执行本次 Verify 验证，"
                    f"完成后将结论报告写入 {report_path}；"
                    f"不要自动执行 git commit 或 git push。\r"
                )
                sess = sessions.start_session(
                    project_id=v_proj["id"],
                    project_name=v_proj["name"],
                    cwd=v_proj["root_path"],
                    mode="verify",
                    label=v_case["title"],
                    spec_id=spec["id"],
                    spec_slug=spec["slug"],
                    command=req.command,
                    resume=False,
                    reuse_existing=False,
                    initial_input=kickstart,
                    cols=req.cols,
                    rows=req.rows,
                    hook_base_url=hook_base,
                    append_system_prompt=prompt,
                    output_dir=output_dir,
                )
                started_ids.append(sess.session_id)
                started_summaries.append(sess.to_summary())
        except Exception as exc:
            for sid in started_ids:
                sessions.stop_session(sid)
            if isinstance(exc, FileNotFoundError):
                raise HTTPException(status_code=400, detail=str(exc))
            raise

        return {
            "spec_slug": spec["slug"],
            "sessions": started_summaries,
        }

    @app.post("/api/specs/{slug}/verify-sessions/restore")
    def restore_verify_sessions(
        slug: str,
        request: Request,
        req: RestoreVerifySessionsReq | None = None,
    ):
        body = req or RestoreVerifySessionsReq()
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        if spec.get("status") in ("archived", "done"):
            return {"spec_slug": spec["slug"], "sessions": []}

        restored = sessions.restore_verify_sessions_for_spec(
            spec_id=spec["id"],
            spec_slug=spec["slug"],
            command=body.command,
            cols=body.cols,
            rows=body.rows,
            hook_base_url=_request_hook_base(request),
        )
        return {
            "spec_slug": spec["slug"],
            "sessions": [s.to_summary() for s in restored],
        }

    @app.post("/api/specs/{slug}/chat-sessions")
    def start_chat_session(slug: str, req: StartChatSessionReq, request: Request):
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        existing_chat_count = sum(
            1 for s in sessions.list_sessions_for_spec(spec["slug"]) if s.get("mode") == "chat"
        )
        label = req.label.strip() or f"会话 {existing_chat_count + 1}"
        context_prompt = (
            "你正在 Spec Hub 的独立临时会话页签中工作（上下文独立于主开发会话，不会覆盖主会话进度）。\n"
            f"- 当前 Spec：`{spec['slug']}` — {spec['title']}\n"
            f"- 所属项目：`{spec['project']}`（`{spec['project_root_path']}`）\n"
            f"- Spec 文档路径：`{spec['file_path']}`\n"
            f"- 当前状态：`{spec['status']}`\n"
            "请等待用户的具体问题、排查或修复指令再行动；不要擅自修改无关代码或自动提交。"
        )
        try:
            sess = sessions.start_session(
                project_id=spec["project_id"],
                project_name=spec["project"],
                cwd=spec["project_root_path"],
                mode="chat",
                label=label,
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                command=req.command,
                resume=False,
                reuse_existing=False,
                cols=req.cols,
                rows=req.rows,
                hook_base_url=_request_hook_base(request),
                append_system_prompt=context_prompt,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {
            "spec_slug": spec["slug"],
            "session": sess.to_summary(),
        }

    @app.post("/api/specs/{slug}/enhance-session")
    def start_enhance_session(
        slug: str,
        request: Request,
        req: StartEnhanceSessionReq | None = None,
    ):
        body = req or StartEnhanceSessionReq()
        try:
            spec = service.show_spec(slug, include_content=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        if spec.get("kind") == "lesson" or spec.get("status") in ("done", "archived"):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cannot enhance a LESSON asset"
                    if spec.get("kind") == "lesson"
                    else f"Cannot enhance spec in '{spec['status']}' status"
                ),
            )

        prompt = render_enhance_spec_prompt(spec=spec)
        kickstart = (
            f"请对 Spec「{spec['code']}」（{spec['file_path']}）执行跨项目语义增强："
            "先读取该 Spec 原文并运行 `spechub catalog --json` 扫描历史 SPEC 与 LESSON，"
            "自主精读 0~3 篇最相关条目，输出红线/冲突/复用与修改建议；"
            "注意先给出建议，等我在终端确认后再写回文档。\r"
        )
        try:
            sess = sessions.start_session(
                project_id=spec["project_id"],
                project_name=spec["project"],
                cwd=spec["project_root_path"],
                mode="chat",
                label="语义增强",
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                command=body.command,
                resume=False,
                reuse_existing=False,
                initial_input=kickstart,
                cols=body.cols,
                rows=body.rows,
                hook_base_url=_request_hook_base(request),
                append_system_prompt=prompt,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {
            "spec_slug": spec["slug"],
            "session": sess.to_summary(),
            "prompt": prompt,
        }

    @app.websocket("/ws/terminal/{session_id}")
    async def ws_terminal(websocket: WebSocket, session_id: str, since: int = 0):
        session = sessions.get_session(session_id)
        if not session:
            await websocket.close(code=4404, reason="Session not found")
            return

        await websocket.accept()
        queue = session.subscribe(asyncio.get_running_loop())

        snapshot, latest_seq, truncated = session.snapshot_since(max(0, int(since or 0)))
        if snapshot:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "output",
                        "data": snapshot,
                        "seq": latest_seq,
                        "reset": truncated,
                    }
                )
            )
        if session.compute_live_status() == "exited":
            await websocket.send_text(json.dumps({"type": "exit", "status": "exited"}))

        async def _sender() -> None:
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        await websocket.send_text(
                            json.dumps({"type": "exit", "status": "exited"})
                        )
                        break
                    if event.get("type") == "output" and int(event.get("seq") or 0) <= latest_seq:
                        continue
                    await websocket.send_text(json.dumps(event))
            except Exception:
                pass

        sender_task = asyncio.create_task(_sender())
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    sessions.write_input(session_id, raw)
                    continue
                mtype = msg.get("type")
                if mtype == "input" and msg.get("data"):
                    sessions.write_input(session_id, str(msg["data"]))
                elif mtype == "resize":
                    sessions.resize(
                        session_id, int(msg.get("cols") or 120), int(msg.get("rows") or 32)
                    )
                elif mtype == "ping":
                    await websocket.send_text(
                        json.dumps({"type": "pong", "status": session.compute_live_status()})
                    )
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            session.unsubscribe(queue)
            sender_task.cancel()

    # ── Plugins ───────────────────────────────────────────────────────────

    @app.get("/api/plugins")
    def list_plugins():
        return plugins.list_all()

    @app.post("/api/plugins/install")
    def install_plugin(req: PluginInstallReq):
        try:
            return plugins.install(req.source, ref=req.ref, projects=req.projects)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/plugins/{name}")
    def uninstall_plugin(name: str):
        try:
            return plugins.uninstall(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/plugins/{name}/enable")
    def enable_plugin(name: str):
        try:
            return plugins.set_enabled(name, True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/plugins/{name}/disable")
    def disable_plugin(name: str):
        try:
            return plugins.set_enabled(name, False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/plugins/{name}/scope")
    def scope_plugin(name: str, req: PluginScopeReq):
        try:
            return plugins.set_scope(
                name, projects=req.projects, all_projects=req.all_projects
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    return app
