"""Workbench module caching, foreground reconciliation and out-of-order reads."""
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from starlette.responses import Response

from chain_checks import plugin
from spec_hub.config import resolve_paths
from spec_hub.app import create_app
from workbench_checks import cli, observe_page, serve_app, workbench_page


def test_module_cache_upgrade(workbench_output_dir, browser, isolate_environment):
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    legacy = {"/static/app.js?v=50", "/static/agents.js?v=4"}
    hits = Counter()

    @app.middleware("http")
    async def legacy_scripts(request, call_next):
        key = request.url.path + "?" + request.url.query
        if key in legacy:
            hits[key] += 1
            return Response("window.legacy = true;", media_type="text/javascript",
                            headers={"Cache-Control": "public, max-age=3600"})
        return await call_next(request)

    with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}"
        for warm in (True, False):
            page = browser.new_page()
            try:
                if warm:
                    page.goto(url + "/api/health")
                    for _ in range(2):
                        for src in legacy:
                            page.add_script_tag(url=url + src)
                    assert page.evaluate("window.legacy")
                    assert hits == Counter(legacy)
                modules = []
                page.on("response", lambda r: modules.append(r) if ".js?" in r.url else None)
                with observe_page(page):
                    page.goto(url, wait_until="networkidle")
                    assert not page.evaluate("Boolean(window.legacy)")
                    version = urlsplit(page.locator('script[type="module"]').get_attribute("src")).query
                    assert version and version != "v=50"
                    paths = [urlsplit(r.url).path for r in modules]
                    assert len(set(paths)) == len(paths)
                    assert {"/static/core/http.js", "/static/features/agents.js",
                            "/static/features/terminal.js"}.issubset(paths)
                    assert all(r.ok and urlsplit(r.url).query == version for r in modules)
            finally:
                page.close()
        assert hits == Counter(legacy)


def test_late_selection_and_dirty_read(live_workbench, browser):
    hub = live_workbench
    cli(hub, "new", "other", "--project", "unrelated-proj", "--no-hooks")
    with workbench_page(hub, browser) as page:
        pending = []
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method == "POST" else None)
        page.route("**/api/specs/other", lambda route: pending.append(route), times=1)
        with page.expect_request("**/api/specs/other"):
            page.click('[data-slug="other"]')
        page.click(f'[data-slug="{hub.spec_slug}"]')
        page.wait_for_function("s => state.selectedSpec?.slug === s", arg=hub.spec_slug)
        with page.expect_response("**/api/specs/other"):
            pending.pop().continue_()

        # Keep a stale snapshot in flight while an external writer changes the file.
        page.evaluate("""() => {
            const original = window.fetch;
            window.listReads = 0;
            window.fetch = async (path, opts) => {
                const result = await original(path, opts);
                if (path.startsWith("/api/specs?") && ++window.listReads === 1) {
                    await new Promise(resolve => { window.releaseSnapshot = resolve; });
                }
                return result;
            };
            window.dispatchEvent(new Event("focus"));
        }""")
        page.wait_for_function("() => !!window.releaseSnapshot")
        assert page.evaluate("state.selectedSlug") == hub.spec_slug
        cli(hub, "todo", "check", hub.spec_slug, "P1", 1)
        page.evaluate("""() => {
            window.dispatchEvent(new Event("online"));
            window.dispatchEvent(new Event("focus"));
        }""")
        with page.expect_request("**/api/specs?*", timeout=3000):
            page.evaluate("window.releaseSnapshot()")
        page.wait_for_function("() => state.selectedSpec.phases[0].done > 0", timeout=3000)
        assert page.evaluate("state.selectedSlug") == hub.spec_slug
        assert page.evaluate("window.listReads") == 2
        assert not writes


def test_hidden_resume_and_calibration(probe_workbench, browser):
    hub = probe_workbench
    root = plugin(hub, {"intake_pull": "ok"}, items=[
        {"external_id": "sync", "project": "alpha-app", "title": "sync"}])
    cli(hub, "plugin", "install", root)
    with workbench_page(hub, browser) as page:
        calls = Counter()
        page.on("request", lambda r: calls.update([urlsplit(r.url).path]))
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable:true, value:true});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_timeout(5200)
        assert not calls
        with page.expect_response("**/api/specs?*", timeout=2000):
            page.evaluate("""() => {
                delete document.hidden;
                document.dispatchEvent(new Event('visibilitychange'));
                window.dispatchEvent(new Event('focus'));
            }""")
        assert calls == Counter(["/api/projects", "/api/specs", "/api/intake/orders"])
        start = time.monotonic()
        repo = hub.output_dir / "calibration"
        repo.mkdir()
        with httpx.Client(base_url=hub.base_url) as client:
            client.post("/api/projects", json={"name": "calibration", "root_path": str(repo)}).raise_for_status()
            client.post("/api/intake/pull", json={}).raise_for_status()
        page.wait_for_function("""() => state.projects.some(p => p.name === "calibration") &&
            !document.querySelector("#intake-pool-dot").classList.contains("hidden")""", timeout=17000)
        (hub.output_dir / "calibration.txt").write_text(f"{time.monotonic() - start:.3f}s")


def test_reconnect_keeps_focus_and_terminal(live_workbench, browser):
    hub = live_workbench
    with workbench_page(hub, browser) as page:
        page.click(f'[data-slug="{hub.spec_slug}"]')
        page.click("#btn-toggle-agent")
        page.wait_for_function("() => state.termPool[state.activeSessionId]?.ws.readyState === 1")
        page.focus("#search-input")
        with page.expect_request("**/api/projects", timeout=3500):
            page.evaluate("""() => {
                window.initial = state.termPool[state.activeSessionId];
                window.socketBefore = initial.ws;
                initial.ws.close();
            }""")
        page.wait_for_function("""() => initial.ws !== socketBefore && initial.ws.readyState === 1""")
        assert page.evaluate("state.termPool[state.activeSessionId] === initial")
        assert page.evaluate("document.activeElement.id") == "search-input"
        assert page.locator(".xterm-slot.slot-active").count() == 1


def test_side_tab_launch_during_document_refresh(probe_workbench, browser):
    hub = probe_workbench
    doc = httpx.get(f"{hub.base_url}/api/specs/{hub.spec_slug}").raise_for_status().json()
    path = Path(doc["file_path"])
    with workbench_page(hub, browser) as page:
        page.click(f'[data-slug="{hub.spec_slug}"]')
        page.click("#btn-toggle-agent")
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen")
        for kind in ("verify", "chat"):
            page.evaluate("""kind => {
                const original = window.fetch;
                window.releaseLaunch = null;
                window.fetch = async (path, options) => {
                    const result = await original(path, options);
                    if (path.endsWith("/" + kind + "-sessions")) {
                        window.fetch = original;
                        await new Promise(resolve => { window.releaseLaunch = resolve; });
                    }
                    return result;
                };
            }""", kind)
            page.click(f"#btn-open-{kind}")
            if kind == "verify":
                case = page.locator('label[data-verify-key="alpha-app:ui-smoke"] input')
                case.check()
                page.click("#btn-launch-verify")
            page.wait_for_function("() => !!window.releaseLaunch")
            marker = "refresh-during-" + kind
            with path.open("a", encoding="utf-8") as file:
                file.write("\n" + marker + "\n")
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            page.wait_for_function("m => state.selectedSpec.content.includes(m)", arg=marker)
            if kind == "verify":
                case.uncheck()
                case.check()
                assert page.is_disabled("#btn-launch-verify")
            page.evaluate("window.releaseLaunch()")
            page.locator("#verify-modal").wait_for(state="hidden")
            tab = page.locator(f'.term-tab.active[data-tab-kind="{kind}"]')
            tab.wait_for()
            assert page.evaluate("state.activeSessionId") == tab.get_attribute("data-session-id")


def test_online_after_failed_boot(live_workbench, browser):
    hub = live_workbench
    page = browser.new_page()
    failures = []
    errors = []
    try:
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("requestfailed", lambda request: failures.append(request.url))
        page.route("**/api/projects", lambda route: route.abort("internetdisconnected"), times=1)
        page.goto(hub.base_url)
        page.locator("#feedback-banner.error").wait_for(timeout=3000)
        assert failures == [hub.base_url + "/api/projects"]
        with page.expect_response("**/api/projects", timeout=2000) as response:
            page.evaluate("window.dispatchEvent(new Event('online'))")
        assert response.value.ok
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').wait_for(timeout=3000)
        assert not errors
    finally:
        page.close()


def test_verify_selection_does_not_follow_palette(live_workbench, browser):
    hub = live_workbench
    cli(hub, "new", "other", "--project", "unrelated-proj", "--no-hooks")
    httpx.post(hub.base_url + "/api/specs/other/status",
               json={"status": "saved", "no_hooks": True}).raise_for_status()
    with workbench_page(hub, browser) as page:
        page.click(f'.spec-card[data-slug="{hub.spec_slug}"]')
        page.click("#btn-toggle-agent")
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen")
        page.click("#btn-open-verify")
        case = page.locator('label[data-verify-key="alpha-app:ui-smoke"] input')
        case.check()
        assert page.is_enabled("#btn-launch-verify")
        page.fill("#verify-note", "alpha only")
        page.keyboard.press("Control+k")
        page.locator(".palette-item", has_text="unrelated-proj").click()
        page.wait_for_function("() => state.selectedSpec?.slug === 'other'")
        assert page.is_hidden("#verify-modal")
        assert page.is_disabled("#btn-launch-verify")
        page.click(f'.spec-card[data-slug="{hub.spec_slug}"]')
        page.click("#btn-open-verify")
        case.wait_for()
        assert page.input_value("#verify-note") == ""
        assert not case.is_checked()
        assert page.is_disabled("#btn-launch-verify")
