"""Assemble the local application and own its process lifecycle."""

from contextlib import ExitStack, asynccontextmanager
from functools import partial

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from spec_hub import __version__
from spec_hub.api import intake, plugins, projects, reviews, sessions, specs, system, terminal, verifies
from spec_hub.config import HubPaths, resolve_paths
from spec_hub.core.archive import ArchiveService
from spec_hub.core.distill import LessonDistiller
from spec_hub.core.draft import Drafting
from spec_hub.core.hooks import HookBlockedError, HookDispatcher
from spec_hub.core.intake import IntakeDaemon, IntakeRepository
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService
from spec_hub.core.verify_recovery import VerifyRecovery
from spec_hub.core.workflow_actions import WorkflowCoordinator
from spec_hub.core.workflow_store import WorkflowStore
from spec_hub.runtime.agent import AgentRuntime
from spec_hub.core.standards import session_context
from spec_hub_web import STATIC_DIR


class Services:
    """One workbench instance. Construction does not start background workers."""

    def __init__(self, paths: HubPaths | None = None):
        cfg = paths or resolve_paths()
        plugins = PluginRegistry(cfg)
        dispatcher = HookDispatcher(cfg, plugins)
        service = SpecService(cfg, hook_runner=dispatcher)
        sessions = AgentRuntime(service.store, session_environment=dispatcher.session_environment)
        sessions.session_context = partial(session_context, service.store)
        verify_recovery = VerifyRecovery(sessions)
        workflow = WorkflowStore(service.store)
        distiller = LessonDistiller(
            service, sessions=sessions, auto_start=False,
            visible_distill_launcher=partial(service.lessons.start_visible, sessions, workflow),
        )
        coordinator = WorkflowCoordinator(service, sessions, workflow)
        coordinator.distiller = distiller
        sessions.on_session_end = distiller.enqueue
        sessions.on_session_stop = coordinator.handle_session_stop
        sessions.on_user_prompt = coordinator.handle_user_prompt
        intake_repo = IntakeRepository(service.store)
        self.drafting = Drafting(service, sessions, workflow, intake_repo, dispatcher)
        intake_daemon = IntakeDaemon(
            list_projects=service.projects.list_all, launch=self.drafting.launch_order,
            repo=intake_repo, dispatcher=dispatcher, auto_start=False,
        )
        self.archives = ArchiveService(service, sessions, verify_recovery, distiller)
        sessions.on_archive_prompt = self.archives.change_request
        self.paths = cfg
        self.service = service
        self.plugins = plugins
        self.sessions = sessions
        self.verify_recovery = verify_recovery
        self.distiller = distiller
        self.workflow = workflow
        self.coordinator = coordinator
        self.intake_repo = intake_repo
        self.intake_daemon = intake_daemon

    def start(self):
        self.sessions.start()
        self.distiller.start()
        self.intake_daemon.start()

    def close(self):
        with ExitStack() as stack:
            stack.callback(self.distiller.stop)
            stack.callback(self.sessions.close_all)
            stack.callback(self.archives.close)
            stack.callback(self.intake_daemon.stop)


class WorkbenchAssets(StaticFiles):
    async def get_response(self, path, scope):
        if path.lower().endswith((".py", ".pyc", ".pyo")):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


def create_app(paths: HubPaths | None = None) -> FastAPI:
    services = Services(paths)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            services.start()
            yield
        finally:
            services.close()

    app = FastAPI(title="Spec Hub", version=__version__, lifespan=lifespan)
    for name, value in vars(services).items():
        setattr(app.state, name, value)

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

    for module in (system, projects, specs, sessions, verifies, reviews, intake, terminal, plugins):
        module.register(app, services)

    if STATIC_DIR.is_dir():
        app.mount("/static", WorkbenchAssets(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index():
        index_html = STATIC_DIR / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=404, detail="index.html not found")
        return FileResponse(
            str(index_html),
            headers={"Cache-Control": "no-store"},
        )

    return app
