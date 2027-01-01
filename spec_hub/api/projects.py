from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

if TYPE_CHECKING:
    from spec_hub.app import Services


class ProjectAddReq(BaseModel):
    name: str | None = None
    root_path: str


class ProjectRenameReq(BaseModel):
    name: str


def register(app: FastAPI, services: "Services") -> None:
    service = services.service
    sessions = services.sessions

    @app.get("/api/projects")
    def list_projects():
        return service.projects.list_all()

    @app.post("/api/projects")
    def add_project(req: ProjectAddReq):
        root_str = req.root_path.strip()
        derived_name = (req.name or "").strip() or Path(root_str).expanduser().name
        if not derived_name:
            raise HTTPException(status_code=400, detail="Project name cannot be empty")
        try:
            return service.projects.register(derived_name, root_str)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.patch("/api/projects/{name}")
    def rename_project(name: str, req: ProjectRenameReq):
        try:
            updated = service.projects.rename(name, req.name)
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
            return service.projects.remove(name)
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
