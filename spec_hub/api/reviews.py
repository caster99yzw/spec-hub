import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from spec_hub.api import _request_hook_base
from spec_hub.api.diff import _compute_repo_files_git_diffs
from spec_hub.config import PROMPTS_DIR, get_repo_root
from spec_hub.core import standards
from spec_hub.core.preferences import load_preferences
from spec_hub.core.review import describe_prompt_asset, render_reviewer_profile_prompt
from spec_hub.runtime.settings import Profile

if TYPE_CHECKING:
    from spec_hub.app import Services


REVIEWER_PROFILE_SLUG = "__reviewer_profile__"


class Decision(BaseModel):
    id: int
    action: str
    rule: str = ""
    local: bool | None = None
    exception: str | None = None


class Decisions(BaseModel):
    version: str
    decisions: list[Decision]


class StartReviewerSessionReq(BaseModel):
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32
    reuse_existing: bool = True
    resume: bool = True


def register(app: FastAPI, services: "Services") -> None:
    cfg = services.paths
    service = services.service
    sessions = services.sessions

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

    @app.get("/api/reviewer/decisions")
    def review_decisions():
        try:
            return standards.review(service.store)
        except (ValueError, sqlite3.Error, OSError) as exc:
            raise HTTPException(503, "无法读取建议或现有偏好，请检查配置后重新加载。") from exc

    @app.post("/api/reviewer/decisions")
    def decide(req: Decisions):
        try:
            standards.decide(service.store, req.version, [d.model_dump(exclude_none=True) for d in req.decisions])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(503, "更新失败，原偏好未改变。检查数据目录权限后重试。") from exc
        return {"ok": True}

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
            "suggestions": standards.counts(service.store),
            "session": sess.to_summary() if sess else None,
            "saved_claude_session_id": sessions.bindings.get_saved_reviewer_session_id(),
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
            sessions.bindings.resolve_resumable_reviewer_session_id(str(repo_root))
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
