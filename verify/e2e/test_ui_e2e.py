"""Real-browser (Playwright) E2E tests for Spec Hub Workbench multi-tab Verify UI."""

from __future__ import annotations

import httpx


def test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors(live_workbench, browser) -> None:
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()

    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    try:
        page.goto(live_workbench.base_url, wait_until="networkidle")

        # 1. Sidebar renders seeded spec card & FTS5 search works
        card = page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]')
        card.wait_for(state="visible", timeout=10_000)

        page.fill("#search-input", "多页签")
        page.wait_for_timeout(350)
        assert card.is_visible()
        page.fill("#search-input", "")
        page.wait_for_timeout(350)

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

        # Toggle Doc Raw & back to Rendered
        page.click("#btn-doc-raw")
        assert not page.locator("#doc-raw").is_hidden()
        page.click("#btn-doc-rendered")
        assert not page.locator("#doc-rendered").is_hidden()

        # Open Agent pane -> starts real ConPTY main session in fixed "开发" tab
        page.click("#btn-toggle-agent")
        main_tab = page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]')
        main_tab.wait_for(state="visible", timeout=10_000)
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen", timeout=10_000)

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
        assert verify_tabs.count() == 2
        v1_sid = verify_tabs.nth(0).get_attribute("data-session-id")
        v2_sid = verify_tabs.nth(1).get_attribute("data-session-id")
        assert v1_sid and v2_sid
        # Auto-switched to first new Verify tab
        assert "active" in (verify_tabs.nth(0).get_attribute("class") or "")

        page.screenshot(path=str(live_workbench.screenshots_dir / "02-multi-tabs.png"))

        # 5. Zero-clear switching: type a marker in Verify Tab #1, switch away & back
        v1_slot = page.locator(f'.xterm-slot[data-session-id="{v1_sid}"]')
        v1_slot.wait_for(state="visible", timeout=5_000)
        page.wait_for_timeout(600)
        page.keyboard.type("echo ZERO_CLEAR_MARKER_E2E")
        page.keyboard.press("Enter")
        page.wait_for_function(
            """(sid) => {
                const entry = typeof state !== 'undefined' && state.termPool && state.termPool[sid];
                if (!entry) return false;
                const buf = entry.term.buffer.active;
                let text = '';
                for (let i = 0; i < buf.length; i++) {
                    const line = buf.getLine(i);
                    if (line) text += line.translateToString(true) + '\\n';
                }
                return text.includes('ZERO_CLEAR_MARKER_E2E');
            }""",
            arg=v1_sid,
            timeout=10_000,
        )

        # Switch to main "开发" tab, then Verify Tab #2, then back to Verify Tab #1
        main_tab.click()
        assert "active" in (main_tab.get_attribute("class") or "")
        verify_tabs.nth(1).click()
        assert "active" in (verify_tabs.nth(1).get_attribute("class") or "")
        verify_tabs.nth(0).click()
        assert "active" in (verify_tabs.nth(0).get_attribute("class") or "")

        # Verify xterm buffer still holds our marker without clearing
        still_present = page.evaluate(
            """(sid) => {
                const slot = document.querySelector(`.xterm-slot[data-session-id="${sid}"]`);
                const entry = typeof state !== 'undefined' && state.termPool && state.termPool[sid];
                if (!slot || !slot.classList.contains('slot-active') || !entry) return false;
                const buf = entry.term.buffer.active;
                let text = '';
                for (let i = 0; i < buf.length; i++) {
                    const line = buf.getLine(i);
                    if (line) text += line.translateToString(true) + '\\n';
                }
                return text.includes('ZERO_CLEAR_MARKER_E2E');
            }""",
            v1_sid,
        )
        assert still_present is True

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
        page.wait_for_selector(
            f'#terminal-tabs .term-tab[data-session-id="{v1_sid}"]',
            state="detached",
            timeout=5_000,
        )
        assert "active" in (main_tab.get_attribute("class") or "")
        assert verify_tabs.count() == 1

        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            spec_now = client.get(f"/api/specs/{live_workbench.spec_slug}").json()
            sids_now = [s["session_id"] for s in spec_now["sessions"]]
            assert v1_sid not in sids_now
            assert v2_sid in sids_now
            assert spec_now["session"] is not None

        page.screenshot(path=str(live_workbench.screenshots_dir / "04-after-close.png"))

        assert console_errors == [], f"Unexpected browser console errors: {console_errors}"
        assert page_errors == [], f"Unexpected uncaught page errors: {page_errors}"
    finally:
        context.close()
