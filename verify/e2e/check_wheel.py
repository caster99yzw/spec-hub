"""Explicit Windows acceptance check after release.ps1 -CheckOnly."""
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from spec_hub import __release_date__, __version__
from spec_hub.core.review import PROMPT_ASSET_META
from workbench_checks import record_transcript, run_configured_hook, workbench_page


ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / ".venv/release-check"
CLI = ENV / "Scripts/spechub.exe"
PACKAGE = ENV / "Lib/site-packages/spec_hub"


def test_installed_workbench(tmp_path, start_workbench, browser, agent_bin):
    assert ROOT not in tmp_path.resolve().parents
    version = subprocess.check_output([CLI, "version", "--json"], cwd=tmp_path, timeout=15)
    assert json.loads(version) == {
        "tool_version": __version__, "release_date": __release_date__, "repo_version": None,
    }
    inherited = PACKAGE / "reviews" / "preferences"
    assert not inherited.exists()
    prefs = subprocess.check_output(
        [CLI, "pref", "list", "--json"], cwd=tmp_path, timeout=15,
        env={**os.environ, "SPECHUB_PREFERENCES_DIR": str(inherited)},
    )
    expected = ROOT / "spec_hub/assets/preferences"
    installed = PACKAGE / "assets/preferences"
    files = {path.name: path.read_bytes() for path in expected.glob("pref-*.md")}
    assert files and not inherited.exists()
    assert {Path(row["source_path"]) for row in json.loads(prefs)} == {installed / name for name in files}
    for name, content in files.items():
        assert (installed / name).read_bytes() == content
    options = dict(app_root=tmp_path, launcher=CLI)
    with start_workbench("w", **options) as hub, httpx.Client(base_url=hub.base_url) as client:
        (hub.output_dir / "version.json").write_bytes(version)
        (hub.output_dir / "preferences.json").write_bytes(prefs)
        health = client.get("/api/health").raise_for_status()
        (hub.output_dir / "health.json").write_bytes(health.content)
        assert health.json()["version"] == __version__
        assert health.json()["release_date"] == __release_date__
        assert Path(health.json()["data_dir"]) == hub.data_dir
        profile = client.get("/api/reviewer/profile").raise_for_status().json()
        assert Path(profile["prompts_dir"]) == PACKAGE / "assets" / "prompts"
        prompts = [a for a in profile["assets"] if a["id"].startswith("prompt:")]
        files = sorted((ROOT / "spec_hub/assets/prompts").glob("*.md"))
        assert {p.stem for p in files} == set(PROMPT_ASSET_META)
        files.sort(key=lambda p: PROMPT_ASSET_META[p.stem][0] != "review_prompt")
        for asset, path in zip(prompts, files, strict=True):
            assert asset["id"] == f"prompt:{path.stem}"
            assert (asset["group"], asset["group_label"], asset["title"]) == PROMPT_ASSET_META[path.stem]
            assert Path(asset["file_path"]) == PACKAGE / "assets" / "prompts" / path.name
            assert asset["content"] == path.read_text("utf-8")
        check_browser(hub, browser, client)
        url = f"/api/specs/{hub.spec_slug}"
        session = client.get(url).raise_for_status().json()["session"]
        record_transcript(hub, client, session, "old")

    with start_workbench("w", **options, restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url
    ) as client:
        paths = dict(python=ENV / "Scripts/python.exe", package=PACKAGE)
        resumed = client.post(url + "/session", json={}).raise_for_status().json()
        assert resumed["resumed"] and resumed["claude_session_id"] == "old"
        settings = run_configured_hook(hub, client, resumed, **paths)
        fresh = client.post(url + "/session", json={
            "resume": False, "reuse_existing": False,
        }).raise_for_status().json()
        assert not fresh["resumed"] and fresh["session_id"] != resumed["session_id"]
        assert run_configured_hook(hub, client, fresh, **paths) != settings


def check_browser(hub, browser, client):
    with workbench_page(hub, browser) as page:
        card = page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]')
        card.wait_for()
        page.screenshot(path=str(hub.screenshots_dir / "home.png"))
        page.click("#btn-agent-settings")
        page.check('#appearance [value="dark"]')
        page.keyboard.press("Escape")
        page.reload(wait_until="networkidle")
        assert page.locator("html").get_attribute("data-appearance") == "dark"
        page.screenshot(path=hub.screenshots_dir / "dark.png")
        urls = page.evaluate("performance.getEntriesByType('resource').map(e => e.name)")
        assets = [u for u in urls if u.startswith(hub.base_url + "/static/")]
        (hub.output_dir / "static.json").write_text(json.dumps(assets, indent=2))
        files = set()
        for asset in assets:
            name = urlsplit(asset).path.removeprefix("/static/")
            files.add(name)
            assert client.get(asset).raise_for_status().content == (ROOT / "spec_hub_web" / name).read_bytes()
        assert {"app.js", "core/state.js", "features/terminal.js"} <= files
        versions = {
            urlsplit(u).query for u in assets
            if urlsplit(u).path.endswith(".js") and "/vendor/" not in u
        }
        assert len(versions) == 1 and next(iter(versions)).startswith("v=")
        client.post("/api/specs", json={
            "slug": "other", "project": "unrelated-proj", "title": "Second project", "no_hooks": True,
        }).raise_for_status()
        page.reload(wait_until="networkidle")
        card.click()
        page.click("#btn-toggle-agent")
        page.wait_for_function("() => state.termPool[state.activeSessionId]?.ws.readyState === 1")
        main_id = page.evaluate("state.activeSessionId")
        page.locator('.spec-card[data-slug="other"]').click()
        page.wait_for_function("() => state.selectedSpec?.slug === 'other'")
        page.click("#btn-toggle-agent")
        page.wait_for_function("""sid => state.activeSessionId !== sid &&
            state.termPool[state.activeSessionId]?.ws.readyState === 1""", arg=main_id)
        card.click()
        page.wait_for_function("sid => state.activeSessionId === sid", arg=main_id)
        assert page.locator(".slot-active").count() == 1
        page.evaluate("window.oldSocket = state.termPool[state.activeSessionId].ws; oldSocket.close()")
        page.wait_for_function("""() => {
            const socket = state.termPool[state.activeSessionId]?.ws
            return socket !== oldSocket && socket?.readyState === 1
        }""")
        assert page.evaluate("state.activeSessionId") == main_id
        page.screenshot(path=str(hub.screenshots_dir / "reconnected.png"))
