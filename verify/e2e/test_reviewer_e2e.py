from pathlib import Path

import httpx

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from workbench_checks import cli, workbench_page


def test_reviewer_assets_and_live_refresh(reviewer_workbench, browser):
    live_workbench = reviewer_workbench
    with workbench_page(live_workbench, browser) as page:
        # 9b. Bottom-left Reviewer Persona icon opens split workspace (right: assets, left: spec-hub session),
        #     supports switching assets and live-refreshing when a preference file changes on disk
        pref_file = live_workbench.data_dir / "preferences" / "pref-e2e-demo.md"
        pref_file.parent.mkdir(parents=True, exist_ok=True)
        pref_file.write_text(
            "---\nid: pref-e2e-demo\ntitle: E2E 偏好演示\nscope: spec, coding, lesson\n---\n\n"
            "## 规范\n- **初始红线**：E2E_PREF_V1。\n",
            encoding="utf-8",
        )
        page.click("#btn-reviewer-profile")
        page.locator("#reviewer-asset-select").wait_for(state="visible", timeout=5_000)
        page.locator('#terminal-tabs .term-tab[data-tab-kind="reviewer"]').wait_for(
            state="visible", timeout=10_000
        )
        assert "Reviewer 人设" in (page.locator("#ws-code").inner_text() or "")
        assert page.locator("#reviewer-asset-select option").count() >= 2
        # Select our seeded preference asset & verify rendered preview
        page.select_option("#reviewer-asset-select", "pref-e2e-demo")
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('E2E_PREF_V1')",
            timeout=5_000,
        )
        # Switch to a built-in prompt asset & verify preview updates
        page.select_option("#reviewer-asset-select", "prompt:review_spec")
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('[TASK:passed]')",
            timeout=5_000,
        )
        # Switch back to preference, mutate it on disk, trigger Stop idle sync -> preview live-refreshes
        page.select_option("#reviewer-asset-select", "pref-e2e-demo")
        pref_file.write_text(
            "---\nid: pref-e2e-demo\ntitle: E2E 偏好演示\nscope: spec, coding, lesson\n---\n\n"
            "## 规范\n- **更新红线**：E2E_PREF_V2_LIVE。\n",
            encoding="utf-8",
        )
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            session = client.get("/api/reviewer/profile").raise_for_status().json()["session"]
            assert Path(session["cwd"]) == live_workbench.output_dir / "reviewer-repo"
            rev_sid = session["session_id"]
            client.post(f"/api/sessions/{rev_sid}/hook", json={"hook_event_name": "Stop"}).raise_for_status()
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('E2E_PREF_V2_LIVE')",
            timeout=6_000,
        )
        page.screenshot(path=str(live_workbench.screenshots_dir / "05-reviewer-profile.png"))
        assert not page.locator("#btn-open-dir").is_visible()
        page.click("#btn-stop-session")
        page.click("#btn-cancel-gate")
        assert page.request.get(live_workbench.base_url + "/api/reviewer/profile").json()["session"]["session_id"] == rev_sid
        page.click("#btn-stop-session")
        page.click("#btn-force-gate")
        page.locator("#btn-start-session").wait_for()
        # Clicking a Spec card seamlessly switches back to regular workspace
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.locator("#reviewer-asset-select").wait_for(state="hidden", timeout=5_000)


def test_preference_scope_and_overlays(live_workbench):
    hub = live_workbench
    prefs = hub.data_dir / "preferences"
    for folder, title, scope in (
        (prefs, "GlobalOnly", "spec, coding, lesson"),
        (prefs / "alpha-app", "AlphaOnly", "coding, lesson"),
    ):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "pref-overlay.md").write_text(
            f"---\nid: pref-overlay\ntitle: {title}\nscope: {scope}\n---\n\n## 规范\n- {title}\n",
            encoding="utf-8",
        )
    for project, expected in (("alpha-app", "AlphaOnly"), ("unrelated-proj", "GlobalOnly")):
        rows = cli(hub, "pref", "list", "--project", project, "--scope", "coding")
        assert [p["title"] for p in rows] == [expected]
    assert cli(hub, "pref", "list", "--project", "alpha-app", "--scope", "spec") == []
    cli(hub, "new", "outside", "--project", "unrelated-proj")
    def context(slug):
        return cli(hub, "pref", "context", slug, "--scope", "coding")["context"]

    before = context(hub.spec_slug)
    outside = context("outside")
    with (prefs / "alpha-app" / "pref-overlay.md").open("a", encoding="utf-8") as file:
        file.write("\n## 适用边界\n- 仅修改正文，不改首条摘要。\n")
    after = context(hub.spec_slug)
    assert before.splitlines()[0] != after.splitlines()[0]
    assert before.splitlines()[1:] == after.splitlines()[1:]
    assert context("outside") == outside
    lesson = SpecService(resolve_paths(hub.data_dir)).lessons.create(
        project_name="alpha-app", title="隔离偏好", source_spec_slug=hub.spec_slug,
        status="draft", redlines="限定作用域", pitfalls="跨项目泄漏",
    )
    for domain, slug, label, args in (
        ("spec", "outside", "GlobalOnly", ()),
        ("coding", hub.spec_slug, "AlphaOnly", ("--phase", "P1")),
        ("lesson", lesson["slug"], "AlphaOnly", ()),
    ):
        prompt = cli(hub, "review", "prompt", domain, slug, *args)["prompt"]
        assert label in prompt and ("GlobalOnly" in prompt) != ("AlphaOnly" in prompt)


def test_reviewer_collects_pending_across_projects(reviewer_workbench, browser):
    from playwright.sync_api import expect

    hub = reviewer_workbench
    cli(hub, "new", "outside", "--project", "unrelated-proj")
    with workbench_page(hub, browser) as page:
        page.click("#btn-reviewer-profile")
        button = page.locator(".topbar-right #review-decisions")
        expect(button).to_have_text("偏好建议 · 0")
        for slug in (hub.spec_slug, "outside"):
            cli(hub, "pref", "suggest", slug, "--scope", "spec", "--topic", "保留范围",
                "--evidence", "核对反馈", "--previous", "仅摘要", "--rule", "保留场景", "--exception", "临时")
        expect(button).to_have_text("偏好建议 · 2", timeout=12000)
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        page.wait_for_function("() => state.selectedSpec?.suggestion_ids?.length === 1")
        expect(page.get_by_text("查看偏好建议")).to_have_count(0)
        expect(button).to_be_hidden()
        page.click("#btn-reviewer-profile")
        button.click()
        rows = page.locator("#suggestion-list section")
        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text("unrelated-proj")
        expect(rows.last).to_contain_text("alpha-app")
        rows.first.get_by_text("稍后处理").click()
        expect(rows.first).to_contain_text("已暂缓")
        expect(page.locator("#decisions-pending")).to_have_text("待处理 · 2")
        rows.last.get_by_text("拒绝", exact=True).click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("已暂缓")
        page.click("#preference-decisions .icon-btn")
        expect(button).to_have_text("偏好建议 · 1", timeout=12000)
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        expect(button).to_be_hidden()
        expect(page.get_by_text("查看偏好建议")).to_have_count(0)
        page.click("#btn-reviewer-profile")
        button.click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("已暂缓")
        page.click("#decisions-history")
        expect(rows.first).to_contain_text("已拒绝")


def test_preference_decisions(reviewer_workbench, browser):
    import sqlite3
    from playwright.sync_api import expect

    hub = reviewer_workbench
    cli(hub, "new", "outside", "--project", "unrelated-proj")
    evidence = "两次整理时删除用户确认的场景"
    rule = "压缩背景，保留已确认的各场景和结果"
    args = ("pref", "suggest", hub.spec_slug, "--scope", "spec", "--topic", "保留场景",
            "--evidence", evidence, "--previous", "仅保留摘要", "--rule", rule,
            "--exception", "临时会议摘要")
    first = cli(hub, *args)
    assert first["state"] == "pending" and cli(hub, *args) == first
    with workbench_page(hub, browser) as page, httpx.Client(base_url=hub.base_url) as client:
        page.click("#btn-reviewer-profile")
        page.click("#review-decisions")
        panel = page.locator("#preference-decisions")
        expect(panel).to_contain_text(evidence)
        page.get_by_role("button", name="稍后处理").click()
        expect(panel).to_contain_text("已暂缓")
        page.click("#preference-decisions .icon-btn")
        page.click("#review-decisions")
        page.select_option("#suggestion-list select", "global")
        # Faults in a second window must produce exactly the expected HTTP errors.
        failure = browser.new_page()
        statuses, errors, console = [], [], []
        failure.on("response", lambda r: statuses.append((r.url, r.status)) if r.status >= 400 else None)
        failure.on("pageerror", lambda exc: errors.append(str(exc)))
        failure.on("console", lambda m: console.append(m.text) if m.type == "error" else None)
        try:
            failure.goto(hub.base_url)
            failure.click("#btn-reviewer-profile")
            failure.click("#review-decisions")
            failure.select_option("#suggestion-list select", "global")
            changed = hub.data_dir / "preferences" / "pref-fresh.md"
            changed.parent.mkdir(parents=True, exist_ok=True)
            changed.write_text("---\nid: fresh\ntitle: Fresh\nscope: spec\n---\n保留技术约束", encoding="utf-8")
            failure.get_by_role("button", name="确认采用").click()
            expect(failure.locator("#preference-decisions")).to_contain_text("原偏好已变化")
            failure.click("#reload-decisions")
            expect(failure.locator("#preference-decisions")).to_contain_text("已暂缓")
            failure.select_option("#suggestion-list select", "global")
            with sqlite3.connect(hub.data_dir / "spec_hub.db") as db:
                db.execute("""CREATE TRIGGER reject_update BEFORE UPDATE ON preference_suggestions
                              BEGIN SELECT RAISE(ABORT, 'locked'); END""")
            failure.get_by_role("button", name="确认采用").click()
            expect(failure.locator("#preference-decisions")).to_contain_text("更新失败")
            assert rule not in cli(hub, "pref", "context", "outside", "--scope", "spec")["context"]
            with sqlite3.connect(hub.data_dir / "spec_hub.db") as db:
                db.execute("DROP TRIGGER reject_update")
            url = hub.base_url + "/api/reviewer/decisions"
            assert statuses == [(url, 409), (url, 503)] and not errors
            assert len(console) == 2 and "409" in console[0] and "503" in console[1]
        finally:
            failure.close()
        with page.expect_response("**/api/reviewer/decisions"):
            page.click("#reload-decisions")
        page.select_option("#suggestion-list select", "global")
        panel.get_by_text("核对当前工程偏好原文").click()
        panel.get_by_text("Fresh · global").click()
        expect(panel.get_by_text("保留技术约束")).to_be_visible()
        panel.get_by_label("不适用的反例").fill("仅摘要时")
        page.get_by_role("button", name="确认采用").click()
        expect(panel).to_contain_text("没有待处理建议")
        page.click("#decisions-history")
        expect(panel).to_contain_text("已生效")
        import json
        from chain_checks import hook, wait_for

        sid = client.post("/api/specs/outside/session", json={}).raise_for_status().json()["session_id"]
        probe = hub.data_dir / (sid + ".probe")
        wait_for(probe.exists)
        args_sent = json.loads(probe.read_text(encoding="utf-8-sig"))["args"]
        assert any(rule in arg for arg in args_sent) and all(evidence not in arg for arg in args_sent)
        for entry in ("chat-sessions", "enhance-session"):
            side = client.post("/api/specs/outside/" + entry, json={}).raise_for_status().json()["session"]
            record = hub.data_dir / (side["session_id"] + ".probe")
            wait_for(record.exists)
            side_args = json.loads(record.read_text(encoding="utf-8-sig"))["args"]
            assert any(rule in arg and "--scope spec" in arg for arg in side_args)
        current = client.get("/api/specs/outside").raise_for_status().json()["applied_defaults"]
        assert any("全局" in line and rule in line for line in current)
        global_prompt = cli(hub, "review", "prompt", "spec", "outside")["prompt"]
        assert "仅摘要时" in global_prompt and "临时会议摘要" not in global_prompt
        assert rule in global_prompt and evidence not in global_prompt and "alpha-app" not in global_prompt
        assert rule not in cli(hub, "pref", "context", "outside", "--scope", "coding")["context"]
        page.screenshot(path=hub.screenshots_dir / "accepted.png")
        page.select_option("#suggestion-list select", "local")
        page.fill("#suggestion-list textarea", "逐项保留场景")
        page.get_by_role("button", name="确认修订").click()
        expect(panel).to_contain_text("逐项保留场景")
        assert rule not in cli(hub, "review", "prompt", "spec", "outside")["prompt"]
        response = hook(hub, client, sid, "UserPromptSubmit", prompt="简单整理一下").raise_for_status()
        context = response.json()["hook_output"]["hookSpecificOutput"]["additionalContext"]
        assert rule not in context and "逐项保留场景" not in context and "不再适用" in context
        here = cli(hub, "pref", "context", hub.spec_slug, "--scope", "spec")["context"]
        assert "逐项保留场景" in here and rule not in here
        page.get_by_role("button", name="撤销采用").click()
        expect(panel).to_contain_text("已撤销")
        revoked = cli(hub, "pref", "context", hub.spec_slug, "--scope", "spec")["context"]
        assert "逐项保留场景" not in revoked and "勿沿用旧会话" in revoked
        assert cli(hub, *args)["state"] == "revoked"
        page.click("#preference-decisions .icon-btn")
        cli(hub, *args, "--evidence", "新一次明确纠偏")
        page.click("#review-decisions")
        page.get_by_role("button", name="拒绝", exact=True).click()
        expect(panel).to_contain_text("没有待处理建议")
        page.click("#decisions-history")
        expect(panel).to_contain_text("已拒绝")
        assert cli(hub, *args, "--evidence", "新一次明确纠偏")["state"] == "rejected"
        assert not client.get("/api/specs/" + hub.spec_slug).json()["suggestion_ids"]


def test_batch_decisions(reviewer_workbench, browser):
    """A rejected batch leaves even its first valid decision untouched."""
    from playwright.sync_api import expect

    hub = reviewer_workbench
    cli(hub, "new", "outside", "--project", "unrelated-proj")

    def suggest(topic, rule, *options):
        return cli(hub, "pref", "suggest", hub.spec_slug, "--scope", "spec", "--topic", topic,
                   "--previous", "原决定", "--rule", rule, "--exception", "临时讨论",
                   "--evidence", "两次改稿 " + topic, *options)["id"]

    first = suggest("整理", "保留所有结果")
    second = suggest("入口", "保留两个入口")
    conflict = suggest("交互", "合并入口", "--conflict", "合并会移除右键操作")
    skipped = suggest("布局", "紧凑布局")
    url = "/api/reviewer/decisions"
    with workbench_page(hub, browser) as page, httpx.Client(base_url=hub.base_url) as client:
        page.click("#btn-reviewer-profile")
        page.click("#review-decisions")
        panel = page.locator("#preference-decisions")
        expect(panel).to_contain_text("合并会移除右键操作")

        def section(topic):
            return panel.locator("section").filter(has=page.locator("summary", has_text=topic))

        expect(section("交互").get_by_role("checkbox")).to_have_count(0)
        snapshot = client.get(url).raise_for_status().json()
        batch = [{"id": first, "action": "accept", "local": False, "rule": "保留所有结果"},
                 {"id": conflict, "action": "accept", "local": True, "rule": "合并入口"}]
        refused = client.post(url, json={"version": snapshot["version"], "decisions": batch})
        assert refused.status_code == 422 and "逐条决定" in refused.text
        assert client.get(url).raise_for_status().json() == snapshot
        section("整理").get_by_role("checkbox").check()
        section("入口").get_by_role("checkbox").check()
        section("布局").get_by_role("checkbox").check()
        section("布局").locator("summary").first.click()
        accept = page.locator("#accept-selected")
        expect(accept).to_have_text("确认采用选中 2 项")
        section("整理").get_by_label("适用项目").select_option("global")
        section("整理").get_by_label("采用后的判断").fill("逐项保留触发条件和结果")
        section("整理").get_by_label("不适用的反例").fill("仅会前摘要")
        expect(section("入口")).to_contain_text("仅 alpha-app")
        expect(section("整理")).to_contain_text("所有项目将收到判断和反例")
        page.screenshot(path=hub.screenshots_dir / "batch-selection.png", full_page=True)
        with page.expect_response(lambda r: r.url.endswith(url) and r.request.method == "POST") as response:
            accept.click()
        assert response.value.status == 200
        expect(page.locator("#decisions-pending")).to_have_text("待处理 · 2")
        page.click("#decisions-history")
        expect(panel.get_by_text("已生效", exact=False)).to_have_count(2)
        panel.locator(".icon-btn").click()
        page.click("#review-decisions")
        expect(section("入口")).to_have_count(0)
        page.click("#decisions-history")
        expect(section("入口")).to_contain_text("已生效")
        items = {r["id"]: r for r in client.get(url).raise_for_status().json()["items"]}
        assert {k for k, v in items.items() if v["state"] == "pending"} == {conflict, skipped}
        assert not items[first]["local"] and items[second]["local"]
        assert items[first]["history"][0]["exception"] == "仅会前摘要"
        for slug in (hub.spec_slug, "outside"):
            context = cli(hub, "pref", "context", slug, "--scope", "spec")["context"]
            assert "逐项保留触发条件和结果" in context and "仅会前摘要" in context
            assert ("保留两个入口" in context) == (slug == hub.spec_slug)
            assert all(text not in context for text in ("合并入口", "紧凑布局", "保留所有结果"))
