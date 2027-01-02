from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from spec_hub.api import _request_hook_base
from spec_hub.core.draft import DRAFT_SYSTEM_GUARD
from spec_hub.core.spec_prompts import render_create_spec_prompt, render_enhance_spec_prompt
from spec_hub.runtime.bindings import binding
from spec_hub.runtime.settings import Profile

if TYPE_CHECKING:
    from spec_hub.app import Services


class StartSpecSessionReq(BaseModel):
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


class StartChatSessionReq(BaseModel):
    label: str = ""
    command: str | None = None
    profile: Profile | None = None
    cols: int = 120
    rows: int = 32


def register(app: FastAPI, services: "Services") -> None:
    service = services.service
    sessions = services.sessions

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
            sessions.bindings.resolve_resumable_claude_session_id(
                spec_id=spec["id"],
                saved_csid=saved_csid,
                cwd=spec["project_root_path"],
            )
            if body.resume
            else None
        )
        role = "lesson" if spec.get("kind") == "lesson" else "main"
        is_lesson = spec.get("kind") == "lesson"
        is_draft = (not is_lesson) and spec.get("status") in {"draft", "saved"}
        if body.resume and not is_lesson and spec["status"] == "in_progress":
            # Reopening an old misrouted task restores the guarded terminal for
            # inspection. Only explicit phase dispatch starts implementation.
            previous = binding(service.store, spec["slug"], spec["project_root_path"], role)
            is_draft = bool(previous and previous["mode"] == "create")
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

    @app.post("/api/sessions/create-spec")
    def start_create_spec_session(req: CreateSessionReq, request: Request):
        proj = service.projects.get(req.project)
        if not proj:
            raise HTTPException(status_code=404, detail=f"Project '{req.project}' not found")

        title = (req.title.strip() or req.idea.strip() or f"{proj['name']} 新草稿").splitlines()[0][:60]
        try:
            draft_spec, sess = services.drafting.start(
                proj, title, req.idea, command=req.command, profile=req.profile,
                cols=req.cols, rows=req.rows, hook_base_url=_request_hook_base(request),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        draft_spec["session"] = sess.to_summary()
        return {
            "spec": draft_spec,
            "session": sess.to_summary(),
            "prompt": render_create_spec_prompt(
                project_name=proj["name"], project_root=proj["root_path"], idea=req.idea,
            ),
        }


    @app.delete("/api/sessions/{session_id}")
    def stop_session(session_id: str):
        if not sessions.stop_session(session_id):
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found")
        return {"ok": True, "session_id": session_id}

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
