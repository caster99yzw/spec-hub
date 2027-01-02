"""CLI and live-workbench lifecycle contract with real child processes."""
import json
import os
from pathlib import Path

import httpx
import pytest

from chain_checks import calls, plugin, wait_for
from workbench_checks import cli


def test_plugin_controls_and_lifecycle(probe_workbench):
    hub = probe_workbench
    events = ["before_save", "after_save", "before_status_change", "after_status_change",
              "after_phase_done", "before_session_start", "before_archive", "after_archive"]
    root = plugin(hub, dict.fromkeys(events, "ok"), required=["OFFLINE_REQUIRED"])
    with httpx.Client(base_url=hub.base_url) as client:
        assert client.get("/api/plugins").json() == []
        installed = cli(hub, "plugin", "install", root, "--projects", "alpha-app")
        assert installed["missing_env"] == ["OFFLINE_REQUIRED"]
        assert client.get("/api/plugins").json()[0]["projects"] == ["alpha-app"]
        cli(hub, "new", "outside", "--project", "unrelated-proj")
        cli(hub, "new", "silent", "--project", "alpha-app", "--no-hooks")
        cli(hub, "status", "silent", "saved", "--no-hooks")
        blocked = cli(hub, "archive", "silent", "--no-hooks", error=True)
        assert "请完成全部阶段 TODO 后归档" in blocked["error"]
        cli(hub, "todo", "check", "silent", "P1", 1, "--no-hooks")
        cli(hub, "archive", "silent", "--no-hooks")
        client.post("/api/plugins/observe/disable").raise_for_status()
        assert not cli(hub, "plugin", "list")[0]["enabled"]
        cli(hub, "new", "disabled", "--project", "alpha-app")
        cli(hub, "plugin", "enable", "observe")
        cli(hub, "plugin", "scope", "observe", "--all")
        assert not client.get("/api/plugins").json()[0]["projects"]
        cli(hub, "show", hub.spec_slug)
        assert not calls(root)
        cli(hub, "new", "observed", "--project", "unrelated-proj")
        doc = cli(hub, "show", "observed")
        assert doc["ext_data"]["observed"] == "after_save"
        assert doc["ext_links"][0]["url"] == "https://example.invalid/case"
        url = "/api/specs/observed"
        client.post(url + "/status", json={"status": "in_progress"}).raise_for_status()
        cli(hub, "todo", "check", "observed", "P1", 1)
        sid = client.post(url + "/session", json={}).raise_for_status().json()["session_id"]
        probe = hub.data_dir / (sid + ".probe")
        wait_for(probe.exists)
        data = json.loads(probe.read_text(encoding="utf-8"))
        assert data["plugin"] == "injected" and Path(data["data"]) == hub.data_dir
        cli(hub, "archive", "observed")
        assert [x["event"] for x in calls(root)] == events
        assert all(x["project"]["name"] == "unrelated-proj" for x in calls(root))
        result = cli(hub, "plugin", "test", "observe", "after_save", hub.spec_slug)
        assert result["matched_hooks"] == 1 and result["results"][0]["ok"]
        # A running workbench must pick up the edited manifest without reinstalling.
        prior = len(calls(root))
        plugin(hub, {"before_save": "block"})
        blocked = client.post("/api/specs", json={"project": "alpha-app", "slug": "hot-reload"})
        assert blocked.status_code == 409 and blocked.json()["event"] == "before_save"
        assert not (hub.data_dir / "specs/alpha-app/hot-reload.md").exists()
        plugin(hub, {"after_save": "ok"})
        client.post("/api/specs", json={"project": "alpha-app", "slug": "hot-reload"}).raise_for_status()
        assert [x["event"] for x in calls(root)[prior:]] == ["before_save", "after_save"]
        cli(hub, "plugin", "uninstall", "observe")
        assert root.exists() and not client.get("/api/plugins").json()


@pytest.mark.parametrize("event", ["before_save", "after_save"])
def test_block_boundary(live_workbench, event):
    hub = live_workbench
    root = plugin(hub, {"before_save": "ok", "after_save": "ok", event: "block"})
    cli(hub, "plugin", "install", root)
    failure = cli(hub, "new", "blocked", "--project", "alpha-app", error=True)
    assert "synthetic failure" in failure["error"]
    written = event == "after_save"
    assert (hub.data_dir / "specs/alpha-app/blocked.md").exists() == written
    cli(hub, "show", "blocked", error=not written)
    assert [row["event"] for row in calls(root)] == (["before_save", "after_save"] if written else ["before_save"])


def test_manifest_and_warn(live_workbench):
    hub = live_workbench
    root = plugin(hub, {"unknown": "ok"})
    cli(hub, "plugin", "install", root, error=True)
    plugin(hub, {"before_save": "warn", "after_save": "invalid", "before_archive": "timeout"})
    cli(hub, "plugin", "install", root)
    doc = cli(hub, "new", "warning", "--project", "alpha-app")
    assert doc["status"] == "draft"
    assert len(doc["hook_results"]) == 2
    assert all(not x["ok"] and x["message"] for x in doc["hook_results"])
    archived = cli(hub, "archive", "warning")
    assert archived["status"] == "archived"
    assert "timed out" in archived["hook_results"][0]["message"]


def test_local_git_ref(live_workbench):
    from publication_probe import run

    hub = live_workbench
    source = plugin(hub, {"after_save": "ok"})
    destination = hub.output_dir / "source.git"
    assert source.resolve().parent == destination.resolve().parent == hub.output_dir
    run(source, "init", "-b", "stable")
    assert Path(run(source, "rev-parse", "--show-toplevel")).resolve() == source
    run(source, "add", ".")
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
    run(source, *identity, "commit", "-m", "stable")
    stable = run(source, "rev-parse", "HEAD")
    run(source, "switch", "-c", "next")
    plugin(hub, {"before_save": "block"})
    run(source, "add", ".")
    run(source, *identity, "commit", "-m", "different default")
    run(hub.output_dir, "clone", "--bare", str(source), str(destination))
    entry = cli(hub, "plugin", "install", destination, "--ref", "stable")["plugin"]
    path = Path(entry["path"])
    assert entry["source_type"] == "git" and path.parent == hub.data_dir / "plugins"
    assert run(path, "rev-parse", "HEAD") == stable
    assert not list(path.parent.glob(".staging-*"))
    cli(hub, "plugin", "install", destination, "--ref", "nonexistent", error=True)
    assert run(path, "rev-parse", "HEAD") == stable
    if os.name == "nt":
        # A normal Windows reader denies replacement but still permits registry reads.
        registry = hub.data_dir / "plugins.json"
        original = registry.read_bytes()
        with registry.open("rb"), httpx.Client(base_url=hub.base_url, timeout=15) as client:
            response = client.post("/api/plugins/install", json={"source": str(destination), "ref": "next"})
            assert response.status_code == 409, response.text
            assert run(path, "rev-parse", "HEAD") == stable
            error = cli(hub, "plugin", "install", destination, "--ref", "next", error=True)
            assert "注册表" in error["error"] == response.json()["detail"]
            assert client.get("/api/plugins").json()[0]["ref"] == "stable"
        assert registry.read_bytes() == original
        assert run(path, "rev-parse", "HEAD") == stable
        assert not list(path.parent.glob(".staging-*"))
    assert cli(hub, "plugin", "install", destination, "--ref", "stable")["plugin"]["path"] == str(path)
    assert run(path, "rev-parse", "HEAD") == stable
    assert not list(path.parent.glob(".staging-*"))
    cli(hub, "new", "git-source", "--project", "alpha-app")
    assert [r["event"] for r in calls(path)] == ["after_save"]
    cli(hub, "plugin", "uninstall", "observe")
    assert not path.exists() and destination.is_dir()
