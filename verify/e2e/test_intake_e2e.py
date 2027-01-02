import httpx
from playwright.sync_api import expect

from workbench_checks import workbench_page


def test_intake_pool_and_daemon(probe_workbench, browser):
    hub = probe_workbench
    with workbench_page(hub, browser) as page:
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        page.locator("#spec-workspace").wait_for()
        from chain_checks import calls, hook, inputs, log, plugin, wait_for, workflow
        from workbench_checks import cli

        titles = {"E2E-1": "E2E 接单池待办", "E2E-2": "E2E 同项目并行草稿A", "E2E-3": "E2E 同项目并行草稿B"}
        items = [{"external_id": key, "project": "alpha-app", "title": title, "priority": 5 - i}
                 for i, (key, title) in enumerate(titles.items())]
        root = plugin(hub, {"intake_pull": "ok", "after_intake_claimed": "ok"}, items=items)
        cli(hub, "plugin", "install", root)

        # Pull via API first to verify queued UI rendering & dismiss before enabling Daemon
        with httpx.Client(base_url=hub.base_url, timeout=10.0) as client:
            pull_resp = client.post("/api/intake/pull", json={})
            assert pull_resp.status_code == 200

        page.click("#btn-intake-pool")
        page.locator("#intake-popover").wait_for(state="visible", timeout=5_000)
        assert page.locator("#spec-workspace").is_visible()
        assert page.locator("#btn-intake-pull").count() == 0
        pending_row = page.locator('#intake-order-list .intake-row[data-status="queued"]').first
        pending_row.wait_for(state="visible", timeout=6_000)
        assert "E2E 接单池待办" in pending_row.inner_text()
        assert "待接单" in pending_row.inner_text()
        page.screenshot(path=str(hub.screenshots_dir / "06-intake-pool.png"))

        # Dismiss E2E-1 inside popover
        pending_row.locator(".intake-dismiss-btn").click()
        # A different order changes while the user is reading the confirmation.
        def update_neighbor(route):
            payload = route.fetch().json()
            next_order = next(o for o in payload["orders"] if o["external_id"] == "E2E-2")
            next_order["title"] = "另一条单据已更新"
            route.fulfill(json=payload)

        def refresh_orders():
            with page.expect_response("**/api/intake/orders"):
                page.evaluate("""async () => {
                    const version = new URL(document.querySelector('script[type="module"]').src).search
                    const {loadIntakeOrders} = await import('/static/features/intake.js' + version)
                    await loadIntakeOrders()
                }""")

        page.route("**/api/intake/orders", update_neighbor)
        try:
            refresh_orders()
            expect(page.locator("#intake-order-list")).to_contain_text("另一条单据已更新")
        finally:
            page.unroute("**/api/intake/orders", update_neighbor)
        refresh_orders()
        expect(page.locator("#intake-order-list")).to_contain_text(titles["E2E-2"])
        expect(page.locator("#btn-cancel-gate")).to_be_focused()
        page.keyboard.press("Escape")
        page.screenshot(path=hub.screenshots_dir / "dismiss-escape.png")
        assert pending_row.is_visible()
        assert not page.locator("#gate-modal").is_visible()
        expect(pending_row.locator(".intake-dismiss-btn")).to_be_focused()
        pending_row.locator(".intake-dismiss-btn").click()
        page.click("#btn-cancel-gate")
        assert pending_row.is_visible()
        pending_row.locator(".intake-dismiss-btn").click()
        page.click("#btn-force-gate")
        page.wait_for_function(
            "() => !document.getElementById('intake-order-list').innerText.includes('E2E 接单池待办')",
            timeout=5_000,
        )

        # Click "启动" -> live Daemon immediately wakes up and claims BOTH same-project queued orders (E2E-2 & E2E-3)
        page.click("#btn-intake-toggle-daemon")
        page.wait_for_function(
            "() => (document.getElementById('btn-intake-toggle-daemon')?.innerText || '').trim() === '停止'",
            timeout=5_000,
        )
        with httpx.Client(base_url=hub.base_url, timeout=10.0) as client:
            # The daemon binds the slug before launching the terminal.
            def launched():
                return [r for r in calls(root) if r["event"] == "after_intake_claimed"]

            wait_for(lambda: len(launched()) >= 2, timeout=12)
            orders = client.get("/api/intake/orders").raise_for_status().json()["orders"]
            by_ext = {o["external_id"]: o for o in orders}
            assert len(orders) == 3 and set(by_ext) == set(titles)
            assert by_ext["E2E-1"]["status"] == "dismissed" and not by_ext["E2E-1"]["spec_slug"]
            sessions = {}
            for key in ("E2E-2", "E2E-3"):
                order = by_ext[key]
                slug = order["spec_slug"]
                assert order["status"] == "claimed" and slug
                draft = client.get(f"/api/specs/{slug}").raise_for_status().json()
                assert draft["status"] == "draft" and draft["title"] == titles[key]
                assert draft["ext_data"]["intake_order_id"] == order["id"]
                session = draft["session"]
                assert session["spec_slug"] == slug and session["status"] != "exited"
                sid = session["session_id"]
                sessions[key] = sid
                hook(hub, client, sid, "SessionStart").raise_for_status()
                wait_for(lambda: any(draft["file_path"] in line and titles[key] in line
                                     for line in inputs(hub, sid)))
                state = workflow(hub, client, slug)
                assert (state["wf"], state["task"]) == ("S1", "exec")
                log(hub, order=key, order_id=order["id"], slug=slug, sid=sid, code=draft["code"])
            e2e2_slug = by_ext["E2E-2"]["spec_slug"]
            e2e3_slug = by_ext["E2E-3"]["spec_slug"]
            assert e2e2_slug != e2e3_slug and len(set(sessions.values())) == 2

            # Archiving the claimed Spec one-way syncs the intake order to `done` ("已完成")
            arch = client.post(f"/api/specs/{e2e2_slug}/archive", json={"no_hooks": True})
            assert arch.status_code == 200

        # Refresh popover & verify E2E-2 shows "已完成", stop Daemon, then click claimed row to jump
        page.click("#btn-intake-toggle-daemon")
        page.wait_for_function(
            "() => (document.getElementById('btn-intake-toggle-daemon')?.innerText || '').trim() === '启动'",
            timeout=5_000,
        )
        done_row = page.locator(f'#intake-order-list .intake-row[data-spec-slug="{e2e2_slug}"][data-status="done"]')
        done_row.wait_for(state="visible", timeout=5_000)
        assert "已完成" in done_row.inner_text()

        claimed_row = page.locator(
            f'#intake-order-list .intake-row[data-spec-slug="{e2e3_slug}"]'
        )
        claimed_row.wait_for(state="visible", timeout=5_000)
        assert "已接单" in claimed_row.inner_text()
        # A pending sidebar request must not delay or steal workspace selection.
        pending = []
        page.route("**/api/specs?*", lambda route: pending.append(route), times=1)
        with page.expect_request("**/api/specs?*"):
            claimed_row.click()
        page.wait_for_function(
            "([slug, sid]) => state.selectedSpec?.slug === slug && state.activeSessionId === sid",
            arg=[e2e3_slug, sessions["E2E-3"]],
        )
        page.locator(".xterm-slot.slot-active .xterm-screen").wait_for(state="visible")
        log(hub, jump=page.evaluate("() => ({slug: state.selectedSpec.slug, sid: state.activeSessionId})"))
        page.screenshot(path=str(hub.screenshots_dir / "intake-jump.png"))
        page.click(f'.spec-card[data-slug="{hub.spec_slug}"]')
        page.wait_for_function("s => state.selectedSpec?.slug === s", arg=hub.spec_slug)
        with page.expect_response("**/api/specs?*"):
            pending.pop().continue_()
        page.wait_for_load_state("networkidle")
        assert page.evaluate("state.selectedSlug") == hub.spec_slug
        assert sorted((r["changes"]["external_id"], r["changes"]["order_id"], r["spec"]["slug"])
                      for r in launched()) == [
            (key, by_ext[key]["id"], by_ext[key]["spec_slug"]) for key in ("E2E-2", "E2E-3")
        ]
        for sid in sessions.values():
            assert len([line for line in inputs(hub, sid) if line.strip()]) == 1
        page.locator("#intake-popover").wait_for(state="hidden", timeout=5_000)
        assert page.locator("#spec-workspace").is_visible()


def test_intake_order_chain(probe_workbench, browser):
    from chain_checks import calls, hook, inputs, plugin, wait_for, workflow
    from workbench_checks import cli

    hub = probe_workbench
    items = [{"external_id": key, "project": "alpha-app", "title": key} for key in ("ignore", "take")]
    root = plugin(hub, {"intake_pull": "ok", "after_intake_claimed": "ok"}, items=items)
    cli(hub, "plugin", "install", root)
    cli(hub, "intake", "pull", "--plugin", "observe")
    cli(hub, "new", "legacy", "--project", "alpha-app", "--title", "历史定稿")
    cli(hub, "status", "legacy", "saved")
    with httpx.Client(base_url=hub.base_url) as client, workbench_page(hub, browser) as page:
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        page.locator("#spec-workspace").wait_for(state="visible")
        orders = client.post("/api/intake/pull", json={}).raise_for_status().json()["orders"]
        assert len(orders) == 2
        assert [x["cursor"] for x in calls(root)] == ["", "page-1"]
        page.click("#btn-intake-pool")
        page.locator("#intake-popover").wait_for(state="visible")
        assert page.locator("#spec-workspace").is_visible()
        page.locator(".intake-row", has_text="ignore").locator(".intake-dismiss-btn").click()
        page.click("#btn-force-gate")
        page.locator(".intake-row", has_text="ignore").wait_for(state="hidden")
        page.click("#btn-intake-toggle-daemon")
        wait_for(lambda: any(x["event"] == "after_intake_claimed" for x in calls(root)))
        page.locator("#btn-intake-toggle-daemon", has_text="停止").click()
        page.locator("#btn-intake-toggle-daemon", has_text="启动").wait_for()
        rows = cli(hub, "intake", "list", "--project", "alpha-app", "--status", "claimed")
        assert len(rows) == 1 and rows[0]["external_id"] == "take"
        slug = rows[0]["spec_slug"]
        url = "/api/specs/" + slug
        draft = client.get(url).raise_for_status().json()
        assert draft["status"] == "draft" and draft["ext_data"]["intake_order_id"] == rows[0]["id"]
        page.locator(f'.group-draft + .group-list [data-slug="{slug}"]').wait_for()
        active = page.locator(".group-in_progress + .group-list")
        assert "待开工" in active.locator('[data-slug="legacy"]').inner_text()
        assert "待开工" not in active.locator(f'[data-slug="{hub.spec_slug}"]').inner_text()
        assert not client.get("/api/specs/legacy").json()["session"]
        assert not any(e["event_type"] == "PhaseDispatched" for e in workflow(hub, client, "legacy")["events"])
        assert draft["ext_data"]["intake_plugin"] == "observe" and draft["ext_data"]["intake_external_id"] == "take"
        sid = draft["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        assert workflow(hub, client, slug)["wf"] == "S1"
        client.post(url + "/archive", json={}).raise_for_status()
        assert workflow(hub, client, slug)["status"] == "archived"
        page.locator(f'.intake-row[data-spec-slug="{slug}"][data-status="done"]').click()
        page.wait_for_function("(slug) => state.selectedSpec?.slug === slug", arg=slug)
        cli(hub, "intake", "pull")
        assert cli(hub, "intake", "list", "--status", "done")[0]["spec_slug"] == slug
        assert cli(hub, "intake", "list", "--status", "dismissed")[0]["external_id"] == "ignore"
        assert len(cli(hub, "intake", "list")) == 2
        recorded = calls(root)
        events = [x["event"] for x in recorded]
        assert events.count("after_intake_claimed") == 1 and events.count("intake_pull") == 4
        claimed = recorded[events.index("after_intake_claimed")]
        assert claimed["spec"]["slug"] == slug
        assert claimed["changes"] == {"order_id": rows[0]["id"], "external_id": "take"}
        assert sum("spechub catalog" in line for line in inputs(hub, sid)) == 1
        assert not any("review prompt coding" in line for line in inputs(hub, sid))


def test_claim_failure_cross_project_and_stop(probe_workbench):
    from chain_checks import calls, plugin, wait_for
    from workbench_checks import cli

    hub = probe_workbench
    items = [{"external_id": title, "project": project, "title": title}
             for title, project in [("reject-me", "alpha-app"), ("other", "unrelated-proj")]]
    root = plugin(hub, {"intake_pull": "ok", "after_intake_claimed": "ok"}, items=items)
    blocker = plugin(hub, {"before_save": "block"}, name="deny")
    cli(hub, "plugin", "install", root)
    cli(hub, "plugin", "install", blocker, "--projects", "alpha-app")
    with httpx.Client(base_url=hub.base_url) as client:
        client.post("/api/intake/daemon", json={"enabled": True}).raise_for_status()
        def both_processed():
            orders = client.get("/api/intake/orders").raise_for_status().json()["orders"]
            return {o["external_id"]: o["status"] for o in orders} == {"reject-me": "error", "other": "claimed"}

        wait_for(both_processed)
        wait_for(lambda: any(x["event"] == "after_intake_claimed" for x in calls(root)))
        client.post("/api/intake/daemon", json={"enabled": False}).raise_for_status()
        failed = cli(hub, "intake", "list", "--status", "error", "--project", "alpha-app")
        assert len(failed) == 1 and "synthetic failure" in failed[0]["reason"]
        other = cli(hub, "intake", "list", "--project", "unrelated-proj")
        assert len(other) == 1 and other[0]["status"] == "claimed"
        plugin(hub, {"intake_pull": "ok"}, items=[dict(items[1], external_id="later")])
        cli(hub, "intake", "pull")
        assert [x["external_id"] for x in cli(hub, "intake", "list", "--status", "queued")] == ["later"]
        assert len(calls(blocker)) == 1


def test_same_external_order_from_two_sources(live_workbench):
    from chain_checks import plugin
    from workbench_checks import cli

    hub = live_workbench
    items = [{"external_id": "shared", "project": "alpha-app", "title": "one"}]
    for source in ("source-a", "source-b"):
        cli(hub, "plugin", "install", plugin(hub, {"intake_pull": "ok"}, items=items, name=source))
    for _ in range(2):
        cli(hub, "intake", "pull")
    orders = cli(hub, "intake", "list", "--status", "queued")
    assert len(orders) == 2
    assert {(o["plugin_name"], o["external_id"]) for o in orders} == {
        ("source-a", "shared"), ("source-b", "shared"),
    }
