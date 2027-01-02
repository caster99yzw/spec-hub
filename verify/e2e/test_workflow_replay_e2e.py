"""Persisted coding state and exactly-once injection across actual service restarts."""
import json

import httpx
import pytest

from chain_checks import hook, inputs, turn, wait_for, workflow
from workbench_checks import cli, record_transcript


@pytest.mark.parametrize("terminal", ["review", "escalated", "max_rounds", "commit"])
def test_restart_and_duplicate_stop(start_workbench, agent_bin, terminal):
    with start_workbench("r", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        for index in (1, 2):
            cli(hub, "todo", "check", slug, "P1", index)
        (hub.data_dir / "phase-ready").touch()
        sid = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        last = ("exec", "implemented\n[TASK:review]", True)
        turn(hub, client, sid, *last).raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))
        count = 1
        if terminal in ("escalated", "commit"):
            command = ("git commit -m forbidden" if terminal == "commit"
                       else "修改 spec_hub/assets/preferences/pref-code-health.md")
            terminal = "escalated"
            last = ("unsafe", "[TASK:review]\n[NEXT_CMD] " + command, False)
            turn(hub, client, sid, *last).raise_for_status()
        if terminal == "max_rounds":
            for n in (1, 2, 3):
                last = (f"review-{n}", f"[TASK:review]\n[NEXT_CMD] check-case-{n}", False)
                turn(hub, client, sid, *last).raise_for_status()
                if n < 3:
                    count += 1
                    wait_for(lambda: any(f"check-case-{n}" in s for s in inputs(hub, sid)))
        before = workflow(hub, client, slug)
        assert (before["wf"], before["task"], before["review_round"]) == ("P1", terminal, count)
        assert client.post(url + "/dispatch-phase", json={
            "phase": "P1", "version": before["version"], "repeat": True,
        }).status_code == 409
        assert workflow(hub, client, slug) == before
        turn(hub, client, sid, *last).raise_for_status()
        assert workflow(hub, client, slug) == before
    lines = inputs(hub, sid)
    assert sum("review prompt coding" in s for s in lines) == count
    assert not any("pref-code-health.md" in s or "check-case-3" in s or "git commit -m forbidden" in s
                   for s in lines)
    if count == 3:
        for index in (1, 2):
            assert sum(f"check-case-{index}" in s for s in lines) == 1
    with start_workbench("r", restart=True, agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        assert workflow(hub, client, slug) == before
        current = client.post(url + "/session", json={"resume": False}).raise_for_status().json()["session_id"]
        assert current != sid
        assert turn(hub, client, sid, "stale", "[TASK:passed]").status_code == 404
        turn(hub, client, current, *last).raise_for_status()
        assert workflow(hub, client, slug) == before
    assert inputs(hub, sid) == lines and not inputs(hub, current)



@pytest.mark.parametrize("after_tool", [False, True])
def test_stop_replay_after_transcript_flush(start_workbench, agent_bin, after_tool):
    with start_workbench("flush", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        slug = hub.spec_slug
        (hub.data_dir / "phase-ready").touch()
        result = client.post(f"/api/specs/{slug}/dispatch-phase", json={"phase": "P1"}).raise_for_status()
        sid = result.json()["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        turn(hub, client, sid, "exec", "implemented\n[TASK:review]", True).raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))

        path = hub.output_dir / "review.jsonl"
        reply = "[TASK:review]\n[NEXT_CMD] check-again"
        prompt = {"type": "user", "uuid": "review-1", "content": "review"}
        records = [prompt]
        if after_tool:
            records.extend([
                {"type": "assistant", "uuid": "progress", "content": [
                    {"type": "text", "text": "Reading the changes"},
                    {"type": "tool_use", "name": "Read", "id": "read-1"},
                ]},
                {"type": "user", "uuid": "tool", "content": [
                    {"type": "tool_result", "tool_use_id": "read-1", "content": "OK"},
                ]},
            ])
        path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        payload = {"transcript_path": str(path), "last_assistant_message": reply}
        hook(hub, client, sid, **payload).raise_for_status()
        before = workflow(hub, client, slug)
        assert before["review_round"] == 2
        assert before["last_next_cmd"] == "check-again"
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "assistant", "uuid": "answer-1", "content": reply}) + "\n")
        hook(hub, client, sid, **payload).raise_for_status()
        assert workflow(hub, client, slug) == before

        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({**prompt, "uuid": "review-2"}) + "\n")
        # A distinct prompt id alone is insufficient to justify the same work.
        if after_tool:
            payload["last_assistant_message"] = reply.replace("check-again", "verify missing integration report")
        hook(hub, client, sid, **payload).raise_for_status()
        current = workflow(hub, client, slug)
        if after_tool:
            assert current["review_round"] == 3
        else:
            assert current["review_round"] == 2 and current["task"] == "interrupted"
            assert "证据" in current["gate_reason"]
            assert not any("--round 3" in line for line in inputs(hub, sid))


def test_saved_restart_before_first_dispatch(start_workbench, agent_bin):
    with start_workbench("saved", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        client.post(url + "/status", json={"status": "saved"}).raise_for_status()
        draft = client.post(url + "/session", json={}).raise_for_status().json()
        assert draft["mode"] == "create"
        assert not inputs(hub, draft["session_id"])
    with start_workbench("saved", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=15
    ) as client:
        client.get("/api/specs").raise_for_status()
        assert not client.get("/api/sessions").json()
        state = workflow(hub, client, slug)
        assert state["status"] == "saved" and not any(e["event_type"] == "PhaseDispatched" for e in state["events"])
        data = {"phase": "P1", "version": state["version"]}
        (hub.data_dir / "phase-ready").touch()
        tab = client.post(url + "/dispatch-phase", json=data).raise_for_status().json()["session"]
        assert tab["mode"] == "implement" and tab["session_id"] != draft["session_id"]
        assert client.post(url + "/dispatch-phase", json=data).status_code == 409
        assert len(wait_for(lambda: inputs(hub, tab["session_id"]))) == 1
        assert sum(e["event_type"] == "PhaseDispatched" for e in workflow(hub, client, slug)["events"]) == 1


@pytest.mark.parametrize("binding", ["new", "resume", "live"])
def test_saved_phase_dispatch_once(start_workbench, agent_bin, binding):
    with start_workbench("dispatch", agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=15,
    ) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        if binding != "new":
            old = client.post(url + "/session", json={}).raise_for_status().json()
            record_transcript(hub, client, old, "prior-thread")
            if binding == "resume":
                client.delete("/api/sessions/" + old["session_id"]).raise_for_status()
        saved = client.post(url + "/status", json={"status": "saved"}).raise_for_status().json()
        before = workflow(hub, client, slug)
        assert before["status"] == "saved"
        assert not any(e["event_type"] == "PhaseDispatched" for e in before["events"])
        data = {"phase": "P1", "version": saved["workflow"]["version"]}
        assert client.post(url + "/dispatch-phase", json={**data, "phase": "P2"}).status_code == 409
        assert workflow(hub, client, slug) == before
        (hub.data_dir / "phase-ready").touch()
        response = client.post(url + "/dispatch-phase", json=data).raise_for_status().json()
        tab = response["session"]
        sid = tab["session_id"]
        assert tab["resumed"] == (binding == "resume")
        if binding == "live":
            assert sid == old["session_id"]
        if binding == "resume":
            assert tab["claude_session_id"] == "prior-thread"
        wait_for(lambda: inputs(hub, sid))
        assert client.post(url + "/dispatch-phase", json=data).status_code == 409
        assert client.post(url + "/session", json={}).json()["session_id"] == sid
        events = workflow(hub, client, slug)["events"]
        assert sum(e["event_type"] == "PhaseDispatched" for e in events) == 1
        assert [s["session_id"] for s in client.get("/api/sessions").json() if s["status"] != "exited"] == [sid]
        assert len(inputs(hub, sid)) == 1 and "P1 阶段" in inputs(hub, sid)[0]
    with start_workbench("dispatch", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url,
    ) as client:
        assert client.post(url + "/dispatch-phase", json={"phase": "P1"}).status_code == 409
        assert not client.get("/api/sessions").json()
        assert workflow(hub, client, slug)["events"] == events
        assert len(inputs(hub, sid)) == 1


def test_pause_review_restart_and_user_edit(start_workbench, agent_bin, browser):
    import os
    from workbench_checks import workbench_page
    from playwright.sync_api import expect

    with start_workbench("pause", agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=15,
    ) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        (hub.data_dir / "phase-ready").touch()
        tab = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]
        sid = tab["session_id"]
        wait_for(lambda: inputs(hub, sid))
        record_transcript(hub, client, tab, "offline-" + sid)
        turn(hub, client, sid, "working", "正在修订", True).raise_for_status()
        assert workflow(hub, client, slug)["task"] == "exec"
        turn(hub, client, sid, "ready", "[TASK:review]").raise_for_status()
        wait_for(lambda: len(inputs(hub, sid)) == 2)
        prompt = ("review", "prompt", "coding", slug, "--phase", "P1")
        entry = hub.alpha_root / "user-entry.txt"
        entry.write_text("before")
        assert cli(hub, *prompt)["scope"]["round"] == 1
        with workbench_page(hub, browser) as page:
            page.click(f'[data-slug="{slug}"]')
            page.locator('[data-workflow-action="pause"]').click()
            expect(page.locator('[data-workflow-action="resume"]')).to_be_visible()
            paused = workflow(hub, client, slug)
            assert paused["task"] == "interrupted" and paused["review_round"] == 1 and paused["checkpoint"]
            hook(hub, client, sid, "UserPromptSubmit", prompt="刚才改了什么？").raise_for_status()
            turn(hub, client, sid, "question", "只汇报进度").raise_for_status()
            assert workflow(hub, client, slug) == paused
        stamp = entry.stat()
        entry.write_text("retain")
        os.utime(entry, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    with start_workbench("pause", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=15,
    ) as client, workbench_page(hub, browser) as page:
        assert workflow(hub, client, slug) == paused
        page.click(f'[data-slug="{slug}"]')
        control = page.locator('[data-workflow-action="resume"]')
        expect(control).to_have_text("继续复核")
        restored = client.get(url).json()["session"]
        assert restored["resumed"]
        new = restored["session_id"]
        assert not inputs(hub, new)
        with page.expect_response("**/workflow/control") as response:
            control.click()
        assert response.value.ok, response.value.text()
        line = wait_for(lambda: inputs(hub, new))[0]
        assert "工作区已变化" in line and "--round 1" in line
        assert entry.read_text() == "retain"
        assert client.post(url + "/workflow/control", json={
            "action": "resume", "version": paused["version"], "session_id": new,
        }).status_code == 409
        turn(hub, client, new, "mistaken-pass", "[TASK:passed]").raise_for_status()
        state = workflow(hub, client, slug)
        assert state["task"] == "review" and state["review_round"] == 2
        second = cli(hub, *prompt)["scope"]
        assert "user-entry.txt" in second["changed"] and second["context_lost"]
        wait_for(lambda: len(inputs(hub, new)) == 2)
        assert "--round 2" in inputs(hub, new)[1]
        page.screenshot(path=hub.screenshots_dir / "resumed-review.png")


@pytest.mark.parametrize("explicit", [False, True])
def test_early_edit_and_read_only_recheck(probe_workbench, explicit):
    hub = probe_workbench
    slug = hub.spec_slug
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client:
        (hub.data_dir / "phase-ready").touch()
        sid = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        turn(hub, client, sid, "deliver", "[TASK:review]").raise_for_status()
        prompt = ("review", "prompt", "coding", slug, "--phase", "P1")
        for number in (1, 2, 3):
            wait_for(lambda: any(f"--round {number}" in line for line in inputs(hub, sid)))
            (hub.alpha_root / "early.txt").write_text(str(number), encoding="utf-8")
            if number != 2:
                assert cli(hub, *prompt)["scope"]["round"] == number
            outcome = "[TASK:passed]"
            if number == 3 and explicit:
                outcome = "[TASK:review]\n[NEXT_CMD] 仅复核：验证恢复"
            turn(hub, client, sid, f"early-{number}", outcome).raise_for_status()
        state = workflow(hub, client, slug)
        assert state["task"] == "max_rounds" and state["resume_action"] == "recheck"
        client.post(url + "/workflow/control", json={
            "action": "recheck", "version": state["version"], "session_id": sid,
        }).raise_for_status()
        line = wait_for(lambda: next((s for s in inputs(hub, sid) if "--round 4" in s), None))
        assert "只读" in line and "按 L1 要求修订" not in line
        if explicit:
            assert "验证恢复" in state["gate_reason"] and "验证恢复" in line
        result = cli(hub, *prompt)
        assert result["scope"]["read_only"] and "只读复核" in result["prompt"]
        turn(hub, client, sid, "finding", "[TASK:review]\n[NEXT_CMD] 修复遗漏").raise_for_status()
        final = workflow(hub, client, slug)
        assert final["review_round"] == 4 and final["task"] == "max_rounds"
        assert final["resume_action"] == "repair"


def test_new_session_preserves_budget_but_requires_full_read(start_workbench, agent_bin):
    with start_workbench("context", agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url, timeout=15,
    ) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        prompt = ("review", "prompt", "coding", slug, "--phase", "P1")
        (hub.data_dir / "phase-ready").touch()
        sid = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        turn(hub, client, sid, "implementation", "changed\n[TASK:review]", True).raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))
        assert cli(hub, *prompt)["scope"]["round"] == 1
        turn(hub, client, sid, "first", "[TASK:review]\n[NEXT_CMD] check-extra").raise_for_status()
        wait_for(lambda: any("--round 2" in line for line in inputs(hub, sid)))
        assert not cli(hub, *prompt)["scope"]["context_lost"]
    with start_workbench("context", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url,
    ) as client:
        new = client.post(url + "/session", json={"resume": False}).raise_for_status().json()
        assert new["session_id"] != sid
        scope = cli(hub, *prompt)["scope"]
        assert scope["context_lost"] and scope["full_read"]
        assert scope["round"] == workflow(hub, client, slug)["review_round"] == 2
        assert not inputs(hub, new["session_id"])


@pytest.mark.parametrize("resume", ["继续", "继续吧。", "继续执行"])
def test_typed_resume_reaches_archive_gate(probe_workbench, browser, resume):
    from playwright.sync_api import expect
    from workbench_checks import workbench_page

    hub = probe_workbench
    slug = hub.spec_slug
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client, workbench_page(hub, browser) as page:
        (hub.data_dir / "phase-ready").touch()
        sid = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]["session_id"]
        wait_for(lambda: inputs(hub, sid))
        hook(hub, client, sid, "SessionStart").raise_for_status()
        page.click(f'[data-slug="{slug}"]')
        hook(hub, client, sid, last_assistant_message="[Request interrupted by user]").raise_for_status()
        for phase, index in (("P1", 1), ("P1", 2), ("P2", 1)):
            client.post(f"{url}/todos/{phase}/{index}", json={"checked": True}).raise_for_status()
        stage = page.locator("#btn-stage-action")
        expect(stage).to_be_disabled()
        for prompt in ("继续吧？", "先别继续吧"):
            hook(hub, client, sid, "UserPromptSubmit", prompt=prompt).raise_for_status()
            assert workflow(hub, client, slug)["task"] == "interrupted"
        hook(hub, client, sid, "UserPromptSubmit", prompt=resume).raise_for_status()
        assert workflow(hub, client, slug)["task"] == "exec"
        turn(hub, client, sid, "delivery", "[必验通过] 恢复 | 核对原结果\n[TASK:review]").raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))
        expect(stage).to_be_disabled()
        turn(hub, client, sid, "clean", "[TASK:passed]").raise_for_status()
        expect(page.locator("#phases-stepper")).to_contain_text("可归档")
        expect(stage).to_be_enabled()
        assert sum("review prompt coding" in line for line in inputs(hub, sid)) == 1
        assert workflow(hub, client, slug)["checks"][0]["status"] == "通过"
        page.screenshot(path=hub.screenshots_dir / "resume-archive.png")


def test_delivery_decision_and_archive(probe_workbench, browser):
    from playwright.sync_api import expect
    from workbench_checks import workbench_page

    hub = probe_workbench
    slug = hub.spec_slug
    url = "/api/specs/" + slug
    with httpx.Client(base_url=hub.base_url, timeout=15) as client, workbench_page(hub, browser) as page:
        (hub.data_dir / "phase-ready").touch()
        tab = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]
        sid = tab["session_id"]
        wait_for(lambda: inputs(hub, sid))
        hook(hub, client, sid, "SessionStart").raise_for_status()
        page.click(f'[data-slug="{slug}"]')
        for index in (1, 2):
            cli(hub, "todo", "check", slug, "P1", index)
        cli(hub, "todo", "check", slug, "P2", 1)
        turn(hub, client, sid, "optional", "[进度] 浏览器已通过，正在核对桌面环境\n"
             "[必验通过] 浏览器 | 缩放检查通过\n[可选未验证] 桌面125% | 无桌面环境").raise_for_status()
        bar = page.locator("#phases-stepper")
        expect(bar).to_contain_text("不阻塞归档")
        turn(hub, client, sid, "required", "[必验未验证] 桌面125% | 缺真实桌面\n[TASK:review]").raise_for_status()
        held = workflow(hub, client, slug)
        assert held["task"] == "interrupted" and held["review_round"] == 0
        assert client.post(url + "/archive", json={}).status_code == 409
        assert client.get(url + "/publication").status_code == 409
        expect(bar).to_contain_text("必验尚未通过")
        page.get_by_role("button", name="查看结果").click()
        page.get_by_role("button", name="查看强制归档后果").click()
        expect(page.locator("#gate-issues-list")).to_contain_text("强制归档不提交或推送")
        page.click("#btn-cancel-gate")
        assert workflow(hub, client, slug) == held
        page.get_by_role("button", name="查看选择").click()
        page.click("#btn-cancel-gate")
        assert workflow(hub, client, slug) == held
        page.get_by_role("button", name="查看选择").click()
        with page.expect_response("**/workflow/control") as response:
            page.click("#btn-force-gate")
        assert response.value.json()["checks"][1]["waiting"]
        page.get_by_role("button", name="等待补验").click()
        page.get_by_role("button", name="查看调整建议").click()
        expect(page.locator("#gate-issues-list")).to_contain_text("仍为未验证")
        page.screenshot(path=hub.screenshots_dir / "decision.png")
        with page.expect_response("**/workflow/control") as response:
            page.get_by_role("button", name="确认调整范围").click()
        assert response.value.json()["checks"][1]["waived"]
        assert client.post(url + "/archive", json={}).status_code == 409
        expect(bar).to_contain_text("范围已调整")
        page.locator('[data-workflow-action="resume"]').click()
        wait_for(lambda: any("取消本次必验" in line for line in inputs(hub, sid)))
        turn(hub, client, sid, "delivery", "[TASK:review]").raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))
        turn(hub, client, sid, "clean", "[TASK:passed]").raise_for_status()
        expect(bar).to_contain_text("可归档")
        # A reopened phase can require a check waived for the previous phase.
        client.post(url + "/todos/P2/1", json={"checked": False}).raise_for_status()
        page.get_by_role("button", name="执行 P2", exact=True).click()
        wait_for(lambda: any("P2 阶段" in line for line in inputs(hub, sid)))
        turn(hub, client, sid, "new-gap", "[必验未验证] 桌面125% | 等待设备\n[TASK:pending]").raise_for_status()
        expect(bar).to_contain_text("必验尚未通过")
        page.get_by_role("button", name="继续补验").click()
        line = wait_for(lambda: next((s for s in inputs(hub, sid) if "只补验「桌面125%」" in s), None))
        assert "取消本次必验" not in line
        cli(hub, "todo", "check", slug, "P2", 1)
        turn(hub, client, sid, "retested", "[必验通过] 桌面125% | 设备复测记录\n[TASK:review]").raise_for_status()
        wait_for(lambda: any("--phase P2 --round 1" in line for line in inputs(hub, sid)))
        turn(hub, client, sid, "p2-clean", "[TASK:passed]").raise_for_status()
        expect(bar).to_contain_text("可归档")
        page.click("#btn-stage-action")
        expect(page.locator("#btn-force-gate")).to_have_text("仅归档")
        expect(page.locator("#gate-issues-list")).to_contain_text("P1 · 已调整范围 · 桌面125% · 未验证")
        expect(page.locator("#gate-issues-list")).to_contain_text("P2 · 必验 · 桌面125% · 通过")
        page.click("#btn-cancel-gate")
        before_archive = cli(hub, "show", slug)
        assert before_archive["status"] == "in_progress" and not client.get(url).json().get("archive_job")
        page.click("#btn-stage-action")
        expect(page.locator("#btn-force-gate")).to_have_text("仅归档")
        page.click("#btn-force-gate")
        page.wait_for_function("() => state.selectedSpec.status === 'archived'")
        archived = client.get(url).raise_for_status().json()
        from pathlib import Path
        assert cli(hub, "show", slug)["status"] == "archived"
        assert not archived["ext_data"].get("release")
        assert Path(archived["file_path"]).read_text(encoding="utf-8") == archived["content"]
        assert all(t["text"] in archived["content"] for p in before_archive["phases"] for t in p["todos"])
        page.reload(wait_until="networkidle")
        if not page.locator(f'[data-slug="{slug}"]').is_visible():
            page.click(".group-archived")
        page.click(f'[data-slug="{slug}"]')
        assert archived["ext_data"]["checks"][1]["status"] == "未验证"
        assert archived["ext_data"]["checks"][2]["status"] == "通过"
        page.get_by_role("button", name="归档结果").click()
        expect(page.locator("#gate-issues-list")).to_contain_text("已调整范围")
        expect(page.locator("#btn-cancel-gate")).to_be_hidden()
        page.screenshot(path=hub.screenshots_dir / "delivery.png")
        page.locator("#btn-force-gate", has_text="关闭").click()
        expect(page.locator("#gate-modal")).to_be_hidden()
