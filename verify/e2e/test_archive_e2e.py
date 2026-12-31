"""Exercise the archive UI without contacting a hosted repository or model."""
from pathlib import Path
import shutil
import sys

import httpx
import pytest

from chain_checks import hook, inputs, log, wait_for, workflow
from publication_probe import check_targets, run

URL = "/api/specs/archive-ui"
PUB = URL + "/publication"


def repository(hub):
    root, remote = hub.output_dir / "release", hub.output_dir / "offline.git"
    root.mkdir()
    run(root, "init", "-b", "release-test")
    run(root, "init", "--bare", "-b", "release-test", str(remote))
    run(root, "remote", "add", "origin", remote.as_posix())
    check_targets(hub.output_dir, root)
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
    root, remote = repository(hub)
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
    root, remote = repository(live_workbench)
    run(root, "commit", "--allow-empty", "-m", "base")
    with httpx.Client(base_url=live_workbench.base_url) as client:
        register(client, root)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            page.set_default_timeout(10000)
            page.goto(live_workbench.base_url)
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
            page.locator("#btn-stage-action", has_text="继续归档").wait_for()
            page.click("#btn-stage-action")
            page.click("#btn-archive-only")
            page.wait_for_function("() => state.selectedSpec.status === 'archived'")
            assert not run(root, "tag") and not run(remote, "for-each-ref")
        finally:
            page.close()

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


def start_review(hub, client, agent_bin, policy, *, fail_build=False):
    root, remote = repository(hub)
    run(root, "commit", "--allow-empty", "-m", "base")
    check_targets(hub.output_dir, root)
    run(root, "push", "origin", "release-test")
    register(client, root)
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
