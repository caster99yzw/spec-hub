"""Unit tests for P2: IntakeDaemon, draft launch, per-project serial claim, and archive sync."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from spec_hub.core.intake import IntakeDaemon, IntakeRepository
from spec_hub.core.hooks import HookDispatcher
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from spec_hub.core.draft import DRAFT_SYSTEM_GUARD, Drafting
from spec_hub.app import create_app
from spec_hub.core.workflow_actions import WorkflowCoordinator
from spec_hub.core.workflow import WorkflowEvent
from spec_hub.core.workflow_store import WorkflowStore


class _FakeSession:
    def __init__(
        self,
        session_id: str,
        *,
        spec_slug: str,
        mode: str,
        initial_input: str | None = None,
        append_system_prompt: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.spec_slug = spec_slug
        self.mode = mode
        self.initial_input = initial_input
        self.append_system_prompt = append_system_prompt
        self.status = "running"
        self.input_revision = 0
        self.prompt_submit_count = 0
        self.pending_input = False
        self.is_side_tab = False
        self.has_active_subagents = False
        self.claude_session_id = f"cs-{session_id}"
        self.transcript_path = ""
        self.broadcasts: list[dict] = []

    def compute_live_status(self) -> str:
        return self.status

    def publish(self, msg: dict) -> None:
        self.broadcasts.append(msg)

    def to_summary(self) -> dict:
        return {
            "session_id": self.session_id,
            "spec_slug": self.spec_slug,
            "mode": self.mode,
            "status": self.status,
        }


class _FakeAgentRuntime:
    def __init__(self) -> None:
        self.server_base_url = "http://127.0.0.1:8765"
        self.started: list[_FakeSession] = []
        self.stopped: list[str] = []
        self.submitted: list[tuple[str, str]] = []
        self._by_slug: dict[str, _FakeSession] = {}
        self._by_id: dict[str, _FakeSession] = {}

    def start_session(
        self,
        *,
        spec_slug: str,
        mode: str,
        initial_input: str | None = None,
        append_system_prompt: str | None = None,
        **_kwargs,
    ) -> _FakeSession:
        sid = f"sess-{len(self.started) + 1}"
        s = _FakeSession(
            sid,
            spec_slug=spec_slug,
            mode=mode,
            initial_input=initial_input,
            append_system_prompt=append_system_prompt,
        )
        self.started.append(s)
        self._by_slug[spec_slug] = s
        self._by_id[sid] = s
        return s

    def stop_session(self, session_id: str) -> bool:
        self.stopped.append(session_id)
        s = self._by_id.get(session_id)
        if s is not None:
            s.status = "exited"
            return True
        return False

    def get_session_for_spec(self, slug: str) -> _FakeSession | None:
        return self._by_slug.get(slug)

    def submit_line(self, session_id: str, line: str, **_kwargs) -> None:
        self.submitted.append((session_id, line))


def _create_intake_plugin(root: Path, *, name: str, pull_body: str, claimed_body: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pull.py").write_text(pull_body, encoding="utf-8")
    (root / "claimed.py").write_text(claimed_body, encoding="utf-8")
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "1.0.0",
                "description": f"Mock intake plugin {name}",
                "hooks": [
                    {
                        "event": "intake_pull",
                        "command": ["{python}", "{plugin_dir}/pull.py"],
                        "timeout_seconds": 10,
                        "on_error": "warn",
                    },
                    {
                        "event": "after_intake_claimed",
                        "command": ["{python}", "{plugin_dir}/claimed.py"],
                        "timeout_seconds": 10,
                        "on_error": "warn",
                    },
                ],
                "required_env": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


class TestIntakeDaemon(unittest.TestCase):
    def test_pull_claim_serial_per_project_draft_pipeline_and_archive_done(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            paths = resolve_paths(tmp / "hub-data")
            service = SpecService(paths)
            proj_a = tmp / "proj-a"
            proj_b = tmp / "proj-b"
            proj_a.mkdir()
            proj_b.mkdir()
            service.projects.register("alpha", proj_a)
            service.projects.register("beta", proj_b)

            claimed_log = tmp / "claimed.log"
            pull_body = (
                "import json\n"
                "print(json.dumps({\n"
                "  'ok': True, 'cursor': 'c1',\n"
                "  'items': [\n"
                "    {'external_id': 'A1', 'project': 'alpha', 'title': 'Alpha High', 'priority': 10,\n"
                "     'ext_links': [{'label': 'Ticket #A1', 'url': 'https://t.local/A1'}],\n"
                "     'ext_data': {'ticket': 'A1'}},\n"
                "    {'external_id': 'A2', 'project': 'alpha', 'title': 'Alpha Low', 'priority': 1},\n"
                "    {'external_id': 'B1', 'project': 'beta', 'title': 'Beta Task', 'priority': 5}\n"
                "  ]\n"
                "}))\n"
            )
            claimed_body = (
                "import json, sys\n"
                "from pathlib import Path\n"
                "req = json.load(sys.stdin)\n"
                f"Path({str(claimed_log)!r}).open('a', encoding='utf-8').write(req['spec']['slug'] + '\\n')\n"
                "print(json.dumps({'ok': True}))\n"
            )
            plg_dir = _create_intake_plugin(
                tmp / "mock-intake", name="mock-intake", pull_body=pull_body, claimed_body=claimed_body
            )
            reg = PluginRegistry(paths)
            reg.install(str(plg_dir))

            sessions = _FakeAgentRuntime()
            workflow = WorkflowStore(service.store)
            engine = WorkflowCoordinator(service, sessions, workflow, inject_delay=0.0)
            repo = IntakeRepository(service.store)
            dispatcher = HookDispatcher(paths, reg)
            drafting = Drafting(service, sessions, workflow, repo, dispatcher)
            daemon = IntakeDaemon(
                list_projects=service.projects.list_all, launch=drafting.launch_order,
                repo=repo, dispatcher=dispatcher,
                auto_start=False,
            )

            # Run one cycle: claims all queued orders immediately (including same-project A1 & A2) into drafts
            res = daemon.run_once(pull=True, claim=True)
            self.assertEqual(len(res["claimed"]), 3)
            claimed_ext_ids = {c["order"]["external_id"] for c in res["claimed"]}
            self.assertEqual(claimed_ext_ids, {"A1", "A2", "B1"})
            self.assertEqual(repo.list_orders(status="queued"), [])

            # Verify draft session started with DRAFT_SYSTEM_GUARD on the standard S1 draft pipeline
            a1_claim = next(c for c in res["claimed"] if c["order"]["external_id"] == "A1")
            a1_slug = a1_claim["spec"]["slug"]
            a1_sess = sessions.get_session_for_spec(a1_slug)
            self.assertIsNotNone(a1_sess)
            assert a1_sess is not None
            self.assertEqual(a1_sess.mode, "create")
            self.assertEqual(a1_sess.append_system_prompt, DRAFT_SYSTEM_GUARD)
            self.assertEqual(workflow.get_state(a1_slug).wf, "S1")
            self.assertEqual(workflow.get_state(a1_slug).task, "exec")

            # after_intake_claimed hook fired for both claimed specs
            hooked_slugs = set(claimed_log.read_text(encoding="utf-8").splitlines())
            self.assertIn(a1_slug, hooked_slugs)

            # A completed turn has handed the terminal back before review dispatch.
            a1_sess.status = "idle"
            # Must stay in `draft` (never auto-crossing into `in_progress` / coding).
            engine.dispatch_event(
                a1_slug,
                WorkflowEvent("AgentTurnFinished", {"turn_id": "t1", "verdict": "review", "mutated": True,
                                                    "explicit_delivery": True}),
                kind="spec",
                status="draft",
                session=a1_sess,
            )
            st_mid = workflow.get_state(a1_slug)
            self.assertEqual(st_mid.task, "review")
            self.assertEqual(sessions.submitted[-1][0], a1_sess.session_id)
            self.assertIn("review prompt spec", sessions.submitted[-1][1])

            engine.dispatch_event(
                a1_slug,
                WorkflowEvent("AgentTurnFinished", {"turn_id": "t2", "verdict": "passed", "mutated": False}),
                kind="spec",
                status="draft",
                session=a1_sess,
            )

            self.assertNotIn(a1_sess.session_id, sessions.stopped)
            self.assertEqual(service.show_spec(a1_slug, include_content=False)["status"], "draft")
            st_done = workflow.get_state(a1_slug)
            self.assertEqual(st_done.wf, "S1")
            self.assertEqual(st_done.task, "passed")

            # Archiving A1 one-way syncs the intake order to `done`
            sessions.stop_session(a1_sess.session_id)
            service.archive_spec(a1_slug, no_hooks=True)
            a1_order = repo.get_by_spec_slug(a1_slug)
            self.assertIsNotNone(a1_order)
            assert a1_order is not None
            self.assertEqual(a1_order["status"], "done")

    def test_workbench_intake_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            paths = resolve_paths(tmp / "hub-data")
            app = create_app(paths)
            with TestClient(app) as client:
                r0 = client.get("/api/intake/orders")
                self.assertEqual(r0.status_code, 200)
                body0 = r0.json()
                self.assertEqual(body0["orders"], [])
                self.assertFalse(body0["daemon"]["enabled"])

                # Seed one queued order and test toggle + dismiss
                repo: IntakeRepository = app.state.intake_repo
                ing = repo.ingest_items(
                    "src",
                    [{"external_id": "X1", "project": "p1", "title": "Need X1"}],
                    registered_projects={"p1"},
                )
                oid = ing["orders"][0]["id"]

                r_dis = client.post(f"/api/intake/orders/{oid}/dismiss", json={"reason": "dup"})
                self.assertEqual(r_dis.status_code, 200)
                self.assertEqual(r_dis.json()["order"]["status"], "dismissed")

                r_toggle = client.post("/api/intake/daemon", json={"enabled": True})
                self.assertEqual(r_toggle.status_code, 200)
                self.assertTrue(r_toggle.json()["daemon"]["enabled"])

                r_pull = client.post("/api/intake/pull", json={})
                self.assertEqual(r_pull.status_code, 200)
                self.assertIn("pull", r_pull.json())


if __name__ == "__main__":
    unittest.main()
