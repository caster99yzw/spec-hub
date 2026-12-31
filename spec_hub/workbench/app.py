"""FastAPI 127.0.0.1 Web workbench — 1:1 HTTP/WebSocket surface over business services."""

from __future__ import annotations

import asyncio
import difflib
import json
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
import sys
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.archives.service import ArchiveService
from spec_hub.agents import codex
from spec_hub.agents.settings import EFFORTS, Profile, Settings, binding, latest_threads, load_settings, save_settings
from spec_hub.intake import IntakeDaemon, IntakeRepository
from spec_hub.plugins import HookBlockedError, HookDispatcher, PluginRegistry
from spec_hub.plugins.registry import PluginRollbackError
from spec_hub.reviews import load_preferences
from spec_hub.specs import SpecService
from spec_hub.storage import HubPaths, resolve_paths
from spec_hub.storage.paths import get_repo_root
from spec_hub.verifies import (
    VerifyScanner,
    discover_workspace_repos,
    find_project_verify,
    parse_csv_names,
    prepare_verify_output_dir,
)
from spec_hub.workbench.distiller import LessonDistiller
from spec_hub.workbench.prompts import (
    PROMPTS_DIR,
    describe_prompt_asset,
    render_create_spec_prompt,
    render_enhance_spec_prompt,
    render_implement_phase_prompt,
    render_reviewer_profile_prompt,
    render_verify_case_prompt,
)
from spec_hub.workbench.sessions import SessionManager
from spec_hub.workflow import (
    WorkflowEngine,
    WorkflowEvent,
    WorkflowStore,
    build_phase_dispatch_line,
    build_spec_draft_kickstart_line,
    initial_workflow_state,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
REVIEWER_PROFILE_SLUG = "__reviewer_profile__"


def _run_git_silent(args: list[str], *, cwd: str | Path, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(["git", *args], **kwargs)


def _compute_file_git_diff(file_path: str | Path | None) -> str:
    """Return unified diff vs HEAD for a tracked/untracked file inside a git repo, or '' if clean/outside git."""
    if not file_path:
        return ""
    p = Path(file_path)
    if not p.is_file():
        return ""
    try:
        resolved = p.resolve()
        top = _run_git_silent(["rev-parse", "--show-toplevel"], cwd=resolved.parent, timeout=2.0)
        if top.returncode != 0 or not top.stdout.strip():
            return ""
        repo_root = Path(top.stdout.strip()).resolve()
        rel = resolved.relative_to(repo_root).as_posix()

        res = _run_git_silent(["diff", "--no-color", "HEAD", "--", rel], cwd=repo_root, timeout=3.0)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout

        st = _run_git_silent(["status", "--porcelain", "--", rel], cwd=repo_root, timeout=2.0)
        if st.returncode == 0 and st.stdout.startswith("??"):
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            return "".join(
                difflib.unified_diff(
                    [],
                    lines,
                    fromfile="/dev/null",
                    tofile=f"b/{rel}",
                )
            )
    except Exception:
        return ""
    return ""


def _compute_repo_files_git_diffs(
    repo_root: Path,
    file_paths: list[Path],
) -> dict[Path, str]:
    """Batch-compute unified diffs for multiple files in the same git repo using at most 2 silent git calls."""
    if not file_paths:
        return {}
    resolved_root = repo_root.resolve()
    rel_map: dict[str, Path] = {}
    for fp in file_paths:
        try:
            r = fp.resolve()
            rel = r.relative_to(resolved_root).as_posix()
            rel_map[rel] = r
        except Exception:
            continue
    if not rel_map:
        return {}

    diffs: dict[Path, str] = {}
    rels = list(rel_map.keys())
    try:
        res = _run_git_silent(["diff", "--no-color", "HEAD", "--", *rels], cwd=resolved_root, timeout=3.0)
        if res.returncode == 0 and res.stdout.strip():
            cur_rel: str | None = None
            buf: list[str] = []
            for line in res.stdout.splitlines(keepends=True):
                if line.startswith("diff --git "):
                    if cur_rel and cur_rel in rel_map and buf:
                        diffs[rel_map[cur_rel]] = "".join(buf)
                    buf = [line]
                    # Parse `diff --git a/<path> b/<path>`
                    parts = line.strip().split(" b/", 1)
                    cur_rel = parts[1].strip('"') if len(parts) == 2 else None
                else:
                    buf.append(line)
            if cur_rel and cur_rel in rel_map and buf:
                diffs[rel_map[cur_rel]] = "".join(buf)

        # Check untracked files in one shot
        st = _run_git_silent(["status", "--porcelain", "--", *rels], cwd=resolved_root, timeout=2.0)
        if st.returncode == 0 and st.stdout.strip():
            for line in st.stdout.splitlines():
                if not line.startswith("?? "):
                    continue
                rel = line[3:].strip().strip('"')
                if rel in rel_map and rel_map[rel] not in diffs:
                    target = rel_map[rel]
                    if target.is_file():
                        flines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                        diffs[target] = "".join(
                            difflib.unified_diff([], flines, fromfile="/dev/null", tofile=f"b/{rel}")
                        )
    except Exception:
        return diffs
    return diffs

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


class PublishReq(BaseModel):
    target: dict[str, str]
    policy: str


class ArchiveReq(BaseModel):
    no_hooks: bool = False
    exclude_from_search: bool = False


class StartSpecSessionReq(BaseModel):
    phase: str | None = None
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32
    reuse_existing: bool = True
    resume: bool = True


class CreateSessionReq(BaseModel):
    project: str
    title: str = ""
    idea: str = ""
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32


class StartEnhanceSessionReq(BaseModel):
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32


class StartReviewerSessionReq(BaseModel):
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32
    reuse_existing: bool = True
    resume: bool = True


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
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32


class RestoreVerifySessionsReq(BaseModel):
    command: str | None = None
    cols: int = 120
    rows: int = 32


class StartChatSessionReq(BaseModel):
    label: str = ""
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32


class PluginInstallReq(BaseModel):
    source: str
    ref: str | None = None
    projects: list[str] | None = None


class PluginScopeReq(BaseModel):
    projects: list[str] = []
    all_projects: bool = False


class IntakeDaemonReq(BaseModel):
    enabled: bool
    poll_interval_seconds: int | None = None
    max_concurrent: int | None = None


class IntakePullReq(BaseModel):
    plugin: str | None = None


class IntakeDismissReq(BaseModel):
    reason: str = ""


def create_app(paths: HubPaths | None = None) -> FastAPI:
    cfg = paths or resolve_paths()
    service = SpecService(cfg)
    plugins = PluginRegistry(cfg)
    distiller = LessonDistiller(service, auto_start=True)
    sessions = SessionManager(
        service.store,
        on_session_end=lambda spec_id, csid: distiller.enqueue(spec_id, csid),
    )
    workflow = WorkflowStore(service.store)
    workflow_engine = WorkflowEngine(service, sessions, workflow)
    sessions.on_session_stop = workflow_engine.handle_session_stop
    sessions.on_user_prompt = workflow_engine.handle_user_prompt
    intake_repo = IntakeRepository(service.store)
    intake_daemon = IntakeDaemon(
        service=service,
        sessions=sessions,
        workflow=workflow,
        repo=intake_repo,
        dispatcher=HookDispatcher(cfg, plugins),
        draft_system_prompt=DRAFT_SYSTEM_GUARD,
        auto_start=True,
    )
    distiller.visible_distill_launcher = (
        lambda spec, csid, tpath, extra_paths=None: workflow_engine.start_visible_lesson_distill(
            spec=spec,
            claude_session_id=csid,
            transcript_path=tpath,
            extra_transcript_paths=extra_paths,
        )
    )

    def after_archive(archived):
        if archived.get("id") is not None:
            sessions.mark_spec_verify_sessions_closed(archived["id"])
            if (
                archived.get("kind") != "lesson"
                and not (archived.get("ext_data") or {}).get("exclude_from_search")
            ):
                distiller.enqueue_pending_for_spec(archived["id"])

    def after_publish(archived):
        for item in sessions.list_sessions_for_spec(archived["slug"]):
            if item["status"] in ("idle", "exited"):
                sessions.stop_session(item["session_id"])
        after_archive(archived)

    archives = ArchiveService(service, sessions, after_publish)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            intake_daemon.stop()
            archives.close()
            sessions.close_all()
            distiller.stop()

    app = FastAPI(title="Spec Hub", version=__version__, lifespan=lifespan)
    app.state.archives = archives
    app.state.paths = cfg
    app.state.service = service
    app.state.plugins = plugins
    app.state.sessions = sessions
    app.state.distiller = distiller
    app.state.workflow = workflow
    app.state.workflow_engine = workflow_engine
    app.state.intake_repo = intake_repo
    app.state.intake_daemon = intake_daemon

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _with_session(
        sp: dict[str, Any],
        *,
        wf_map: dict[str, dict[str, Any]] | None = None,
        threads: dict[int, str | None] | None = None,
        verifies: dict[int, list] | None = None,
        jobs: dict | None = None,
    ) -> dict[str, Any]:
        sess = sessions.get_session_for_spec(sp["slug"])
        sp["session"] = sess.to_summary() if sess else None
        spec_id = sp["id"]
        if sp["status"] == "in_progress":
            job = (jobs if jobs is not None else archives.jobs(spec_id)).get(spec_id)
            if job:
                sp["archive_job"] = {k: v for k, v in job.items() if k not in ("nonce", "owner")}
        if threads is None:
            threads = latest_threads(service.store, [spec_id])
        sp["codex_thread_id"] = threads.get(spec_id)
        sp["sessions"] = sessions.list_sessions_for_spec(sp["slug"])
        sp["resumable_verify_count"] = 0
        if sp.get("status") not in ("archived", "done"):
            if verifies is None:
                verifies = sessions.resumable_verify_by_spec([spec_id])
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

    @app.exception_handler(RuntimeError)
    async def _runtime_error(_req, exc: RuntimeError):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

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

    @app.get("/api/agents")
    def agents():
        return {
            "settings": load_settings(service.store),
            "installed": {name: bool(shutil.which(name)) for name in EFFORTS},
            "efforts": EFFORTS,
        }

    @app.put("/api/agents")
    def update_agents(settings: Settings):
        save_settings(service.store, settings)
        return settings

    @app.get("/api/agents/codex/models")
    def codex_models():
        try:
            return codex.models()
        except (OSError, RuntimeError) as exc:
            raise HTTPException(503, str(exc)) from exc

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
        wf_map = workflow.list_states_map()
        threads = latest_threads(service.store, [r["id"] for r in rows])
        verifies = sessions.resumable_verify_by_spec(
            [r["id"] for r in rows if r["status"] not in ("archived", "done")]
        )
        jobs = archives.jobs()
        return [_with_session(r, wf_map=wf_map, threads=threads, verifies=verifies, jobs=jobs) for r in rows]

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
            doc = _with_session(service.show_spec(slug, include_content=True))
            doc["diff"] = _compute_file_git_diff(doc.get("file_path"))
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

    @app.get("/api/specs/{slug}/publication")
    def preview_publication(slug: str):
        try:
            return archives.preview(slug)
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
    def archive_spec(slug: str, req: ArchiveReq | None = None):
        try:
            archived = service.archive_spec(
                slug,
                no_hooks=req.no_hooks if req else False,
                exclude_from_search=req.exclude_from_search if req else False,
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        after_archive(archived)
        return _with_session(archived)

    @app.delete("/api/specs/{slug}")
    def delete_lesson_endpoint(slug: str):
        try:
            existing = service.specs.get(slug)
            if not existing:
                raise KeyError(f"Lesson '{slug}' not found")
            if existing.get("kind") != "lesson":
                raise ValueError(f"Only lessons can be physically deleted (got '{existing['kind']}')")
            if existing.get("id") is not None:
                sessions.mark_spec_verify_sessions_closed(existing["id"])
            deleted = service.delete_lesson(existing["slug"])
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"ok": True, "deleted": deleted}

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

    # ── Agent Sessions ───────────────────────────────────────────────────

    def _request_hook_base(request: Request) -> str | None:
        if sessions.server_base_url:
            return sessions.server_base_url
        host = request.url.hostname or ""
        if host in ("127.0.0.1", "localhost") and request.url.port:
            base = f"{request.url.scheme}://{host}:{request.url.port}"
            sessions.server_base_url = base
            return base
        return None

    @app.get("/api/active-work")
    def get_active_work():
        """Return active in-progress specs and distilling lessons for window-close confirmation."""
        in_progress = [
            {"code": s["code"], "slug": s["slug"], "title": s["title"], "kind": "spec"}
            for s in service.list_specs(status="in_progress", kind="spec", sync=False)
        ]
        distilling = [
            {"code": l["code"], "slug": l["slug"], "title": l["title"], "kind": "lesson"}
            for l in service.list_specs(status="draft", kind="lesson", sync=False)
        ]
        return {
            "has_active": bool(in_progress or distilling),
            "in_progress": in_progress,
            "distilling": distilling,
        }

    @app.post("/api/app/confirm-close")
    def confirm_app_close():
        closer = getattr(app.state, "confirm_app_close", None)
        if callable(closer):
            closer()
            return {"ok": True}
        return {"ok": False}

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

        if spec.get("kind") == "lesson" and spec.get("status") not in ("draft", "in_progress"):
            raise HTTPException(
                status_code=400,
                detail="Saved/archived LESSON assets are read-only and do not allow agent sessions",
            )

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
        role = "lesson" if spec.get("kind") == "lesson" else "main"
        prior = binding(service.store, slug, spec["project_root_path"], role) if body.resume else None
        should_resume = bool(resumable_csid or (prior and prior["thread_id"]))

        initial_prompt = None
        if body.phase and not should_resume:
            initial_prompt = (
                render_implement_phase_prompt(spec=spec, phase_id=body.phase).replace("\n", " ")
                + "\r"
            )
            workflow_engine.dispatch_event(
                spec["slug"],
                WorkflowEvent("PhaseDispatched", {"phase_id": body.phase.upper()}),
                kind=spec.get("kind") or "spec",
                status=spec["status"],
            )

        is_lesson = spec.get("kind") == "lesson"
        is_draft = (not is_lesson) and spec.get("status") == "draft"
        try:
            sess = sessions.start_session(
                project_id=spec["project_id"],
                project_name=spec["project"],
                cwd=spec["project_root_path"],
                mode="create" if is_draft else "implement",
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                command=body.command,
                profile=body.profile,
                claude_session_id=resumable_csid,
                role=role,
                resume=body.resume,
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
        wf_state, _ = workflow_engine.dispatch_event(
            spec["slug"],
            WorkflowEvent("PhaseDispatched", {"phase_id": req.phase.upper()}),
            kind=spec.get("kind") or "spec",
            status=spec["status"],
        )

        prompt = render_implement_phase_prompt(spec=spec, phase_id=req.phase)
        one_line = build_phase_dispatch_line(
            spec["slug"], req.phase.upper(), file_path=spec["file_path"]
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
                resume=True,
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
            "workflow": wf_state.to_dict(),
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
        workflow_engine.dispatch_event(
            draft_spec["slug"],
            WorkflowEvent("SpecDraftStarted", {}),
            kind="spec",
            status="draft",
        )

        prompt = render_create_spec_prompt(
            project_name=proj["name"],
            project_root=proj["root_path"],
            idea=req.idea,
        )
        kickstart = build_spec_draft_kickstart_line(
            draft_spec["code"], file_path=draft_spec["file_path"], idea=req.idea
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
                profile=req.profile,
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
                    profile=req.profile,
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
        if spec.get("kind") == "lesson" and spec.get("status") not in ("draft", "in_progress"):
            raise HTTPException(
                status_code=400,
                detail="Saved/archived LESSON assets are read-only and do not allow agent sessions",
            )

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
                profile=req.profile,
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
                role="enhance",
                spec_id=spec["id"],
                spec_slug=spec["slug"],
                command=body.command,
                profile=body.profile,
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

    # ── Reviewer Persona & Spec Hub Skill Iteration Workspace ────────────────

    def _collect_reviewer_assets() -> list[dict[str, Any]]:
        prefs = load_preferences(cfg.preferences_dir)
        prompt_files = (
            sorted(p for p in PROMPTS_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".md")
            if PROMPTS_DIR.is_dir()
            else []
        )
        all_paths = [Path(pref.source_path) for pref in prefs if Path(pref.source_path).is_file()] + list(prompt_files)
        diff_map = _compute_repo_files_git_diffs(get_repo_root(), all_paths)

        assets: list[dict[str, Any]] = []
        for pref in prefs:
            p = Path(pref.source_path)
            resolved_p = p.resolve()
            raw_content = p.read_text(encoding="utf-8") if p.is_file() else pref.body
            mtime_ns = p.stat().st_mtime_ns if p.is_file() else 0
            assets.append(
                {
                    "id": pref.id,
                    "group": "preference",
                    "group_label": "工程偏好",
                    "title": f"偏好 · {pref.title}",
                    "scope": list(pref.scopes),
                    "origin": pref.origin,
                    "file_path": str(resolved_p),
                    "mtime_ns": mtime_ns,
                    "content": raw_content,
                    "diff": diff_map.get(resolved_p, ""),
                }
            )
        review_prompt_assets: list[dict[str, Any]] = []
        exec_prompt_assets: list[dict[str, Any]] = []
        for pf in prompt_files:
            resolved_pf = pf.resolve()
            raw_content = pf.read_text(encoding="utf-8")
            mtime_ns = pf.stat().st_mtime_ns
            group, group_label, display_title = describe_prompt_asset(pf.stem)
            entry = {
                "id": f"prompt:{pf.stem}",
                "group": group,
                "group_label": group_label,
                "title": display_title,
                "scope": [],
                "origin": "builtin",
                "file_path": str(resolved_pf),
                "mtime_ns": mtime_ns,
                "content": raw_content,
                "diff": diff_map.get(resolved_pf, ""),
            }
            if group == "review_prompt":
                review_prompt_assets.append(entry)
            else:
                exec_prompt_assets.append(entry)
        assets.extend(review_prompt_assets)
        assets.extend(exec_prompt_assets)
        return assets

    @app.get("/api/reviewer/profile")
    def get_reviewer_profile():
        repo_root = get_repo_root()
        assets = _collect_reviewer_assets()
        sess = sessions.get_session_for_spec(REVIEWER_PROFILE_SLUG)
        if sess and sess.compute_live_status() == "exited":
            sess = None
        return {
            "repo_root": str(repo_root),
            "preferences_dir": str(cfg.preferences_dir),
            "prompts_dir": str(PROMPTS_DIR.resolve()),
            "assets": assets,
            "session": sess.to_summary() if sess else None,
            "saved_claude_session_id": sessions.get_saved_reviewer_session_id(),
        }

    @app.post("/api/reviewer/session")
    def start_reviewer_session(
        request: Request,
        req: StartReviewerSessionReq | None = None,
    ):
        body = req or StartReviewerSessionReq()
        repo_root = get_repo_root()
        sys_prompt = render_reviewer_profile_prompt(
            repo_root=repo_root,
            preferences_dir=cfg.preferences_dir,
        )
        resumable_csid = (
            sessions.resolve_resumable_reviewer_session_id(str(repo_root))
            if body.resume
            else None
        )
        # Prefer registered `spec-hub` project id if present; otherwise run detached from DB projects table.
        hub_proj = service.projects.get("spec-hub")
        try:
            sess = sessions.start_session(
                project_id=hub_proj["id"] if hub_proj else None,
                project_name=hub_proj["name"] if hub_proj else "spec-hub",
                cwd=str(repo_root),
                mode="reviewer",
                label="Reviewer 人设",
                spec_id=None,
                spec_slug=REVIEWER_PROFILE_SLUG,
                command=body.command,
                profile=body.profile,
                claude_session_id=resumable_csid,
                resume=body.resume,
                cols=body.cols,
                rows=body.rows,
                reuse_existing=body.reuse_existing,
                hook_base_url=_request_hook_base(request),
                append_system_prompt=sys_prompt,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"启动 Reviewer 会话失败: {exc}")
        return {
            "repo_root": str(repo_root),
            "session": sess.to_summary(),
            "prompt": sys_prompt,
        }

    # ── Intake Pool & Auto-Claim Daemon ─────────────────────────────────────

    @app.get("/api/intake/orders")
    def list_intake_orders(
        status: str | None = Query(default=None),
        project: str | None = Query(default=None),
    ):
        try:
            orders = intake_repo.list_orders(status=status, project=project)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {
            "orders": orders,
            "daemon": intake_daemon.get_status(),
        }

    @app.post("/api/intake/pull")
    def trigger_intake_pull(req: IntakePullReq | None = None):
        body = req or IntakePullReq()
        try:
            res = intake_daemon.pull_now(plugin_name=body.plugin)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {
            "pull": res,
            "orders": intake_repo.list_orders(),
            "daemon": intake_daemon.get_status(),
        }

    @app.post("/api/intake/daemon")
    def set_intake_daemon(req: IntakeDaemonReq, request: Request):
        _request_hook_base(request)
        status = intake_daemon.set_enabled(
            req.enabled,
            poll_interval_seconds=req.poll_interval_seconds,
            max_concurrent=req.max_concurrent,
        )
        return {"daemon": status}

    @app.post("/api/intake/orders/{order_id}/dismiss")
    def dismiss_intake_order(order_id: int, req: IntakeDismissReq | None = None):
        body = req or IntakeDismissReq()
        try:
            order = intake_repo.dismiss(order_id, reason=body.reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"order": order}

    @app.websocket("/ws/terminal/{session_id}")
    async def ws_terminal(websocket: WebSocket, session_id: str, since: int = 0):
        origin = websocket.headers.get("origin")
        if origin and origin not in {f"{scheme}://{websocket.headers.get('host')}" for scheme in ("http", "https")}:
            await websocket.close(code=4403, reason="Unexpected origin")
            return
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
        except PluginRollbackError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail="插件目录或注册表被占用或无写入权限") from exc
        except (FileNotFoundError, FileExistsError, ValueError, RuntimeError) as exc:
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
