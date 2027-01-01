import shutil
import sys
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.runtime import codex_models as codex
from spec_hub.runtime.settings import EFFORTS, Settings, load_settings, save_settings

if TYPE_CHECKING:
    from spec_hub.app import Services


def register(app: FastAPI, services: "Services") -> None:
    cfg = services.paths
    service = services.service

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
