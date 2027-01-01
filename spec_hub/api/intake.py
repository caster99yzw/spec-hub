from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from spec_hub.api import _request_hook_base

if TYPE_CHECKING:
    from spec_hub.app import Services


class IntakeDaemonReq(BaseModel):
    enabled: bool
    poll_interval_seconds: int | None = None
    max_concurrent: int | None = None


class IntakePullReq(BaseModel):
    plugin: str | None = None


class IntakeDismissReq(BaseModel):
    reason: str = ""


def register(app: FastAPI, services: "Services") -> None:
    intake_repo = services.intake_repo
    intake_daemon = services.intake_daemon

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
