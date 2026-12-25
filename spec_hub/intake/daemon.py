"""Workbench-hosted intake daemon: periodic plugin pull and immediate visible draft launch."""

from __future__ import annotations

import threading
import uuid
from typing import TYPE_CHECKING, Any

from spec_hub.intake.repository import IntakeRepository, pull_intake_plugins
from spec_hub.plugins import HookDispatcher, PluginRegistry
from spec_hub.specs import SpecService
from spec_hub.storage import utc_now_iso
from spec_hub.workflow import (
    WorkflowEvent,
    WorkflowStore,
    build_spec_draft_kickstart_line,
)

if TYPE_CHECKING:
    from spec_hub.workbench.sessions import SessionManager


class IntakeDaemon:
    """Lightweight scheduling loop hosted inside the Spec Hub workbench process.

    - Strictly Pull-Only: polls enabled `intake_pull` local plugins into `intake_orders`.
    - Immediately claims every `queued` order by creating a central `draft` Spec,
      dispatching `SpecDraftStarted` into `WorkflowStore`, launching a visible Claude
      draft terminal, and firing `after_intake_claimed`. Because drafting never modifies
      target repository source code, orders do not block each other on concurrency locks.
    """

    def __init__(
        self,
        *,
        service: SpecService,
        sessions: SessionManager,
        workflow: WorkflowStore,
        repo: IntakeRepository | None = None,
        dispatcher: HookDispatcher | None = None,
        draft_system_prompt: str | None = None,
        auto_start: bool = True,
    ) -> None:
        self.service = service
        self.sessions = sessions
        self.workflow = workflow
        self.repo = repo or IntakeRepository(service.store)
        self.dispatcher = dispatcher or HookDispatcher(service.paths, PluginRegistry(service.paths))
        self.draft_system_prompt = draft_system_prompt

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._tick_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_tick_at = ""
        self._last_error = ""

        if auto_start:
            self.start()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="spechub-intake-daemon",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def get_status(self) -> dict[str, Any]:
        settings = self.repo.get_settings()
        return {
            "enabled": settings["enabled"],
            "poll_interval_seconds": settings["poll_interval_seconds"],
            "thread_alive": bool(self._thread and self._thread.is_alive()),
            "last_tick_at": self._last_tick_at,
            "last_error": self._last_error,
        }

    def set_enabled(
        self,
        enabled: bool,
        *,
        poll_interval_seconds: int | None = None,
        max_concurrent: int | None = None,
    ) -> dict[str, Any]:
        self.repo.update_settings(
            enabled=enabled,
            poll_interval_seconds=poll_interval_seconds,
            max_concurrent=max_concurrent,
        )
        if enabled:
            self._wake_event.set()
        return self.get_status()

    def pull_now(self, plugin_name: str | None = None) -> dict[str, Any]:
        """Trigger an immediate pull from enabled `intake_pull` plugins."""
        registered = [p["name"] for p in self.service.list_projects()]
        return pull_intake_plugins(
            repo=self.repo,
            dispatcher=self.dispatcher,
            registered_projects=registered,
            plugin_name=plugin_name,
        )

    def _claim_and_launch_one(self, *, command: str | None = None) -> tuple[bool, dict[str, Any] | None]:
        order = self.repo.claim_next_queued()
        if order is None:
            return False, None

        proj_name = order["project_name"]
        try:
            proj = self.service.projects.require(proj_name)
        except KeyError as exc:
            self.repo.requeue_or_fail(order["id"], status="error", reason=str(exc))
            return True, None

        base_slug = f"{proj['name'].lower()}-intake-{uuid.uuid4().hex[:6]}"
        idea_parts = [order["title"]]
        if order.get("description"):
            idea_parts.append(order["description"])
        idea = "\n".join(idea_parts).strip()

        try:
            draft_spec = self.service.new_spec(
                base_slug,
                project_name=proj["name"],
                title=order["title"],
            )
            merged_ext_data = dict(order.get("ext_data") or {})
            merged_ext_data.setdefault("intake_order_id", order["id"])
            merged_ext_data.setdefault("intake_plugin", order["plugin_name"])
            merged_ext_data.setdefault("intake_external_id", order["external_id"])
            draft_spec = self.service.specs.merge_ext_data(
                draft_spec["slug"],
                ext_links=order.get("ext_links") or [],
                ext_data=merged_ext_data,
            )

            order = self.repo.bind_spec_slug(order["id"], draft_spec["slug"])

            self.workflow.dispatch(
                draft_spec["slug"],
                WorkflowEvent("SpecDraftStarted", {}),
                kind="spec",
                status="draft",
            )

            kickstart = build_spec_draft_kickstart_line(
                draft_spec["code"],
                file_path=draft_spec["file_path"],
                idea=idea.replace("\r", " ").replace("\n", " "),
            )
            hook_base_url = getattr(self.sessions, "server_base_url", None)
            sess = self.sessions.start_session(
                project_id=proj["id"],
                project_name=proj["name"],
                cwd=proj["root_path"],
                mode="create",
                spec_id=draft_spec["id"],
                spec_slug=draft_spec["slug"],
                command=command,
                initial_input=kickstart,
                reuse_existing=False,
                hook_base_url=hook_base_url,
                append_system_prompt=self.draft_system_prompt,
            )

            self.dispatcher.dispatch(
                event="after_intake_claimed",
                spec=draft_spec,
                project=proj,
                changes={"order_id": order["id"], "external_id": order["external_id"]},
                specs_repo=self.service.specs,
            )
            return True, {
                "order": order,
                "spec": draft_spec,
                "session": sess.to_summary(),
            }
        except Exception as exc:
            # Only roll back to `error` if we haven't already launched a live visible session;
            # a post-launch hook failure must not leave an orphan live Spec unbound from its order.
            live_sess = self.sessions.get_session_for_spec(draft_spec["slug"]) if "draft_spec" in locals() else None
            if live_sess is None or live_sess.compute_live_status() == "exited":
                self.repo.requeue_or_fail(order["id"], status="error", reason=f"接单启动失败: {exc}")
            return True, None

    def run_once(
        self,
        *,
        pull: bool = True,
        claim: bool = True,
        command: str | None = None,
    ) -> dict[str, Any]:
        """Execute one deterministic daemon cycle (pull plugins + claim available capacity)."""
        with self._tick_lock:
            self._last_tick_at = utc_now_iso()
            pull_summary: dict[str, Any] | None = None
            claimed_list: list[dict[str, Any]] = []
            try:
                if pull:
                    pull_summary = self.pull_now()
                if claim:
                    while True:
                        had_order, claimed = self._claim_and_launch_one(command=command)
                        if not had_order:
                            break
                        if claimed is not None:
                            claimed_list.append(claimed)
                self._last_error = ""
            except Exception as exc:
                self._last_error = str(exc)
            return {
                "pulled": pull_summary,
                "claimed": claimed_list,
                "status": self.get_status(),
            }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            settings = self.repo.get_settings()
            interval = max(5, int(settings["poll_interval_seconds"]))
            if settings["enabled"]:
                self.run_once(pull=True, claim=True)
            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
