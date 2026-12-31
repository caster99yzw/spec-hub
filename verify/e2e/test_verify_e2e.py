"""Verify discovery, real CLI process boundary and legacy session recovery."""
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from workbench_checks import cli, record_transcript, workbench_page


def test_discovery_and_dirty_recommendations(live_workbench, browser):
    import _winapi

    hub = live_workbench
    root, beta = hub.alpha_root, hub.beta_root
    subprocess.run(["git", "init", "--quiet", str(beta.parent / "empty")], check=True)
    (beta / "verify/ui-smoke.md").write_text("# Beta smoke\n")
    (root / "untracked.txt").write_text("new")
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True)
    assert "AM README.md" in status and "?? untracked.txt" in status
    _winapi.CreateJunction(str(beta), str(beta.parent / "link"))
    cli(hub, "project", "add", "beta-lib", beta)
    cases = cli(hub, "verify", "list")
    assert sorted((c["project"], c["name"]) for c in cases) == [
        ("alpha-app", "ui-smoke"), ("beta-lib", "perf-check"), ("beta-lib", "ui-smoke"),
        ("unrelated-proj", "other"),
    ]
    assert cli(hub, "verify", "list", "--project", "beta-lib") == [
        c for c in cases if c["project"] == "beta-lib"]
    grouped = httpx.get(hub.base_url + "/api/verifies", params={"projects": "beta-lib"}).json()
    assert grouped == [{"project": "beta-lib", "root_path": str(beta),
                        "verifies": [c for c in cases if c["project"] == "beta-lib"]}]
    assert httpx.get(hub.base_url + "/api/verifies?projects=missing").status_code == 404
    repos = httpx.get(f"{hub.base_url}/api/specs/{hub.spec_slug}/verify-context").json()["repos"]
    assert sorted(r["name"] for r in repos) == ["alpha-app", "beta-lib", "empty"]
    assert {r["name"] for r in repos if r["dirty"]} == {"alpha-app", "beta-lib"}
    for repo in repos:
        for case in repo["verifies"]:
            assert Path(case["file_path"]) == Path(repo["root_path"]) / "verify" / (case["name"] + ".md")
            assert case["title"] == Path(case["file_path"]).read_text(encoding="utf-8").splitlines()[0][2:]
    with workbench_page(hub, browser) as page:
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        page.click("#btn-toggle-agent")
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen")
        page.click("#btn-open-verify")
        page.wait_for_selector('[data-verify-key="beta-lib:ui-smoke"]')
        checked = page.locator("#verify-projects-list label:has(input:checked)")
        assert sorted(checked.evaluate_all("els => els.map(e => e.dataset.project)")) == ["alpha-app", "beta-lib"]
        expect(page.locator('[data-verify-key$=":ui-smoke"]')).to_have_count(2)


def test_cli_preview_and_launch(live_workbench, agent_bin):
    hub = live_workbench
    args = ("verify", "run", hub.spec_slug, "--verify", "alpha-app:ui-smoke",
            "--changed-projects", "alpha-app,unrelated-proj", "--note", "验证边界")
    trace = hub.output_dir / "launches.txt"
    env = {"PATH": str(agent_bin), "E2E_AGENT_TRACE": str(trace)}
    preview = cli(hub, *args, env=env)
    assert Path(preview["cwd"]) == hub.alpha_root
    assert [p["name"] for p in preview["changed_projects"]] == ["alpha-app", "unrelated-proj"]
    for prompt in (preview["prompt"], cli(hub, *args, "--print-prompt", raw=True, env=env)):
        assert all(t in prompt for t in ("验证边界", "ui-smoke", "unrelated-proj", "report.md"))
    for ref in ("broken", "missing:ui-smoke", "alpha-app:unknown"):
        cli(hub, *args[:4], ref, error=True, env=env)
        cli(hub, *args[:4], ref, raw=True, error=True, env=env)
    assert not trace.exists()
    assert not (hub.alpha_root / "outputs").exists()
    result = json.loads(cli(hub, *args, raw=True, env=env))
    assert trace.read_text().splitlines() == ["started"]
    assert Path(result["cwd"]) == hub.alpha_root and Path(result["data"]) == hub.data_dir
    output = Path(result["output"])
    assert output.parent == hub.alpha_root / "outputs/verify" and output.is_dir()
    assert result["args"][-1] == preview["prompt"].replace(preview["output_dir"], str(output))


def _open(hub, client, project, name, sid):
    tab = client.post(f"/api/specs/{hub.spec_slug}/verify-sessions", json={
        "verifies": [{"project": project, "name": name}],
    }).raise_for_status().json()["sessions"][0]
    record_transcript(hub, client, tab, sid)
    return tab["session_id"]


def test_upgrade_and_restore_once(start_workbench, browser, agent_bin):
    with start_workbench("v") as hub, httpx.Client(base_url=hub.base_url) as client:
        url = f"/api/specs/{hub.spec_slug}"
        main = client.post(url + "/session", json={}).raise_for_status().json()
        record_transcript(hub, client, main, "m")
        _open(hub, client, "alpha-app", "ui-smoke", "z")
        _open(hub, client, "alpha-app", "ui-smoke", "a")
        closed = _open(hub, client, "alpha-app", "ui-smoke", "c")
        client.delete(f"/api/sessions/{closed}").raise_for_status()
        _open(hub, client, "beta-lib", "perf-check", "b")
        original = {s["claude_session_id"]: s["output_dir"] for s in client.get(url).json()["sessions"]
                    if s["mode"] == "verify"}
        before = cli(hub, "sessions", hub.spec_slug)
    with closing(sqlite3.connect(hub.data_dir / "spec_hub.db")) as db:
        db.execute("ALTER TABLE sessions DROP COLUMN closed_by_user")
    with start_workbench("v", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url
    ) as client:
        assert cli(hub, "sessions", hub.spec_slug) == before
        with closing(sqlite3.connect(hub.data_dir / "spec_hub.db")) as db:
            flags = dict(db.execute("SELECT claude_session_id, closed_by_user FROM sessions"))
        assert flags == {"m": 0, "z": 0, "a": 0, "b": 0, "c": 1}
        assert client.get(url).json()["claude_session_id"] == "m"
        assert client.get(url).json()["resumable_verify_count"] == 3
        hub.beta_root.rename(hub.beta_root.with_name("moved"))
        assert client.get(url).json()["resumable_verify_count"] == 2
        with workbench_page(hub, browser) as page:
            page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
            tabs = page.locator('#terminal-tabs .term-tab[data-tab-kind="verify"]')
            expect(tabs).to_have_count(2)
            assert client.post(url + "/verify-sessions/restore").json()["sessions"] == []
            sessions = client.get(url).json()["sessions"]
            restored = [s for s in sessions if s["mode"] == "verify"]
            assert [s["claude_session_id"] for s in restored] == ["z", "a"]
            assert [s["output_dir"] for s in restored] == [original["z"], original["a"]]
            assert len({s["output_dir"] for s in restored}) == 2
            for tab in restored:
                assert tab["resumed"] and Path(tab["cwd"]) == hub.alpha_root
                log = Path(tab["terminal_log_path"])
                assert log == Path(tab["output_dir"]) / "terminal.log"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    bindings = [line for line in log.read_text(encoding="utf-8").splitlines()
                                if line.startswith("Binding ")]
                    if bindings:
                        break
                    time.sleep(0.05)
                assert bindings == [f"Binding --resume {tab['claude_session_id']}"]
            assert tabs.evaluate_all("els => els.map(el => el.dataset.sessionId)") == [
                s["session_id"] for s in restored
            ]


@pytest.mark.parametrize("archive", [False, True])
def test_finished_spec_skips_restore(start_workbench, archive):
    with start_workbench("f") as hub, httpx.Client(base_url=hub.base_url) as client:
        _open(hub, client, "alpha-app", "ui-smoke", "f")
    cli(hub, "status", hub.spec_slug, "done")
    if archive:
        cli(hub, "archive", hub.spec_slug)
    with start_workbench("f", restart=True) as hub, httpx.Client(base_url=hub.base_url) as client:
        url = f"/api/specs/{hub.spec_slug}"
        assert client.get(url).json()["resumable_verify_count"] == 0
        assert client.post(url + "/verify-sessions/restore").json()["sessions"] == []
