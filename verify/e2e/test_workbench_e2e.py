from pathlib import Path

import httpx
from playwright.sync_api import expect

from workbench_checks import cli, workbench_page


def test_multi_tab_verify_and_zero_js_errors(probe_workbench, browser):
    live_workbench = probe_workbench
    with workbench_page(live_workbench, browser) as page:
        # 1. Sidebar renders seeded spec card & FTS5 search works
        card = page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]')
        card.wait_for(state="visible", timeout=10_000)

        with page.expect_response(lambda r: "/api/specs?" in r.url and "&q=" in r.url):
            page.fill("#search-input", "多页签")
        assert card.is_visible()
        page.fill("#search-input", "")

        # 2. Select spec, inspect doc & TODO writeback, toggle viewports
        card.click()
        page.locator("#spec-workspace").wait_for(state="visible", timeout=5_000)
        assert "端到端多页签验证演示" in page.locator("#doc-rendered").inner_text()

        # Check TODO writeback via API
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            todo_res = client.post(
                f"/api/specs/{live_workbench.spec_slug}/todos/P1/1",
                json={"checked": True, "no_hooks": True},
            )
            assert todo_res.status_code == 200

        # Toggle Doc Raw & back to Rendered; verify manual Review button has been physically removed
        assert page.locator("#btn-review-spec").count() == 0
        page.click("#btn-doc-raw")
        assert not page.locator("#doc-raw").is_hidden()
        page.click("#btn-doc-rendered")
        assert not page.locator("#doc-rendered").is_hidden()

        # Create Modal no longer contains legacy FTS5 related-specs list
        page.click("#btn-create-spec")
        page.locator("#create-modal").wait_for(state="visible", timeout=5_000)
        assert page.locator("#related-list").count() == 0
        page.click("#btn-cancel-create")
        page.locator("#create-modal").wait_for(state="hidden", timeout=5_000)

        # Open Agent pane -> starts real ConPTY main session in fixed "开发" tab
        page.click("#btn-toggle-agent")
        main_tab = page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]')
        main_tab.wait_for(state="visible", timeout=10_000)
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen", timeout=10_000)

        original_sid = page.locator(".xterm-slot.slot-active").get_attribute("data-session-id")
        # 3. Open `+ 验证` modal -> shows ONLY current project + recursive subprojects (no unrelated-proj),
        #    and auto-checks dirty repos detected via git diff!
        page.click("#btn-open-verify")
        page.locator("#verify-modal").wait_for(state="visible", timeout=5_000)

        alpha_chip = page.locator('#verify-projects-list label[data-project="alpha-app"]')
        beta_chip = page.locator('#verify-projects-list label[data-project="beta-lib"]')
        unrelated_chip = page.locator('#verify-projects-list label[data-project="unrelated-proj"]')
        alpha_chip.wait_for(state="visible", timeout=5_000)
        beta_chip.wait_for(state="visible", timeout=5_000)
        assert unrelated_chip.count() == 0
        assert alpha_chip.get_attribute("data-dirty") == "1"
        assert beta_chip.get_attribute("data-dirty") == "1"
        assert alpha_chip.locator("input").is_checked()
        assert beta_chip.locator("input").is_checked()

        case_alpha = page.locator('label[data-verify-key="alpha-app:ui-smoke"] input')
        case_beta = page.locator('label[data-verify-key="beta-lib:perf-check"] input')
        case_alpha.wait_for(state="visible", timeout=5_000)
        case_beta.wait_for(state="visible", timeout=5_000)
        case_alpha.check()
        case_beta.check()
        page.fill("#verify-note", "Playwright E2E 并行验证")

        page.screenshot(path=str(live_workbench.screenshots_dir / "01-verify-modal.png"))

        # 4. Launch 2 parallel Verify tabs
        page.click("#btn-launch-verify")
        page.locator("#verify-modal").wait_for(state="hidden", timeout=10_000)

        verify_tabs = page.locator('#terminal-tabs .term-tab[data-tab-kind="verify"]')
        expect(verify_tabs).to_have_count(2)
        v1_sid = verify_tabs.nth(0).get_attribute("data-session-id")
        v2_sid = verify_tabs.nth(1).get_attribute("data-session-id")
        assert original_sid and v1_sid and v2_sid
        assert len({original_sid, v1_sid, v2_sid}) == 3
        # Auto-switched to first new Verify tab
        assert "active" in (verify_tabs.nth(0).get_attribute("class") or "")

        page.screenshot(path=str(live_workbench.screenshots_dir / "02-multi-tabs.png"))

        # 5. Zero-clear switching: type a marker in Verify Tab #1, switch away & back
        v1_slot = page.locator(f'.xterm-slot[data-session-id="{v1_sid}"]')
        v1_slot.wait_for(state="visible", timeout=5_000)

        def wait_for_terminal(sid, *markers):
            page.wait_for_function(
                """([sid, markers]) => {
                    const buf = state.termPool[sid]?.term.buffer.active;
                    if (!buf) return false;
                    const text = Array.from({length: buf.length},
                        (_, i) => buf.getLine(i)?.translateToString(true) || "").join("");
                    return markers.every(marker => text.includes(marker));
                }""", arg=[sid, markers], timeout=10_000,
            )

        wait_for_terminal(v1_sid, "report.md", "Input received")
        page.keyboard.type("ZERO_CLEAR_MARKER_E2E")
        page.keyboard.press("Enter")
        wait_for_terminal(v1_sid, "ZERO_CLEAR_MARKER_E2E")

        # Switch to main "开发" tab, then Verify Tab #2, then back to Verify Tab #1
        main_tab.click()
        assert "active" in (main_tab.get_attribute("class") or "")
        verify_tabs.nth(1).click()
        assert "active" in (verify_tabs.nth(1).get_attribute("class") or "")
        wait_for_terminal(v2_sid, "report.md", "Input received")
        verify_tabs.nth(0).click()
        assert "active" in (verify_tabs.nth(0).get_attribute("class") or "")

        assert "slot-active" in v1_slot.get_attribute("class").split()
        wait_for_terminal(v1_sid, "ZERO_CLEAR_MARKER_E2E")

        with httpx.Client(base_url=live_workbench.base_url) as client:
            tabs = {s["session_id"]: s for s in client.get("/api/sessions").json()}
            assert tabs[v1_sid]["output_dir"] != tabs[v2_sid]["output_dir"]
            for sid, project in ((v1_sid, "alpha-app"), (v2_sid, "beta-lib")):
                log = Path(tabs[sid]["terminal_log_path"])
                assert log.parent == Path(tabs[sid]["output_dir"])
                content = log.read_text(encoding="utf-8")
                assert f"Offline Agent | {project}" in content
                assert str(log.parent / "report.md") in content and "Input received" in content
                assert ("ZERO_CLEAR_MARKER_E2E" in content) == (sid == v1_sid)

        # 6. Background Verify Tab #2 enters `waiting` via Hook -> both Tab dot and Sidebar Card dot turn amber (`dot-waiting`)
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            hook_resp = client.post(
                f"/api/sessions/{v2_sid}/hook",
                json={"hook_event_name": "PermissionRequest", "tool_name": "Bash"},
            )
            assert hook_resp.status_code == 200

        page.wait_for_selector(
            f'#terminal-tabs .term-tab[data-session-id="{v2_sid}"] .status-dot.dot-waiting',
            timeout=5_000,
        )
        page.wait_for_selector(
            f'.spec-card[data-slug="{live_workbench.spec_slug}"] .status-dot.dot-waiting',
            timeout=5_000,
        )
        page.screenshot(path=str(live_workbench.screenshots_dir / "03-waiting-badge.png"))

        # 7. Close Verify Tab #1 via × -> disappears, switches back to main "开发" tab, main unaffected
        page.click(f'#terminal-tabs .term-tab[data-session-id="{v1_sid}"] .term-tab-close')
        page.get_by_role("button", name="确认结束", exact=True).click()
        page.wait_for_selector(
            f'#terminal-tabs .term-tab[data-session-id="{v1_sid}"]',
            state="detached",
            timeout=5_000,
        )
        assert "active" in (main_tab.get_attribute("class") or "")
        expect(verify_tabs).to_have_count(1)

        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            spec_now = client.get(f"/api/specs/{live_workbench.spec_slug}").json()
            sids_now = [s["session_id"] for s in spec_now["sessions"]]
            assert v1_sid not in sids_now
            assert v2_sid in sids_now
            assert spec_now["session"]["session_id"] == original_sid

        page.screenshot(path=str(live_workbench.screenshots_dir / "04-after-close.png"))
        verify_tabs.first.click()
        locate = page.locator("#locate-session")
        expect(locate).to_be_hidden()
        httpx.post(f"{live_workbench.base_url}/api/sessions/{original_sid}/hook",
                   json={"hook_event_name": "PermissionRequest", "tool_name": "Bash"}).raise_for_status()
        expect(locate).to_be_visible()
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        page.screenshot(path=live_workbench.screenshots_dir / "05-main-permission.png")
        locate.click()
        expect(page.locator(".slot-active textarea")).to_be_focused()
        assert page.evaluate("state.activeSessionId") == original_sid
        expect(locate).to_be_hidden()
        assert not writes


def test_versions_home_and_local_assets(live_workbench, browser):
    hub = live_workbench
    health = httpx.get(hub.base_url + "/api/health").raise_for_status().json()
    assert health["ok"] and Path(health["data_dir"]) == hub.data_dir
    mismatch = hub.output_dir / "mismatch"
    mismatch.mkdir()
    (mismatch / "pyproject.toml").write_text('[project]\nname="spec-hub"\nversion="0.0.1"\n')
    for cwd, expected in ((None, health["version"]), (hub.unrelated_root, None), (mismatch, "0.0.1")):
        version = cli(hub, "version", cwd=cwd)
        assert version == {"tool_version": health["version"], "release_date": health["release_date"],
                           "repo_version": expected}
        assert cli(hub, "--version", raw=True, cwd=cwd) == "spechub " + health["version"]
    with workbench_page(hub, browser) as page:
        assert page.inner_text("#app-version") == health["version_display"]
        assert health["release_date"] in page.title()
        assets = page.evaluate("performance.getEntriesByType('resource').map(e => e.name)")
        assert any("/static/app.js" in url for url in assets)
        assert all(url.startswith(hub.base_url + "/") for url in assets)


def test_chat_and_enhance_leave_main_untouched(probe_workbench, browser):
    hub = probe_workbench
    url = f"/api/specs/{hub.spec_slug}"
    with httpx.Client(base_url=hub.base_url) as client, workbench_page(hub, browser) as page:
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        page.click("#btn-toggle-agent")
        page.locator('.term-tab[data-tab-kind="main"]').wait_for()
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen")
        session = client.get(url).json()["session"]
        main = session["session_id"]
        binding = session["claude_session_id"]
        assert binding
        client.post(f"/api/sessions/{main}/hook", json={
            "hook_event_name": "UserPromptSubmit", "session_id": binding,
        }).raise_for_status()
        state = client.get(url + "/workflow").json()
        sides = []
        for _ in range(2):
            with page.expect_response("**/chat-sessions") as res:
                page.click("#btn-open-chat")
            chat = res.value.json()["session"]
            sides.append(chat)
            tab = page.locator(f'.term-tab[data-tab-kind="chat"][data-session-id="{chat["session_id"]}"]')
            expect(tab).to_have_attribute("aria-selected", "true")
            extra = client.post(url + "/enhance-session", json={}).raise_for_status().json()
            assert "spechub catalog" in extra["prompt"]
            sides.append(extra["session"])
        assert len({main, *(s["session_id"] for s in sides)}) == 5
        bindings = {binding, *(s["claude_session_id"] for s in sides)}
        assert len(bindings) == 5 and all(bindings)
        for s in sides:
            assert s["mode"] == "chat"
            client.post(f"/api/sessions/{s['session_id']}/hook", json={
                "hook_event_name": "Stop", "session_id": s["claude_session_id"],
                "last_assistant_message": "[TASK:passed]",
            }).raise_for_status()
        after = client.get(url).json()
        assert after["session"]["session_id"] == main
        assert after["claude_session_id"] == binding
        assert client.get(url + "/workflow").json() == state
