from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from spec_hub.core.plugin import PluginRollbackError

if TYPE_CHECKING:
    from spec_hub.app import Services


class PluginInstallReq(BaseModel):
    source: str
    ref: str | None = None
    projects: list[str] | None = None


class PluginScopeReq(BaseModel):
    projects: list[str] = []
    all_projects: bool = False


def register(app: FastAPI, services: "Services") -> None:
    plugins = services.plugins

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
