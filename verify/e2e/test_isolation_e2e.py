"""The pytest process observes the real service and PTY across a forced exit."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import psutil
import pytest

from workbench_checks import record_transcript
from workbench_process import listeners, snapshot


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user registry")
def test_distill_child_environment(native_project, workbench_output_dir, monkeypatch):
    """Probe the real child environment without launching a model or reading HKCU."""
    from spec_hub.core import distill as distiller

    profile = workbench_output_dir / "test-profile"
    profile.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    with patch("winreg.OpenKey", side_effect=AssertionError("unexpected registry lookup")):
        env = distiller._build_headless_claude_env(
            base_env=os.environ, home_dir=workbench_output_dir / "profile",
        )
    assert not any(key.startswith(("ANTHROPIC_", "CLAUDE_")) for key in env
                   if key not in {"ANTHROPIC_MODEL", "CLAUDE_CONFIG_DIR"})
    assert "OPENAI_API_KEY" not in env and "HTTPS_PROXY" not in env
    probe = subprocess.run(
        [sys.executable, "-c", (
            "import json, os, pathlib; "
            "print(json.dumps([str(pathlib.Path.home()), os.environ['CLAUDE_CONFIG_DIR'], "
            "os.environ['SPECHUB_PREFERENCES_DIR'], os.getcwd()]))"
        )],
        cwd=native_project, env=env, capture_output=True, encoding="utf-8", check=True, timeout=10,
    )
    home, config, prefs, cwd = map(Path, json.loads(probe.stdout))
    assert home == workbench_output_dir / "profile"
    assert config == profile
    assert prefs == workbench_output_dir / "data/preferences"
    assert cwd == native_project


def _mark(instance, name):
    with httpx.Client(base_url=instance.base_url) as client:
        prefs = Path(client.get("/api/reviewer/profile").raise_for_status().json()["preferences_dir"])
        assert prefs == instance.data_dir / "preferences"
        client.post("/api/specs", json={"project": "alpha-app", "slug": name}).raise_for_status()
        tab = client.post(f"/api/specs/{instance.spec_slug}/verify-sessions", json={
            "verifies": [{"project": "alpha-app", "name": "ui-smoke"}],
        }).raise_for_status().json()["sessions"][0]
        # Claude embeds the absolute cwd a second time in its transcript path.
        sid = name
        record_transcript(instance, client, tab, sid)
        children = psutil.Process(instance.pid).children(recursive=True)
        shells = [p for p in children if p.name().lower() == "cmd.exe"]
        assert shells
        for shell in shells:
            env = shell.environ()
            assert Path(env["SPECHUB_PREFERENCES_DIR"]) == prefs
            assert Path(env["SPECHUB_DATA_DIR"]) == instance.data_dir
            assert "OPENAI_API_KEY" not in env
        (instance.output_dir / "paths.json").write_text(json.dumps({
            "preferences": str(prefs), "shell_preferences": env["SPECHUB_PREFERENCES_DIR"],
            "data": str(instance.data_dir), "repo": str(instance.alpha_root),
            "screenshots": str(instance.screenshots_dir), "log": str(instance.server_log_path),
        }, indent=2), encoding="utf-8")
        marker = prefs / "pref-marker.md"
        marker.write_text(name, encoding="utf-8", newline="\n")
        return marker, sid


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ConPTY and job ownership")
def test_interrupt_and_restore(workbench_output_dir, start_workbench, monkeypatch):
    root = workbench_output_dir
    parent = root / "parent"
    parent.mkdir()
    original = parent / "pref-marker.md"
    original.write_text("parent", encoding="utf-8", newline="\n")
    before = _digest(original)
    monkeypatch.setenv("SPECHUB_PREFERENCES_DIR", str(parent))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    with start_workbench("b") as b:
        other, _ = _mark(b, "only-b")
        unchanged = _digest(other)
        with start_workbench("a") as a:
            for field in ("port", "data_dir", "alpha_root", "server_log_path", "screenshots_dir"):
                assert getattr(a, field) != getattr(b, field)
            marker, sid = _mark(a, "only-a")
            digests = {"parent": [before, _digest(original)], "peer": [unchanged, _digest(other)]}
            (root / "preferences.json").write_text(json.dumps(digests, indent=2))
            assert all(old == new for old, new in digests.values())
            for instance, missing in ((a, "only-b"), (b, "only-a")):
                assert httpx.get(f"{instance.base_url}/api/specs/{missing}").status_code == 404

            server = psutil.Process(a.pid)
            tree = [server, *server.children(recursive=True)]
            assert any(p.name().lower() == "cmd.exe" for p in tree)
            snapshot(root, "interrupt", a.port, tree, pid=a.pid, peer=b.pid)
            server.kill()
            code = server.wait(timeout=5)

        psutil.wait_procs(tree, timeout=5)
        after = snapshot(root, "after", a.port, tree, exit_code=code,
                         tail=a.server_log_path.read_text(encoding="utf-8")[-1000:])
        assert not after["alive"] and not after["listeners"]
        assert httpx.get(b.base_url + "/api/specs/only-b").raise_for_status().json()["slug"] == "only-b"
        with start_workbench("a", restart=True) as restarted:
            assert marker.read_text(encoding="utf-8") == "only-a"
            with httpx.Client(base_url=restarted.base_url) as client:
                assert client.get("/api/specs/only-a").raise_for_status().json()["slug"] == "only-a"
                restore = f"/api/specs/{a.spec_slug}/verify-sessions/restore"
                tabs = client.post(restore).raise_for_status().json()["sessions"]
                assert [tab["claude_session_id"] for tab in tabs] == [sid]
                assert client.post(restore).raise_for_status().json()["sessions"] == []
                assert len(client.get("/api/sessions").json()) == 1
                (root / "restored.json").write_text(json.dumps(tabs, indent=2), encoding="utf-8")


def test_occupied_port(live_workbench, start_workbench):
    owner = live_workbench
    with pytest.raises(RuntimeError, match=f"Startup failed on {owner.port}"):
        with start_workbench("collision", restart=True, port=owner.port):
            pytest.fail("accepted another instance's health response")
    assert listeners(owner.port) == [owner.pid]
    assert httpx.get(owner.base_url + "/api/health").json()["data_dir"] == str(owner.data_dir)
    collision = owner.output_dir / "collision"
    records = [json.loads(line) for line in (collision / "processes.jsonl").read_text().splitlines()]
    assert records[0]["event"] == "startup-error"
    assert records[0]["listeners"] == [owner.pid]
    assert records[-1]["event"] == "stopped" and not records[-1]["alive"]
    assert (collision / "server.log").stat().st_size > 0
