"""Exercise a real Git branch, annotated tags and a local bare remote. No hosted services."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from spec_hub.archives.git import git
from spec_hub.archives.service import ArchiveService
from spec_hub.storage import resolve_paths
from spec_hub.workbench import create_app
from tests.fakes import FakePtyProcess


class TestArchiveRelease(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = tmp / "repo"
        self.remote = tmp / "remote.git"
        self.repo.mkdir()
        git(tmp, "init", "--bare", str(self.remote))
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Archive Test")
        git(self.repo, "config", "user.email", "archive@example.invalid")
        git(self.repo, "config", "commit.gpgsign", "false")
        git(self.repo, "config", "tag.gpgSign", "false")
        git(self.repo, "remote", "add", "origin", self.remote.as_posix())
        git(self.repo, "commit", "--allow-empty", "-m", "base")
        git(self.repo, "push", "origin", "main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "example.txt").write_text("feature\n")
        self.enterContext(patch.dict(os.environ, SPECHUB_PTY_CMD="test-shell"))
        self.enterContext(patch("spec_hub.workbench.sessions._spawn_pty", FakePtyProcess.spawn))
        app = create_app(resolve_paths(tmp / "hub"))
        self.state = app.state
        self.client = self.enterContext(TestClient(app))
        self.distill = self.enterContext(patch.object(self.state.distiller, "enqueue_pending_for_spec"))
        svc = self.state.service
        svc.add_project("project", self.repo)
        self.spec = svc.new_spec("demo", project_name="project")
        svc.set_status("demo", "in_progress")
        svc.set_todo("demo", "P1", 1, checked=True)
        self.path = "/api/specs/demo/publication"
        self.plan = self.client.get(self.path).raise_for_status().json()

    def start(self):
        result = self.client.post(self.path, json=self.plan).raise_for_status().json()
        return self.state.sessions.get_session(result["session_id"])

    def current(self):
        return self.client.get("/api/specs/demo").raise_for_status().json()

    def ready(self, session, tag="v1.0.0"):
        git(self.repo, "add", "--", "example.txt")
        git(self.repo, "commit", "-m", "feature")
        oid = git(self.repo, "rev-parse", "HEAD")
        job = self.state.archives.jobs()[self.spec["id"]]
        self.state.sessions.handle_claude_hook(session.session_id, {
            "event": "Stop", "last_assistant_message": f"[ARCHIVE_READY {job['nonce']} {oid} {tag}]",
        })
        self.state.archives.close()
        return oid

    def test_release_push_then_archive(self):
        session = self.start()
        self.assertEqual(session.role, "archive")
        self.assertTrue(session.is_side_tab)
        self.assertEqual(self.current()["archive_job"]["state"], "reviewing")
        self.assertEqual(self.client.post(self.path, json=self.plan).status_code, 409)
        self.assertEqual(self.client.post("/api/specs/demo/archive", json={}).status_code, 409)
        git(self.repo, "tag", "unrelated")
        oid = self.ready(session)
        spec = self.current()
        self.assertEqual(spec["status"], "archived", spec.get("archive_job"))
        self.assertEqual(spec["ext_data"]["release"]["commit"], oid)
        self.assertEqual(git(self.remote, "rev-parse", "main"), oid)
        self.assertEqual(git(self.remote, "tag"), "v1.0.0")
        self.assertEqual(git(self.remote, "cat-file", "-t", "v1.0.0"), "tag")
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0^{commit}"), oid)
        self.distill.assert_called_once_with(self.spec["id"])

    def test_failure_after_tag_is_retryable(self):
        session = self.start()
        git(self.remote, "config", "receive.advertiseAtomic", "false")
        oid = self.ready(session)
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.base)
        self.distill.assert_not_called()
        tag = git(self.repo, "rev-parse", "v1.0.0")
        git(self.remote, "config", "receive.advertiseAtomic", "true")
        self.start()
        self.state.archives.close()
        self.assertEqual(self.current()["status"], "archived")
        self.assertEqual(git(self.remote, "rev-parse", "main"), oid)
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0"), tag)

    def test_push_only(self):
        self.plan["policy"] = "push"
        oid = self.ready(self.start(), "-")
        self.assertEqual(git(self.remote, "rev-parse", "main"), oid)
        self.assertFalse(git(self.remote, "tag"))
        self.assertEqual(self.current()["status"], "archived")

    def test_block_incomplete_gate_and_changed_target(self):
        self.plan["target"]["branch"] = "other"
        self.assertEqual(self.client.post(self.path, json=self.plan).status_code, 409)
        self.state.service.set_todo("demo", "P1", 1, checked=False)
        self.assertEqual(self.client.get(self.path).status_code, 409)

    def test_conflicting_tag_stops_before_push(self):
        git(self.repo, "tag", "-a", "v1.0.0", "-m", "old")
        self.ready(self.start())
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.base)
        self.assertEqual(git(self.repo, "rev-parse", "v1.0.0^{commit}"), self.base)

    def test_no_completion_marker(self):
        session = self.start()
        session.on_turn_end(session, {"last_assistant_message": "tests failed"})
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.base)
        self.distill.assert_not_called()

    def test_interrupted_job_recovers_without_publishing(self):
        session = self.start()
        sid = self.spec["id"]
        other = ArchiveService(self.state.service, self.state.sessions, self.distill)
        self.assertEqual(other.jobs()[sid]["state"], "reviewing")
        # A hard shutdown loses the exit callback as well as the child process.
        session.on_turn_end = None
        self.state.sessions.stop_session(session.session_id)
        with patch("spec_hub.archives.service.owner_alive", return_value=False):
            recovered = ArchiveService(self.state.service, self.state.sessions, self.distill)
        self.assertEqual(recovered.jobs()[sid]["state"], "paused")
        self.assertNotEqual(self.start().session_id, session.session_id)
        self.assertFalse(session.pty.isalive())
        self.assertEqual(git(self.remote, "rev-parse", "main"), self.base)

    def test_interrupted_confirmation_cannot_publish(self):
        session = self.start()
        job = self.state.archives.jobs()[self.spec["id"]]
        session.on_turn_end(session, {
            "last_assistant_message": f"[ARCHIVE_READY {job['nonce']} {self.base} v1.2.3]",
            "interrupted": True,
        })
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertFalse(git(self.repo, "tag"))
