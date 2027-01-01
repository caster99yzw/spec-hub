from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from spec_hub.api import _request_hook_base
from spec_hub.core.verify import plan_verifications, start_managed
from spec_hub.core.verify_scan import VerifyScanner, discover_workspace_repos, parse_csv_names
from spec_hub.runtime.settings import Profile

if TYPE_CHECKING:
    from spec_hub.app import Services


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


def register(app: FastAPI, services: "Services") -> None:
    service = services.service
    sessions = services.sessions
    verify_recovery = services.verify_recovery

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

        try:
            plans = plan_verifications(
                service.projects, spec, [(item.project, item.name) for item in req.verifies],
                req.changed_projects, req.note,
            )
        except (KeyError, FileNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        try:
            summaries = start_managed(
                sessions, plans, command=req.command, profile=req.profile,
                cols=req.cols, rows=req.rows, hook_base_url=_request_hook_base(request),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"spec_slug": spec["slug"], "sessions": summaries}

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

        restored = verify_recovery.restore_verify_sessions_for_spec(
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
