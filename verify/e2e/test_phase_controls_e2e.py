"""Read-only phase progress and delivery feedback against the production workbench."""
import json
import os
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from chain_checks import inputs, wait_for, workflow
from workbench_checks import workbench_page
from test_appearance_e2e import measure
from workbench_sample.fixture import ASSETS, DETAIL, OUTPUT, TARGET


def test_recover_guarded_draft(probe_workbench, browser):
    from spec_hub.config import resolve_paths
    from spec_hub.core.workflow import WorkflowEvent
    from spec_hub.core.workflow_store import WorkflowStore
    from spec_hub.database import SQLiteStore

    hub = probe_workbench
    (hub.data_dir / "phase-ready").touch()
    slug = "guarded-draft"
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client:
        client.post("/api/specs", json={"slug": slug, "project": "alpha-app"}).raise_for_status()
        old = client.post(url + "/session", json={}).raise_for_status().json()
        client.post(url + "/status", json={"status": "in_progress"}).raise_for_status()
        # Seed the historical false Review in the isolated workbench database.
        store = WorkflowStore(SQLiteStore(resolve_paths(hub.data_dir)))
        store.dispatch(slug, WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}), status="in_progress")
        state, _ = store.dispatch(slug, WorkflowEvent("AgentTurnFinished", {
            "turn_id": "read-only", "mutated": True,
        }), status="in_progress")
        assert state.task == "review"
        with workbench_page(hub, browser) as page:
            page.click(f'[data-slug="{slug}"]')
            page.get_by_role("button", name="启动实施会话", exact=True).click()
            expect(page.locator("#btn-force-gate")).to_be_visible()
            assert not inputs(hub, old["session_id"])
            with page.expect_response("**/dispatch-phase") as response:
                page.click("#btn-force-gate")
            assert response.value.ok, response.value.text()
            new = response.value.json()["session"]
            assert new["claude_session_id"] != old["claude_session_id"]
            sid = new["session_id"]
            page.wait_for_function("sid => state.activeSessionId === sid", arg=sid)
            wait_for(lambda: inputs(hub, sid))
            assert len(inputs(hub, sid)) == 1 and "P1 阶段" in inputs(hub, sid)[0]
            assert not inputs(hub, old["session_id"])
            page.locator('[data-tab-kind="draft"]').click()
            page.wait_for_function("sid => state.activeSessionId === sid", arg=old["session_id"])
            assert workflow(hub, client, slug)["task"] == "exec"
            page.screenshot(path=hub.screenshots_dir / "draft-history.png")


@pytest.mark.parametrize("outcome", ["sent", "unknown", "switched"])
def test_dispatch_feedback(probe_workbench, browser, outcome):
    hub = probe_workbench
    (hub.data_dir / "phase-ready").touch()
    slug = hub.spec_slug
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client:
        client.post(url + "/status", json={"status": "saved"}).raise_for_status()
        client.post("/api/specs", json={"slug": "other", "project": "unrelated-proj",
                                       "title": "另一项", "no_hooks": True}).raise_for_status()
        with workbench_page(hub, browser) as page:
            page.click(f'[data-slug="{slug}"]')
            stage = page.locator("#btn-stage-action")
            expect(stage).to_have_text("开始执行 P1")
            nodes = page.locator(".step-node")
            assert nodes.evaluate_all("""items => items.length >= 2 && items.every(el =>
                el.tabIndex < 0 && !el.matches('button, [role="button"], [aria-pressed]') &&
                getComputedStyle(el).cursor !== 'pointer')""")
            page.click('[data-phase-id="P2"]')
            expect(stage).to_be_enabled()
            expect(stage).to_have_text("开始执行 P1")
            expect(page.locator(".step-node.current")).to_contain_text("当前 P1")
            client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()
            client.post(url + "/todos/P1/2", json={"checked": True}).raise_for_status()
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.locator(".step-node.current")).to_contain_text("当前 P2")
            assert not any(e["event_type"] == "PhaseDispatched" for e in workflow(hub, client, slug)["events"])
            page.click('[data-phase-id="P1"]')
            expect(stage).to_have_text("开始执行 P2")
            calls = []
            page.on("request", lambda r: calls.append(r.url) if r.url.endswith("/dispatch-phase") else None)
            page.evaluate("""mode => {
              const fetch = window.fetch
              window.fetch = async (path, opts) => {
                const result = await fetch(path, opts)
                if (path.endsWith('/dispatch-phase')) {
                  await new Promise(resolve => window.resumeDispatch = resolve)
                  if (mode !== 'sent') throw Error('lost response')
                }
                return result
              }
            }""", outcome)
            stage.evaluate("button => { button.click(); button.click() }")
            expect(stage).to_have_text("正在启动实施会话…")
            expect(stage).to_be_disabled()
            page.wait_for_function("!!window.resumeDispatch")
            if outcome == "switched":
                page.click('[data-slug="other"]')
                expect(page.locator("#ws-title")).to_have_text("另一项")
            with page.expect_response("**/api/specs?*"):
                page.evaluate("window.resumeDispatch()")
            banner = page.locator("#feedback-banner")
            if outcome == "switched":
                expect(banner).to_be_hidden()
                expect(page.locator("#ws-project")).to_have_text("unrelated-proj")
            else:
                expect(banner).to_have_text("已发送 P2" if outcome == "sent" else "请在主会话核实 P2 是否已收到")
                page.screenshot(path=hub.screenshots_dir / (outcome + ".png"))
                if outcome == "sent":
                    expect(stage).to_have_text("归档")
                    expect(stage).to_be_disabled()
                    expect(page.locator("#phases-stepper")).to_contain_text("P2 尚未通过阶段审查")
                    page.screenshot(path=hub.screenshots_dir / "archive-blocked.png")
                    page.get_by_role("button", name="查看结果").click()
                    page.click("#btn-force-consequences")
                    expect(page.locator("#btn-force-gate")).to_have_text("强制归档")
                    page.click("#btn-cancel-gate")
                    assert client.get(url).json()["status"] == "in_progress"
            events = workflow(hub, client, slug)["events"]
            assert sum(e["event_type"] == "PhaseDispatched" for e in events) == 1
            sid = client.get(url).json()["session"]["session_id"]
            wait_for(lambda: inputs(hub, sid))
            commands = inputs(hub, sid)
            assert len(calls) == len(commands) == 1 and "P2 阶段" in commands[0]
            (hub.output_dir / "dispatch.json").write_text(json.dumps(
                dict(outcome=outcome, requests=calls, commands=commands, events=[e["event_type"] for e in events]),
                ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("width,height", [(1440, 900), (1020, 660)])
def test_phase_layout(live_workbench, browser, width, height):
    hub = live_workbench
    with workbench_page(hub, browser) as page:
        page.set_viewport_size(dict(width=width, height=height))
        page.locator("#sidebar").evaluate("el => el.style.width = '268px'")
        assert page.evaluate("""() => {
            const footer = document.querySelector('.footer-right')
            return footer.scrollWidth <= footer.clientWidth && [...footer.querySelectorAll(':scope > button')].every(b => {
                const label = document.createRange()
                label.selectNodeContents(b.lastChild)
                return label.getClientRects().length === 1 && b.scrollWidth <= b.clientWidth
            })
        }""")
        page.screenshot(path=hub.screenshots_dir / "narrow-sidebar.png")
        page.locator("#sidebar").evaluate("el => el.style.width = ''")
        detail = dict(DETAIL)
        from urllib.parse import parse_qs, urlsplit

        def catalog(route):
            query = parse_qs(urlsplit(route.request.url).query).get("q", [""])[0]
            route.fulfill(json=[dict(a, snippet=a["title"] if query else "") for a in ASSETS if query in a["title"]])

        page.route("**/api/specs?*", catalog)
        page.route("**/api/specs/trip-3", lambda r: r.fulfill(json=detail))
        page.route_web_socket("**/ws/terminal/**", lambda socket: socket.send(OUTPUT))
        page.reload()
        page.fill("#search-input", "换乘提醒")
        expect(page.locator(".spec-card")).to_have_count(2)
        page.screenshot(path=hub.screenshots_dir / "search.png")
        page.click('[data-slug="trip-3"]')
        page.fill("#search-input", "")
        page.wait_for_selector(".xterm-screen")
        expect(page.locator(".spec-snippet")).to_have_count(0)
        page.locator(".spec-card.active").evaluate("el => el.scrollIntoView({block:'center'})")
        expect(page.locator("#locate-session")).to_be_hidden()  # No spec_slug in the sample.
        expect(page.locator("#ws-project")).to_have_text(TARGET["project"])
        expect(page.locator("#ws-title")).to_have_text(TARGET["title"])
        expect(page.locator(".step-node.current")).to_contain_text("当前 P2")
        expect(page.locator("#phases-stepper")).to_contain_text("第 2/2 轮审查")
        expect(page.locator("#phases-stepper")).to_contain_text(DETAIL["workflow"]["gate_reason"])
        archive = page.locator("#btn-stage-action")
        expect(archive).to_be_disabled()
        expect(archive).to_have_attribute("title", "暂不可归档：" + DETAIL["workflow"]["gate_reason"])
        expect(page.locator("#phases-stepper")).to_contain_text("暂不可归档")
        page.click("#btn-toggle-doc")
        for mode in ("light", "dark"):
            page.click("#btn-agent-settings")
            page.check(f'#appearance input[value="{mode}"]')
            page.keyboard.press("Escape")
            for key, field in [("Control+k", "#palette-input"), ("Control+n", "#create-idea")]:
                page.keyboard.press(key)
                expect(page.locator(field)).to_be_visible()
                page.keyboard.press("Escape")
            measure(page, hub.output_dir, mode, ["#ws-title", "#ws-project", "#ws-code", ".step-node.current",
                                                ".step-node", "#phases-stepper .feedback-banner", "#btn-stage-action"])
            grip = page.locator("#pane-resizer")
            box = grip.bounding_box()
            grip.hover()
            page.mouse.down()
            page.mouse.move(box["x"] - 40, box["y"] + 20)
            page.mouse.up()
            assert page.evaluate("Number(localStorage.getItem('spechub.splitRatio'))") < 50
            grip.dblclick()
            assert page.evaluate("localStorage.getItem('spechub.splitRatio')") == "50"
            for view, toggle in [("split", "#btn-toggle-doc"), ("terminal", "#btn-toggle-doc"),
                                 ("split", "#btn-toggle-agent"), ("doc", "#btn-toggle-agent")]:
                page.wait_for_selector(".view-" + view)
                assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
                for control in ["#btn-stage-action", "#btn-toggle-agent", "#btn-toggle-doc"]:
                    expect(page.locator(control)).to_be_in_viewport(ratio=1)
                if view != "doc":
                    expect(page.locator(".slot-active .xterm-screen")).to_be_in_viewport(ratio=1)
                page.screenshot(path=hub.screenshots_dir / f"{mode}-{view}.png")
                page.click(toggle)
            page.click("#btn-doc-diff")
            expect(page.locator("#btn-doc-diff")).to_have_text("修改+3−2")
            page.screenshot(path=hub.screenshots_dir / f"{mode}-diff.png")
            page.click("#btn-doc-rendered")
        page.click('[data-tab-id="chat-trip"]')
        expect(page.locator("#locate-session")).to_be_hidden()
        detail.update(workflow={"task": "passed", "wf": "P2"}, archive_job={"state": "paused", "error": "等待核对"})
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.locator("#btn-stage-action")).to_have_text("继续归档")
        expect(archive).to_be_enabled()
        assert not archive.get_attribute("title")
        expect(page.locator("#phases-stepper")).not_to_contain_text("等待人工确认")
        expect(page.locator("#phases-stepper")).to_contain_text("等待核对")


@pytest.mark.parametrize("operation", ["archive", "repeat"])
def test_replaced_document_invalidates_confirmation(probe_workbench, browser, operation):
    hub = probe_workbench
    (hub.data_dir / "phase-ready").touch()
    slug = hub.spec_slug
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client:
        if operation == "repeat":
            client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status()
        original = client.get(url).raise_for_status().json()
        with workbench_page(hub, browser) as page:
            page.click(f'[data-slug="{slug}"]')
            if operation == "repeat":
                page.get_by_role("button", name="重新执行 P1").click()
            else:
                page.get_by_role("button", name="查看结果").click()
                page.click("#btn-force-consequences")
                expect(page.locator("#btn-force-gate")).to_have_text("强制归档")
            expect(page.locator("#btn-force-gate")).to_be_visible()
            path = Path(original["file_path"])
            stat = path.stat()
            with path.open("a", encoding="utf-8") as file:
                file.write("\n\n确认期间更新的正文\n")
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            fresh = client.get(url).raise_for_status().json()
            assert fresh["file_mtime_ns"] == original["file_mtime_ns"]
            assert fresh["content"] != original["content"]
            writes = []
            page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
            page.click("#btn-force-gate")
            expect(page.locator("#feedback-banner")).to_contain_text("文档或工作流已变化")
            expect(page.locator("#doc-rendered")).to_contain_text("确认期间更新的正文")
            assert not writes
            page.screenshot(path=hub.screenshots_dir / f"replaced-{operation}.png")
            if operation == "repeat":
                page.get_by_role("button", name="重新执行 P1").click()
                page.click("#btn-force-gate")
                expect(page.locator("#feedback-banner")).to_have_text("已发送 P1")
                assert len(writes) == 1 and writes[0].endswith("/dispatch-phase")


@pytest.mark.parametrize("operation", ["archive", "save"])
def test_stale_stage_confirmation(live_workbench, browser, operation):
    hub = live_workbench
    slug = hub.spec_slug
    with httpx.Client(base_url=hub.base_url) as client:
        if operation == "save":
            slug = "gate-draft"
            client.post("/api/specs", json={"slug": slug, "project": "alpha-app",
                                           "title": "确认时重验", "no_hooks": True}).raise_for_status()
        url = hub.base_url + "/api/specs/" + slug
        with workbench_page(hub, browser) as page:
            page.click(f'[data-slug="{slug}"]')
            if operation == "save":
                page.click("#btn-stage-action")
            else:
                page.get_by_role("button", name="查看结果").click()
                page.click("#btn-force-consequences")
                expect(page.locator("#btn-force-gate")).to_have_text("强制归档")
            expect(page.locator("#btn-force-gate")).to_be_visible()
            # The workflow has changed on the server, before the next sidebar refresh.
            fresh = client.get(url).raise_for_status().json()
            fresh["workflow"].update(task="review", review_round=1)
            page.route(url, lambda route: route.fulfill(json=fresh))
            page.route("**/api/specs?*", lambda route: route.fulfill(json=[fresh]))
            writes = []
            page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
            page.click("#btn-force-gate")
            expect(page.locator("#feedback-banner")).to_contain_text("工作流已变化")
            expect(page.locator("#btn-stage-action")).to_be_disabled()
            expect(page.locator("#phases-stepper")).to_contain_text("审查中")
            assert not writes
            assert client.get(url).raise_for_status().json()["status"] == fresh["status"]
            page.screenshot(path=hub.screenshots_dir / f"stale-{operation}.png")
