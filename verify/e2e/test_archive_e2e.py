"""Exercise the archive UI without contacting a hosted repository or model."""
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from spec_hub.app import create_app
from spec_hub.config import resolve_paths
from spec_hub.core.archive import ArchiveService
from spec_hub.runtime.git import git
from spec_hub.runtime.session import AgentTurn
from tests.fakes import FakePtyProcess

from chain_checks import hook, inputs, log, wait_for, workflow
from publication_probe import check_targets, run
from workbench_checks import workbench_page

URL = "/api/specs/archive-ui"
PUB = URL + "/publication"


def repository(case_dir):
    root, remote = case_dir / "release", case_dir / "offline.git"
    root.mkdir()
    run(root, "init", "-b", "release-test")
    run(root, "init", "--bare", "-b", "release-test", str(remote))
    run(root, "remote", "add", "origin", remote.as_posix())
    check_targets(case_dir, root)
    # Keep the ref allowlist independent of the pre-receive fault injection.
    guard = remote / "hooks/update"
    guard.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        '  refs/heads/release-test|refs/tags/v1.0.0) exit 0 ;;\n'
        '  *) exit 1 ;;\nesac\n',
        encoding="ascii", newline="\n",
    )
    guard.chmod(0o755)
    run(root, "config", "user.name", "Fixture")
    run(root, "config", "user.email", "fixture@example.invalid")
    return root, remote


def register(client, root, slug="archive-ui"):
    client.post("/api/projects", json={"name": slug, "root_path": str(root)}).raise_for_status()
    client.post("/api/specs", json={"project": slug, "slug": slug}).raise_for_status()
    url = "/api/specs/" + slug
    client.post(url + "/status", json={"status": "in_progress"}).raise_for_status()
    assert client.get(url + "/publication").status_code == 409
    client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()


def test_publication_preflight(probe_workbench):
    hub = probe_workbench
    root, remote = repository(hub.output_dir)
    sub = root / "nested"
    sub.mkdir()
    second = hub.output_dir / "second.git"
    run(root, "init", "--bare", str(second))
    with pytest.raises(ValueError, match="unexpected worktree"):
        check_targets(hub.output_dir, sub)
    with httpx.Client(base_url=hub.base_url) as client:
        register(client, sub, "nested")
        assert client.get("/api/specs/nested/publication").status_code == 409
        register(client, root)
        plan = client.get(PUB).raise_for_status().json()
        assert plan["target"]["branch"] == "release-test"
        nested_remote = sub / "other.git"
        run(root, "remote", "set-url", "--push", "origin", nested_remote.as_posix())
        with pytest.raises(ValueError, match="non-local origin"):
            check_targets(hub.output_dir, root, unique=False)
        run(root, "remote", "set-url", "--push", "origin", second.as_posix())
        check_targets(hub.output_dir, root, unique=False)
        with pytest.raises(ValueError, match="unexpected origin"):
            check_targets(hub.output_dir, root)
        assert client.get(PUB).status_code == 409
        run(root, "remote", "set-url", "--add", "--push", "origin", remote.as_posix())
        check_targets(hub.output_dir, root, unique=False)
        with pytest.raises(ValueError, match="ambiguous origin"):
            check_targets(hub.output_dir, root)
        assert client.get(PUB).status_code == 409
        run(root, "config", "--unset-all", "remote.origin.pushurl")
        run(root, "remote", "set-url", "origin", second.as_posix())
        check_targets(hub.output_dir, root, unique=False)
        assert client.post(PUB, json=plan).status_code == 409
        assert not run(remote, "for-each-ref") and not run(second, "for-each-ref")
        assert not client.get(URL).json().get("archive_job")


def test_archive_progress_and_stop(live_workbench, browser):
    root, remote = repository(live_workbench.output_dir)
    run(root, "commit", "--allow-empty", "-m", "base")
    with httpx.Client(base_url=live_workbench.base_url) as client:
        register(client, root)
        with workbench_page(live_workbench, browser) as page:
            card = page.locator('.spec-card[data-slug="archive-ui"]')
            card.click()
            page.click("#btn-stage-action")
            page.wait_for_selector("#archive-policy")
            assert "release-test" in page.inner_text("#gate-modal-sub")
            assert page.input_value("#archive-policy") == "release"
            page.click("#btn-cancel-gate")
            assert not client.get(URL).json().get("archive_job") and not run(remote, "for-each-ref")
            page.click("#btn-stage-action")
            page.click("#btn-force-gate")
            page.locator(".group-archiving + .group-list .spec-card").wait_for()
            page.locator(".term-tab.active .term-tab-close").click()
            page.get_by_role("button", name="确认结束", exact=True).click()
            page.locator("#btn-stage-action", has_text="继续归档").wait_for()
            page.click("#btn-stage-action")
            page.click("#btn-archive-only")
            page.wait_for_function("() => state.selectedSpec.status === 'archived'")
            assert not run(root, "tag") and not run(remote, "for-each-ref")


def snapshot(hub, client, root, remote):
    assert not run(remote, "for-each-ref", "refs/heads/master")
    doc = client.get(URL).raise_for_status().json()
    state = {
        "refs": run(remote, "for-each-ref", "--format=%(refname) %(objectname) %(*objectname)"),
        "commits": int(run(root, "rev-list", "--count", "HEAD")),
        "remote_commits": int(run(remote, "rev-list", "--count", "--all")),
        "archive_count": len(list((hub.data_dir / "archive/archive-ui").glob("*.md"))),
        "status": doc["status"], "job": doc.get("archive_job"),
    }
    log(hub, publication=state)
    workflow(hub, client, "archive-ui")
    return state


def wait_state(client, expected):
    def reached():
        doc = client.get(URL).raise_for_status().json()
        return doc if doc["status"] == expected or doc.get("archive_job", {}).get("state") == expected else None
    return wait_for(reached, timeout=30)


def start_review(hub, client, agent_bin, policy, *, fail_build=False, version_only=False):
    root, remote = repository(hub.output_dir)
    if version_only:
        (root / "VERSION").write_text("0.9.0\n", encoding="ascii")
        run(root, "add", "--", "VERSION")
    run(root, "commit", "--allow-empty", "-m", "base")
    check_targets(hub.output_dir, root)
    run(root, "push", "origin", "release-test")
    register(client, root)
    if version_only:
        (root / "VERSION").write_text("1.0.0\n", encoding="ascii")
    else:
        (root / "feature.txt").write_text("feature\n", encoding="utf-8")
    initial = snapshot(hub, client, root, remote)
    assert initial["commits"] == initial["remote_commits"] == 1 and initial["archive_count"] == 0
    shutil.copyfile(Path(__file__).with_name("publication_probe.py"), agent_bin / "publication_probe.py")
    (agent_bin / "python-path").write_text(sys.executable, encoding="utf-8")
    (hub.data_dir / "authorize-build").write_text(policy, encoding="ascii")
    if fail_build:
        (hub.data_dir / "fail-build").touch()
    plan = client.get(PUB).raise_for_status().json()
    assert plan["target"]["branch"] == "release-test"
    plan["policy"] = policy
    check_targets(hub.output_dir, root)
    sid = client.post(PUB, json=plan).raise_for_status().json()["session_id"]
    assert client.post(PUB, json=plan).status_code == 409
    hook(hub, client, sid, "SessionStart").raise_for_status()
    if fail_build:
        wait_for((hub.data_dir / "build-error").exists)
        assert not (hub.data_dir / "ready.txt").exists()
        return root, remote, plan, sid, None
    ready = hub.data_dir / "ready.txt"
    wait_for(lambda: ready.exists() and ready.read_text().endswith("]"))
    assert len([line for line in inputs(hub, sid) if line.strip()]) == 1
    assert (hub.data_dir / "build.txt").read_text() == run(root, "rev-parse", "HEAD")
    return root, remote, plan, sid, ready.read_text()


def test_version_only_delivery(probe_workbench, agent_bin):
    hub = probe_workbench
    with httpx.Client(base_url=hub.base_url, timeout=20) as client:
        root, remote, _, sid, marker = start_review(hub, client, agent_bin, "release", version_only=True)
        assert run(root, "diff", "--name-only", "HEAD^", "HEAD") == "VERSION"
        built = (hub.data_dir / "build.txt").read_text()
        assert marker.endswith(f" {built} v1.0.0]")
        check_targets(hub.output_dir, root)
        hook(hub, client, sid, last_assistant_message=marker).raise_for_status()
        wait_state(client, "archived")
        assert run(remote, "rev-parse", "v1.0.0^{commit}") == built
        assert run(remote, "rev-parse", "release-test") == built


@pytest.mark.parametrize("fault", ["reject", "after-push", "push-only"])
def test_publish_and_resume(start_workbench, agent_bin, fault):
    policy = "push" if fault == "push-only" else "release"
    with start_workbench("case", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url, timeout=20) as client:
        root, remote, plan, sid, marker = start_review(hub, client, agent_bin, policy)
        head = run(root, "rev-parse", "HEAD")
        original = snapshot(hub, client, root, remote)
        assert original["commits"] == 2 and original["remote_commits"] == 1
        receive = remote / "hooks/pre-receive"
        script = "#!/bin/sh\necho attempt >> ../attempts\n"
        if fault == "reject":
            script += "exit 1\n"
        elif fault == "after-push":
            # The service creates this empty directory before publication. Replace it
            # during receive so the subsequent local move fails after refs are updated.
            script += ("set -e\nmv ../data/archive/archive-ui ../held-directory\n"
                       "echo blocked > ../data/archive/archive-ui\n")
        receive.write_text(script, encoding="utf-8", newline="\n")
        receive.chmod(0o755)
        check_targets(hub.output_dir, root)
        hook(hub, client, sid, last_assistant_message=marker).raise_for_status()
        wait_state(client, "archived" if policy == "push" else "paused")
        after = snapshot(hub, client, root, remote)
        if policy == "push":
            assert after["archive_count"] == 1 and "refs/tags/" not in after["refs"]
            assert run(remote, "rev-parse", "release-test") == head
            assert client.get(URL).json()["ext_data"]["release"]["commit"] == head
            assert (hub.output_dir / "attempts").read_text().splitlines() == ["attempt"]
            check_policy(client, root, hub)
            return
        assert after["status"] == "in_progress" and after["archive_count"] == 0
        assert after["job"]["commit"] == head and after["job"]["error"]
        assert after["remote_commits"] == (1 if fault == "reject" else 2)
        assert (after["refs"] == original["refs"]) == (fault == "reject")
        if fault == "after-push":
            assert run(remote, "rev-parse", "release-test") == head
        hook(hub, client, sid, last_assistant_message=marker).raise_for_status()
        assert snapshot(hub, client, root, remote) == after
    with start_workbench("case", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=20,
    ) as client:
        assert snapshot(hub, client, root, remote) == after
        if fault == "after-push":
            target = hub.data_dir / "archive/archive-ui"
            target.rename(hub.output_dir / "blocker")
            (hub.output_dir / "held-directory").rename(target)
        receive.write_text("#!/bin/sh\necho retry >> ../attempts\n", encoding="utf-8", newline="\n")
        check_targets(hub.output_dir, root)
        client.post(PUB, json=plan).raise_for_status()
        archived = wait_state(client, "archived")
        final = snapshot(hub, client, root, remote)
        assert final["commits"] == final["remote_commits"] == 2 and final["archive_count"] == 1
        assert run(remote, "cat-file", "-t", "refs/tags/v1.0.0") == "tag"
        assert run(remote, "rev-parse", "v1.0.0^{commit}") == run(remote, "rev-parse", "release-test") == head
        assert archived["ext_data"]["release"]["commit"] == head
        assert Path(archived["file_path"]).is_file()
        assert client.post(PUB, json=plan).status_code == 409
        attempts = (hub.output_dir / "attempts").read_text().splitlines()
        assert attempts == (["attempt", "retry"] if fault == "reject" else ["attempt"])
        if fault == "after-push":
            assert final["refs"] == after["refs"]


@pytest.mark.parametrize("fault", ["dirty", "extra", "diverged", "tag", "target", "missing", "build-failed"])
def test_publication_refuses_unsafe_state(probe_workbench, agent_bin, fault):
    hub = probe_workbench
    with httpx.Client(base_url=hub.base_url, timeout=20) as client:
        root, remote, plan, sid, marker = start_review(
            hub, client, agent_bin, "release", fail_build=fault == "build-failed")
        if fault == "build-failed":
            wait_state(client, "paused")
            state = snapshot(hub, client, root, remote)
            assert state["status"] == "in_progress" and state["archive_count"] == 0
            assert state["remote_commits"] == 1 and not run(remote, "tag")
            return
        if fault == "dirty":
            (root / "untracked.txt").write_text("dirty")
        elif fault == "extra":
            run(root, "commit", "--allow-empty", "-m", "unexpected")
        elif fault == "diverged":
            other = hub.output_dir / "concurrent"
            run(root, "clone", "-b", "release-test", str(remote), str(other))
            check_targets(hub.output_dir, other, worktree="concurrent")
            run(other, "-c", "user.name=Other", "-c", "user.email=other@example.invalid",
                "commit", "--allow-empty", "-m", "diverged")
            run(other, "push", "origin", "release-test")
        elif fault == "tag":
            check_targets(hub.output_dir, root)
            run(root, "tag", "-a", "v1.0.0", "HEAD^", "-m", "conflict")
            run(root, "push", "origin", "refs/tags/v1.0.0")
        elif fault == "target":
            run(root, "switch", "-c", "other")
        elif fault == "missing":
            marker = "no completion signal"
        check_targets(hub.output_dir, root)
        before = snapshot(hub, client, root, remote)
        hook(hub, client, sid, last_assistant_message=marker).raise_for_status()
        wait_state(client, "paused")
        after = snapshot(hub, client, root, remote)
        assert after["job"]["error"] and after["status"] == "in_progress"
        for key in ("refs", "commits", "remote_commits", "archive_count"):
            assert before[key] == after[key]
        assert not after["archive_count"]


def check_policy(client, root, hub):
    client.post("/api/specs", json={"project": "archive-ui", "slug": "next-release"}).raise_for_status()
    url = "/api/specs/next-release"
    client.post(url + "/status", json={"status": "in_progress"}).raise_for_status()
    client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()
    assert client.get(url + "/publication").json()["policy"] == "push"
    run(root, "switch", "-c", "different")
    assert client.get(url + "/publication").json()["policy"] == "release"
    run(root, "switch", "release-test")
    alternate = hub.output_dir / "alternate.git"
    run(root, "init", "--bare", str(alternate))
    run(root, "remote", "set-url", "origin", alternate.as_posix())
    check_targets(hub.output_dir, root, unique=False)
    assert client.get(url + "/publication").json()["policy"] == "release"
    other = hub.output_dir / "another"
    other.mkdir()
    run(other, "init", "-b", "release-test")
    run(other, "remote", "add", "origin", (hub.output_dir / "offline.git").as_posix())
    register(client, other, "another-project")
    assert client.get("/api/specs/another-project/publication").json()["policy"] == "release"


class TestArchiveRelease(unittest.TestCase):
    """Run publication and retry checks against a guarded local bare origin."""

    @pytest.fixture(autouse=True)
    def release_workspace(self, workbench_output_dir, monkeypatch):
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
        self.repo, self.remote = repository(workbench_output_dir)
        self.data = workbench_output_dir / "data"

    def setUp(self):
        git(self.repo, "config", "commit.gpgsign", "false")
        git(self.repo, "config", "tag.gpgSign", "false")
        git(self.repo, "commit", "--allow-empty", "-m", "base")
        git(self.repo, "push", "origin", "release-test")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "example.txt").write_text("feature\n", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, SPECHUB_PTY_CMD="test-shell"))
        self.enterContext(patch("spec_hub.runtime.terminal._spawn_pty", FakePtyProcess.spawn))
        app = create_app(resolve_paths(self.data))
        self.state = app.state
        self.client = self.enterContext(TestClient(app))
        self.distill = self.enterContext(patch.object(self.state.distiller, "enqueue_pending_for_spec"))
        svc = self.state.service
        svc.projects.register("project", self.repo)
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
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(git(self.remote, "tag"), "v1.0.0")
        self.assertEqual(git(self.remote, "cat-file", "-t", "v1.0.0"), "tag")
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0^{commit}"), oid)
        self.distill.assert_called_once_with(self.spec["id"])

    def test_failure_after_tag_is_retryable(self):
        session = self.start()
        git(self.remote, "config", "receive.advertiseAtomic", "false")
        oid = self.ready(session)
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.distill.assert_not_called()
        tag = git(self.repo, "rev-parse", "v1.0.0")
        git(self.remote, "config", "receive.advertiseAtomic", "true")
        self.start()
        self.state.archives.close()
        self.assertEqual(self.current()["status"], "archived")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0"), tag)

    def test_redirect_without_checkout_and_cancel_push(self):
        git(self.repo, "branch", "master")
        session = self.start()
        self.state.sessions.handle_claude_hook(session.session_id, {
            "event": "UserPromptSubmit", "prompt": "改到 master，先只在本地提交，别推送。"
        })
        for text in ("直接提交到 Master 分支上", "别切分支", "先在本地先在本地提到 Master 分支。别去推送"):
            self.state.archives.change_request(session, text)
            self.assertEqual(self.current()["archive_job"]["state"], "reviewing")
        job = self.current()["archive_job"]
        self.assertEqual((job["policy"], job["target"]["branch"]), ("local", "master"))
        oid = self.ready(session, "-")
        self.assertEqual(git(self.repo, "branch", "--show-current"), "release-test")
        self.assertEqual(git(self.repo, "rev-parse", "master"), oid)
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertFalse(git(self.repo, "tag"))
        self.assertTrue(self.current()["ext_data"]["release"]["local"])
        self.distill.assert_called_once()

    def test_revise_after_failed_checks_and_publish_once(self):
        git(self.repo, "switch", "-c", "feature")
        self.plan = self.client.get(self.path).raise_for_status().json()
        self.plan["policy"] = "push"
        session = self.start()
        session.on_turn_end(session, AgentTurn(last_assistant_text="测试失败"))
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        for text in ("那你修复呀", "直接提交到 release-test 分支上", "别切分支",
                     "先在本地先在本地提到 release-test 分支。别去推送", "提交呀！",
                     "你帮我做不行吗？", "没事，你确保完成活就行了"):
            self.state.sessions.handle_claude_hook(session.session_id, {"event": "UserPromptSubmit", "prompt": text})
            self.assertEqual(self.current()["archive_job"]["state"], "reviewing", text)
        self.assertEqual(self.current()["archive_job"]["policy"], "local")
        oid = self.ready(session, "-")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertEqual(git(self.repo, "branch", "--show-current"), "feature")
        self.assertEqual(git(self.repo, "rev-parse", "release-test"), oid)
        self.state.archives.change_request(session, "打标签推送")
        job = self.state.archives.jobs()[self.spec["id"]]
        session.on_turn_end(session, AgentTurn(
            last_assistant_text=f"[ARCHIVE_READY {job['nonce']} {oid} v1.0.0]"))
        self.state.archives.close()
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0^{commit}"), oid)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), oid)
        self.distill.assert_called_once()

    def test_malformed_change_cannot_grant_publication(self):
        self.plan["policy"] = "local"
        session = self.start()
        git(self.repo, "branch", "topic")
        for text in ("推 送", "打标签\n推送", "改到 topic，保留原分支，推送", "改到 to pic，推送"):
            self.state.archives.change_request(session, text)
            job = self.current()["archive_job"]
            self.assertEqual((job["state"], job["policy"], job["target"]["branch"]),
                             ("paused", "local", "release-test"), text)
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertFalse(git(self.remote, "tag"))

    def test_check_conflict_without_deleting_history(self):
        git(self.repo, "branch", "master")
        session = self.start()
        text = "Master 有冲突，就把 Master 冲突的那个 Commit 干掉"
        self.assertIn("无冲突", self.state.archives.change_request(session, text))
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        other = git(self.repo, "commit-tree", tree, "-p", self.base, "-m", "other")
        git(self.repo, "update-ref", "refs/heads/master", other, self.base)
        message = self.state.archives.change_request(session, text)
        self.assertIn(other[:7], message)
        self.assertIn("不删除", message)
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.repo, "rev-parse", "master"), other)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_withdraw_push_during_preflight(self):
        from spec_hub.runtime import git as runtime_git
        self.plan["policy"] = "push"
        session = self.start()
        original = runtime_git.git
        requests = []

        def intercept(root, *args):
            if args[0] == "ls-remote":
                requests.append(args)
                self.state.archives.change_request(session, "别推送")
            return original(root, *args)

        with patch.object(runtime_git, "git", side_effect=intercept):
            oid = self.ready(session, "-")
        self.assertEqual(len(requests), 1)
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        delivery = self.current()["ext_data"]["release"]
        self.assertTrue(delivery["local"])
        self.assertEqual(delivery["commit"], oid)
        self.distill.assert_called_once()

    def test_withdraw_followup_before_late_ready(self):
        self.plan["policy"] = "local"
        session = self.start()
        oid = self.ready(session, "-")
        archives = self.state.archives
        archives.change_request(session, "打标签推送")
        job = archives.jobs()[self.spec["id"]]
        self.assertEqual(job["state"], "reviewing")
        archives.change_request(session, "别推送")
        archives.change_request(session, "继续")
        session.on_turn_end(session, AgentTurn(
            last_assistant_text=f"[ARCHIVE_READY {job['nonce']} {oid} v1.0.0]"))
        archives.close()
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertFalse(git(self.remote, "tag"))
        self.assertFalse(git(self.repo, "tag"))
        job = archives.jobs()[self.spec["id"]]
        self.assertEqual((job["state"], job["policy"]), ("done", "local"))
        self.assertTrue(self.current()["ext_data"]["release"]["local"])
        self.assertEqual(self.current()["ext_data"]["release"]["commit"], oid)
        self.distill.assert_called_once()

    def test_withdraw_followup_during_preflight_then_reauthorize(self):
        from spec_hub.runtime import git as runtime_git
        self.plan["policy"] = "local"
        session = self.start()
        oid = self.ready(session, "-")
        archives = self.state.archives
        archives.change_request(session, "提交并推送")
        job = archives.jobs()[self.spec["id"]]
        ready = AgentTurn(last_assistant_text=f"[ARCHIVE_READY {job['nonce']} {oid} -]")
        original = runtime_git.git

        def withdraw(root, *args):
            if args[0] == "ls-remote":
                archives.change_request(session, "别推送")
            return original(root, *args)

        with patch.object(runtime_git, "git", side_effect=withdraw):
            session.on_turn_end(session, ready)
            archives.close()
        job = archives.jobs()[self.spec["id"]]
        self.assertEqual((job["state"], job["policy"]), ("done", "local"))
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        archives.change_request(session, "继续")
        self.assertEqual(archives.jobs()[self.spec["id"]]["state"], "done")
        archives.change_request(session, "提交并推送")
        session.on_turn_end(session, ready)
        archives.close()
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), oid)
        self.distill.assert_called_once()

    def test_followup_reuses_local_commit(self):
        self.plan["policy"] = "local"
        session = self.start()
        oid = self.ready(session, "-")
        self.assertEqual(self.current()["status"], "archived")
        self.state.archives.change_request(session, "继续")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.state.archives.change_request(session, "打标签推送")
        job = self.state.archives.jobs()[self.spec["id"]]
        session.on_turn_end(session, AgentTurn(
            last_assistant_text=f"[ARCHIVE_READY {job['nonce']} {oid} v1.0.0]"))
        self.state.archives.close()
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(git(self.remote, "rev-parse", "v1.0.0^{commit}"), oid)
        self.assertEqual(self.current()["ext_data"]["release"]["tag"], "v1.0.0")
        self.distill.assert_called_once()

    def test_archived_followup_after_restart(self):
        self.plan["policy"] = "local"
        session = self.start()
        oid = self.ready(session, "-")
        self.state.sessions.stop_session(session.session_id)
        archived = self.current()
        plan = self.client.get(self.path).raise_for_status().json()
        plan["policy"] = "push"
        path = Path(archived["file_path"])
        original = path.read_bytes()
        stamp = path.stat()
        path.write_bytes(original + b"change")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.client.post(self.path, json=plan).status_code, 409)
        path.write_bytes(original)
        self.client.post(self.path, json=plan).raise_for_status()
        self.state.archives.close()
        self.assertEqual(self.current()["status"], "archived")
        self.assertEqual(self.current()["file_path"], archived["file_path"])
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
        self.assertEqual(self.client.post(self.path, json=plan).status_code, 409)
        self.distill.assert_called_once()

    def test_resume_external_archive_never_implies_push_success(self):
        self.plan["policy"] = "push"
        session = self.start()
        session.on_turn_end(session, AgentTurn(user_interrupted=True))
        git(self.repo, "add", "--", "example.txt")
        git(self.repo, "commit", "-m", "external")
        oid = git(self.repo, "rev-parse", "HEAD")
        self.state.service.archive_spec("demo")
        self.state.archives.change_request(session, "继续")
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertNotIn("release", self.current()["ext_data"])
        git(self.repo, "push", "origin", "release-test")
        path = Path(self.current()["file_path"])
        original = path.read_bytes()
        stamp = path.stat()
        path.write_bytes(original + b"edited")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertIn("正文已变化", self.state.archives.change_request(session, "继续"))
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        path.write_bytes(original)
        message = self.state.archives.change_request(session, "继续")
        self.assertIn(oid[:12], message)
        self.assertNotIn("archive_job", self.current())
        self.assertEqual(self.current()["ext_data"]["release"]["commit"], oid)
        self.distill.assert_not_called()

    def test_external_archive_requires_remote_evidence(self):
        self.plan["policy"] = "push"
        session = self.start()
        session.on_turn_end(session, AgentTurn(user_interrupted=True))
        git(self.repo, "add", "--", "example.txt")
        git(self.repo, "commit", "-m", "external")
        oid = git(self.repo, "rev-parse", "HEAD")
        self.state.service.archive_spec("demo")
        url = "/api/specs/demo/reconcile"
        payload = {"content": self.current()["content"]}
        self.assertEqual(self.client.post(url, json=payload).status_code, 409)
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        git(self.repo, "push", "origin", "release-test")
        self.assertEqual(self.client.post(url, json=payload).raise_for_status().json()["commit"], oid)
        self.assertNotIn("archive_job", self.current())
        self.distill.assert_not_called()

    def test_question_and_divergence_block_ready(self):
        session = self.start()
        git(self.repo, "commit", "--allow-empty", "-m", "other")
        git(self.repo, "branch", "master")
        for text in ("改到 master", "能不能打标签推送？", "继续"):
            self.state.archives.change_request(session, text)
            self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertFalse(git(self.remote, "tag"))
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)

    def test_push_only(self):
        self.plan["policy"] = "push"
        oid = self.ready(self.start(), "-")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), oid)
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
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.assertEqual(git(self.repo, "rev-parse", "v1.0.0^{commit}"), self.base)

    def test_no_completion_marker(self):
        session = self.start()
        session.on_turn_end(session, AgentTurn(last_assistant_text="tests failed"))
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)
        self.distill.assert_not_called()

    def test_interrupted_job_recovers_without_publishing(self):
        session = self.start()
        sid = self.spec["id"]
        other = ArchiveService(
            self.state.service, self.state.sessions, self.state.verify_recovery, self.state.distiller,
        )
        self.assertEqual(other.jobs()[sid]["state"], "reviewing")
        # A hard shutdown loses the exit callback as well as the child process.
        session.on_turn_end = None
        self.state.sessions.stop_session(session.session_id)
        with patch("spec_hub.core.archive.owner_alive", return_value=False):
            recovered = ArchiveService(
                self.state.service, self.state.sessions, self.state.verify_recovery, self.state.distiller,
            )
        self.assertEqual(recovered.jobs()[sid]["state"], "paused")
        self.assertNotEqual(self.start().session_id, session.session_id)
        self.assertFalse(session.terminal.pty.isalive())
        self.assertEqual(git(self.remote, "rev-parse", "release-test"), self.base)

    def test_interrupted_confirmation_cannot_publish(self):
        session = self.start()
        job = self.state.archives.jobs()[self.spec["id"]]
        session.on_turn_end(session, AgentTurn(
            last_assistant_text=f"[ARCHIVE_READY {job['nonce']} {self.base} v1.2.3]",
            user_interrupted=True,
        ))
        self.assertEqual(self.current()["archive_job"]["state"], "paused")
        self.assertFalse(git(self.repo, "tag"))


def test_verified_remote_local_archive_retry(workbench_output_dir, monkeypatch):
    """Reuse an existing revision in two isolated repositories. No commit or push."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    root, remote = repository(workbench_output_dir)
    source = Path(__file__).resolve().parents[2]
    run(remote, "fetch", "--depth=1", "--no-tags", str(source), "HEAD:refs/heads/release-test")
    run(root, "fetch", "--update-shallow", "origin", "release-test")
    run(root, "checkout", "-B", "release-test", "FETCH_HEAD")
    check_targets(workbench_output_dir, root)
    head = run(root, "rev-parse", "HEAD")
    assert run(remote, "rev-parse", "release-test") == head
    assert not run(root, "status", "--porcelain")
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    with TestClient(app) as client:
        service = app.state.service
        archives = app.state.archives
        service.projects.register("local", root)
        doc = service.new_spec("retry", project_name="local")
        service.set_status("retry", "in_progress")
        service.set_todo("retry", "P1", 1, checked=True)
        url = "/api/specs/retry/publication"
        plan = client.get(url).raise_for_status().json()
        plan["policy"] = "push"
        path = Path(doc["file_path"])
        stamp = path.stat()
        path.write_text(path.read_text(encoding="utf-8") + "\n确认后补充范围\n", encoding="utf-8")
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert client.post(url, json=plan).status_code == 409
        assert not archives.jobs()
        plan = client.get(url).raise_for_status().json()
        plan["policy"] = "push"
        info = plan["target"]
        current = client.get("/api/specs/retry").raise_for_status().json()
        stale = dict(target=dict(info, branch="other"), version=current["workflow"]["version"],
                     content=current["content"])
        assert client.post("/api/specs/retry/archive", json=stale).status_code == 409
        assert path.exists()
        job = dict(id=doc["id"], project_id=doc["project_id"], slug="retry", base=head, commit=head,
                   dirty=False, tag=None, policy="push", document=info["document"], workflow=info["workflow"],
                   target={k: info[k] for k in ("remote", "branch", "fingerprint")})
        archives.save(job, "paused")
        with patch("spec_hub.core.spec.shutil.move", side_effect=PermissionError("locked")):
            client.post(url, json=plan).raise_for_status()
            archives.close()
        paused = archives.jobs()[doc["id"]]
        assert paused["state"] == "paused" and paused["remote_verified"] and path.exists()
        assert "本地归档未完成" in paused["error"]
        assert client.post("/api/specs/retry/archive", json={}).status_code == 409
        assert client.post("/api/specs/retry/archive", json={"force": True}).status_code == 409
        assert path.exists()
        original = path.read_bytes()
        with patch("spec_hub.core.spec.normalize_archived_spec_header", side_effect=PermissionError("locked")):
            client.post(url, json=plan).raise_for_status()
            archives.close()
        assert archives.jobs()[doc["id"]]["state"] == "paused"
        assert path.read_bytes() == original
        with service.store.connect() as conn:
            conn.execute("""CREATE TRIGGER reject_archive BEFORE UPDATE OF status ON specs
                            WHEN NEW.status='archived' BEGIN SELECT RAISE(ABORT, 'archive locked'); END""")
        client.post(url, json=plan).raise_for_status()
        archives.close()
        paused = archives.jobs()[doc["id"]]
        assert paused["state"] == "paused" and paused["remote_verified"]
        assert "archive locked" in paused["error"]
        assert path.read_bytes() == original
        assert not list(path.parent.glob("*.bak"))
        assert not list((service.paths.archive_dir / "local").glob("retry*.md"))
        with service.store.connect() as conn:
            conn.execute("DROP TRIGGER reject_archive")
        client.post(url, json=plan).raise_for_status()
        archives.close()
        result = service.show_spec("retry")
        assert result["status"] == "archived" and result["ext_data"]["release"]["commit"] == head
        assert run(remote, "rev-parse", "release-test") == head
        assert run(root, "rev-parse", "HEAD") == head
        assert not path.exists() and Path(result["file_path"]).exists()
        assert not list(path.parent.glob("*.bak"))
