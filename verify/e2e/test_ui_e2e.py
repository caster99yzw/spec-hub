"""Browser main path through phase dispatch, review, escalation and replay."""
import json

import httpx

from workbench_checks import workbench_page


def test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors(live_workbench, browser):
    with workbench_page(live_workbench, browser) as page:
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.locator("#spec-workspace").wait_for(state="visible", timeout=5_000)
        assert "端到端多页签验证演示" in page.locator("#doc-rendered").inner_text()
        # Open Agent pane -> starts real ConPTY main session in fixed "开发" tab
        page.click("#btn-toggle-agent")
        main_tab = page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]')
        main_tab.wait_for(state="visible", timeout=10_000)
        page.wait_for_selector(".xterm-slot.slot-active .xterm-screen", timeout=10_000)
        # Dispatch P1 -> WorkflowStore transitions P1 to executing -> Stop hook auto-injects
        #    short CLI kickstart into real ConPTY -> [REVIEW:PASS] converges via WebSocket and marks P1 passed
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            from chain_checks import wait_for
            # A newly attached shell is busy until its startup output settles.
            wait_for(lambda: any(
                row["spec_slug"] == live_workbench.spec_slug and row["status"] == "idle"
                for row in client.get("/api/sessions").json()
            ))
            disp_res = client.post(
                f"/api/specs/{live_workbench.spec_slug}/dispatch-phase",
                json={"phase": "P1"},
            )
            assert disp_res.status_code == 200
            main_sid = disp_res.json()["session"]["session_id"]

            url = f"/api/specs/{live_workbench.spec_slug}"
            for todo in client.get(url).json()["phases"][0]["todos"]:
                client.post(url + "/todos/P1/" + str(todo["index"]), json={"checked": True}).raise_for_status()
            p1_tp = live_workbench.output_dir / "p1-exec.jsonl"
            p1_tp.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p1-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": "alpha.py"}},
                                {"type": "text", "text": "P1 实现完成。\n[TASK:review]"},
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            stop_exec = client.post(
                f"/api/sessions/{main_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-p1-exec",
                    "transcript_path": str(p1_tp),
                },
            )
            assert stop_exec.status_code == 200
            wf_p1_rev = client.get(f"/api/specs/{live_workbench.spec_slug}/workflow").json()
            assert (wf_p1_rev["wf"], wf_p1_rev["task"], wf_p1_rev["review_round"]) == ("P1", "review", 1)

        # Verify short CLI kickstart (`spechub review prompt coding ... --phase P1`) landed in real ConPTY xterm buffer
        page.wait_for_function(
            """(sid) => {
                const entry = typeof state !== 'undefined' && state.termPool && state.termPool[sid];
                if (!entry) return false;
                const buf = entry.term.buffer.active;
                let text = '';
                for (let i = 0; i < buf.length; i++) {
                    const line = buf.getLine(i);
                    if (line) text += line.translateToString(true);
                }
                return text.includes('spechub review prompt coding') || text.includes('review prompt coding');
            }""",
            arg=main_sid,
            timeout=10_000,
        )

        # A named successor can be scheduled, withdrawn, and explicitly scheduled again.
        page.wait_for_selector('.feedback-banner[data-wf="P1"][data-task="review"]')
        for attempt in range(2):
            page.get_by_role("button", name="查看结果", exact=True).click()
            page.get_by_role("button", name="安排通过后执行 P2").click()
            with page.expect_response("**/workflow/control") as decision:
                page.get_by_role("button", name="确认安排 P2").click()
            assert decision.value.ok
            revoke = page.get_by_role("button", name="P1 通过后将执行 P2 · 撤回")
            revoke.wait_for()
            if not attempt:
                with page.expect_response("**/workflow/control") as response:
                    revoke.click()
                assert not response.value.json()["scheduled"]
                revoke.wait_for(state="hidden")
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            p1_pass_tp = live_workbench.output_dir / "p1-pass.jsonl"
            p1_pass_tp.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p1-pass",
                        "message": {"role": "assistant", "content": "审查完成，全部达标。\n[TASK:passed]"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            pass_resp = client.post(
                f"/api/sessions/{main_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-review-pass",
                    "transcript_path": str(p1_pass_tp),
                },
            )
            assert pass_resp.status_code == 200
            wf_now = client.get(f"/api/specs/{live_workbench.spec_slug}/workflow").json()
            assert (wf_now["wf"], wf_now["task"]) == ("P2", "exec")
        page.wait_for_function(
            "() => (document.getElementById('feedback-banner')?.innerText || '').includes('自动推进至 P2')",
            timeout=5_000,
        )
        page.wait_for_selector(
            '#phases-stepper .feedback-banner[data-wf="P2"][data-task="exec"]',
            timeout=6_000,
        )
        assert page.evaluate("state.selectedSpec.kind") == "spec"
        assert page.evaluate("state.selectedSpec.status") == "in_progress"
        assert "当前 P2" in page.locator(".step-node.current").inner_text()
        assert "执行中" in page.locator("#phases-stepper .feedback-banner").inner_text()

        # 8b. Checking off ALL TODOs across every phase during P2 MUST still enter P2 review 1/3,
        #     then [TASK:escalated] marks task:escalated, stays silent on follow-up Stop,
        #     and survives a full page.reload() with persisted event stream
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            phases_all = client.get(f"/api/specs/{live_workbench.spec_slug}/phases").json()["phases"]
            for ph in phases_all:
                for t in ph["todos"]:
                    client.post(
                        f"/api/specs/{live_workbench.spec_slug}/todos/{ph['id']}/{t['index']}",
                        json={"checked": True, "no_hooks": True},
                    )

            p2_tp = live_workbench.output_dir / "p2-exec.jsonl"
            p2_tp.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p2-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": "beta.py"}},
                                {"type": "text", "text": "P2 全部 TODO 已勾选完毕。\n[TASK:review]"},
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            client.post(
                f"/api/sessions/{main_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-p2-exec",
                    "transcript_path": str(p2_tp),
                },
            )
            wf_p2_rev = client.get(f"/api/specs/{live_workbench.spec_slug}/workflow").json()
            assert (wf_p2_rev["wf"], wf_p2_rev["task"], wf_p2_rev["review_round"]) == ("P2", "review", 1)

        page.wait_for_selector(
            '#phases-stepper .feedback-banner[data-wf="P2"][data-task="review"]',
            timeout=6_000,
        )
        assert "第 1/3 轮审查" in page.locator("#phases-stepper .feedback-banner").inner_text()

        # Escalate P2 -> task:escalated, casual follow-up stays silent, survives full reload
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            p2_esc_tp = live_workbench.output_dir / "p2-esc.jsonl"
            p2_esc_tp.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p2-esc",
                        "message": {"role": "assistant", "content": "发现方向分歧，需人工拍板。\n[TASK:escalated]"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            client.post(
                f"/api/sessions/{main_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-p2-esc",
                    "transcript_path": str(p2_esc_tp),
                },
            )
            wf_persisted = client.get(
                f"/api/specs/{live_workbench.spec_slug}/workflow?include_events=true"
            ).json()
            assert (wf_persisted["wf"], wf_persisted["task"]) == ("P2", "escalated")
            ev_count_before = len(wf_persisted["events"])
            client.post(
                f"/api/sessions/{main_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-p2-followup",
                    "last_assistant_message": "等待人工拍板期间的零星补充。",
                },
            )
            wf_after_followup = client.get(
                f"/api/specs/{live_workbench.spec_slug}/workflow?include_events=true"
            ).json()
            assert len(wf_after_followup["events"]) == ev_count_before
            assert len(wf_persisted["events"]) >= 4

        from pathlib import Path
        detail = httpx.get(live_workbench.base_url + "/api/specs/" + live_workbench.spec_slug).json()
        with Path(detail["file_path"]).open("a", encoding="utf-8") as file:
            file.write("\n阅读位置\n" * 60)
        page.reload(wait_until="networkidle")
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.wait_for_selector(
            '#phases-stepper .feedback-banner[data-wf="P2"][data-task="escalated"]',
            timeout=6_000,
        )
        from playwright.sync_api import expect

        locate = page.locator("#locate-session")
        expect(locate).to_be_hidden()
        expect(page.locator("#btn-stage-action")).to_be_disabled()
        expect(page.locator(".step-node.current")).to_contain_text("当前 P2")
        expect(page.locator("#phases-stepper")).to_contain_text(wf_persisted["gate_reason"])
        page.click("#btn-toggle-doc")
        page.click("#btn-doc-raw")
        page.click("#btn-open-chat")
        page.wait_for_selector('[data-tab-kind="chat"].active')
        expect(locate).to_be_visible()
        page.evaluate("document.querySelector('#doc-raw').scrollTop = 90")
        position = page.locator("#doc-raw").evaluate("el => el.scrollTop")
        assert position == 90
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        url = live_workbench.base_url + "/api/specs/" + live_workbench.spec_slug
        events = url + "/workflow?include_events=true"
        before = page.request.get(events).json()
        page.screenshot(path=live_workbench.screenshots_dir / "blocked.png")
        locate.click()
        expect(page.locator(".slot-active textarea")).to_be_focused()
        assert page.evaluate("state.activeSessionId") == main_sid
        expect(locate).to_be_hidden()
        assert page.evaluate("state.docMode") == "raw"
        assert page.locator("#doc-raw").evaluate("el => el.scrollTop") == position
        assert not writes and page.request.get(events).json() == before
        page.click('[data-tab-kind="chat"]')
        chat = page.evaluate("state.activeSessionId")
        expect(locate).to_be_visible()
        # Simulate the exit between the rendered snapshot and the fresh GET.
        stale = page.request.get(url).json()
        stale["session"]["status"] = "exited"
        page.route(url, lambda route: route.fulfill(json=stale), times=1)
        with page.expect_response(url):
            locate.click()
        expect(locate).to_be_hidden()
        assert page.evaluate("state.activeSessionId") == chat
        assert not writes and page.request.get(events).json() == before
        (live_workbench.output_dir / "locate.json").write_text(json.dumps(
            dict(main=main_sid, chat=chat, writes=writes, scroll=position, events=len(before["events"])), indent=2
        ), encoding="utf-8")


def test_draft_to_catalog(probe_workbench, browser):
    from pathlib import Path
    from playwright.sync_api import expect
    from chain_checks import hook, inputs, log, offline_distill, turn, wait_for, workflow
    from workbench_checks import cli

    hub = probe_workbench
    title = "跨域交付样例"
    cli(hub, "new", "outside", "--project", "unrelated-proj", "--title", title)
    expected_errors = []
    with httpx.Client(base_url=hub.base_url, timeout=15) as client, workbench_page(
        hub, browser, expected_console_errors=expected_errors
    ) as page:
        page.click("#btn-create-spec")
        page.select_option("#create-project", "alpha-app")
        page.fill("#create-idea", title)
        with page.expect_response("**/api/sessions/create-spec") as response:
            page.click("#btn-launch-create")
        created = response.value.json()
        doc = created["spec"]
        sid = created["session"]["session_id"]
        slug = doc["slug"]
        url = "/api/specs/" + slug
        path = Path(doc["file_path"])
        log(hub, slug=slug, sid=sid, spec_file=str(path), source=doc["id"])
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        initial = path.read_bytes()
        hook(hub, client, sid, "UserPromptSubmit", prompt="先讨论，不落盘").raise_for_status()
        turn(hub, client, sid, "discuss", "待反馈\n[TASK:pending]").raise_for_status()
        assert path.read_bytes() == initial
        hook(hub, client, sid, "UserPromptSubmit", prompt="沉淀文档吧").raise_for_status()
        with path.open("a", encoding="utf-8") as file:
            file.write("\n已讨论的范围，待反馈\n")
        turn(hub, client, sid, "partial", "已写入，待反馈\n[TASK:pending]", True).raise_for_status()
        expect(page.locator("#doc-rendered")).to_contain_text("已讨论的范围，待反馈")
        assert workflow(hub, client, slug)["task"] == "exec"
        assert not any("review prompt spec" in line for line in inputs(hub, sid))
        page.click("#btn-stage-action")
        page.click("#btn-cancel-gate")
        assert cli(hub, "show", slug)["status"] == "draft"
        page.screenshot(path=hub.screenshots_dir / "partial-draft.png")
        import stat
        partial = path.read_bytes()
        page.click("#btn-stage-action")
        path.chmod(stat.S_IREAD)
        try:
            with page.expect_response("**/status") as failed:
                page.click("#btn-force-gate")
            assert failed.value.status == 409
            expected_errors.append((hub.base_url + url + "/status",
                                    "Failed to load resource: the server responded with a status of 409 (Conflict)"))
            expect(page.locator("#feedback-banner.error")).to_be_visible()
            page.screenshot(path=hub.screenshots_dir / "save-failed.png")
            expect(page.locator('#btn-stage-action[data-action="save"]')).to_be_visible()
            assert path.read_bytes() == partial and cli(hub, "show", slug)["status"] == "draft"
        finally:
            path.chmod(stat.S_IWRITE | stat.S_IREAD)
        hook(hub, client, sid, "UserPromptSubmit", prompt="就在当前会话选，跨模块别漏掉交接").raise_for_status()
        with path.open("a", encoding="utf-8") as file:
            file.write("\n仅改接单选接单。跨模块增加插件与交接，重复检查执行一次，缺证补查。"
                       "\n### P2：复核\n- [ ] 核验产物\n")
        assert [p["id"] for p in client.get(url + "/phases").json()["phases"]] == ["P1", "P2"]

        def review(domain, phase, session):
            turn(hub, client, session, phase + "-edit", "更新\n[TASK:review]", True).raise_for_status()
            target = slug if domain != "lesson" else lesson["slug"]
            state = workflow(hub, client, target)
            assert (state["task"], state["review_round"]) == ("review", 1)
            key = "review prompt " + domain
            wait_for(lambda: any(key in line and (domain != "coding" or "--phase " + phase in line)
                                 for line in inputs(hub, session)))
            if phase == "P1":
                turn(hub, client, session, "handoff-fix", "[必验通过] 交接 | 已补查归档状态\n"
                     "[TASK:review]\n[NEXT_CMD] 仅复核：核对交接覆盖", True).raise_for_status()
                wait_for(lambda: any("--round 2" in line for line in inputs(hub, session)))
                assert workflow(hub, client, slug)["review_round"] == 2
            turn(hub, client, session, phase + "-pass", "[TASK:passed]").raise_for_status()
            passed = workflow(hub, client, target)
            turn(hub, client, session, phase + "-pass", "[TASK:passed]").raise_for_status()
            assert workflow(hub, client, target) == passed
            return passed

        assert review("spec", "S1", sid)["status"] == "draft"
        page.locator('#btn-stage-action[data-action="save"]').click()
        page.locator('#btn-force-gate:visible, #btn-stage-action[data-action="implement"]').first.wait_for()
        if page.locator("#btn-force-gate").is_visible():
            page.click("#btn-force-gate")
        page.locator('.group-in_progress + .group-list .spec-card.active').wait_for()
        assert cli(hub, "show", slug)["status"] == "saved"
        assert "已讨论的范围，待反馈" in path.read_text(encoding="utf-8")
        assert client.get(url).json()["session"]["session_id"] == sid
        assert not page.locator(".group-saved").count()
        (hub.data_dir / "phase-ready").touch()
        (hub.data_dir / "allow-implementation").touch()
        with page.expect_response("**/dispatch-phase") as response:
            page.locator('#btn-stage-action[data-action="implement"]').click()
        dispatch = response.value.json()
        page.wait_for_function("() => state.selectedSpec.status === 'in_progress'")
        draft_sid, sid = sid, dispatch["session"]["session_id"]
        assert sid != draft_sid and not dispatch["session"]["resumed"]
        assert dispatch["session"]["claude_session_id"] != created["session"]["claude_session_id"]
        page.wait_for_function("sid => state.activeSessionId === sid", arg=sid)
        page.locator('[data-tab-kind="draft"]').wait_for()
        assert not any("P1 阶段" in line for line in inputs(hub, draft_sid))
        wait_for(lambda: (hub.alpha_root / "implementation.txt").exists())
        assert (hub.alpha_root / "implementation.txt").read_text() == sid
        (hub.data_dir / "phase-ready").unlink()
        assert dispatch["phase"] == "P1"
        wait_for(lambda: any("P1" in line for line in inputs(hub, sid)))
        assert client.post(url + "/dispatch-phase", json={"phase": "P1"}).status_code == 409
        events = client.get(url + "/workflow?include_events=true").json()["events"]
        assert sum(event["event_type"] == "PhaseDispatched" for event in events) == 1
        assert sum("P1 阶段" in line for line in inputs(hub, sid)) == 1
        bar = page.locator("#phases-stepper")
        hook(hub, client, sid, "UserPromptSubmit", prompt="插件也测了吗？").raise_for_status()
        turn(hub, client, sid, "progress", "[进度] 插件已测，跨模块去重待核对\n"
             "[必验通过] 单模块 | 接单通过\n[必验通过] 插件 | 插件通过").raise_for_status()
        expect(bar).to_contain_text("当前目标 P1")
        expect(bar).to_contain_text("跨模块去重待核对")
        hook(hub, client, sid, "UserPromptSubmit", prompt="接单成功还会改变归档状态").raise_for_status()
        turn(hub, client, sid, "clarification", "[进度] 已纳入归档状态，待核对去重").raise_for_status()
        expect(bar).to_contain_text("已纳入归档状态")
        page.locator('[data-workflow-action="pause"]').click()
        expect(bar).to_contain_text("已暂停")
        paused = workflow(hub, client, slug)
        hook(hub, client, sid, "UserPromptSubmit", prompt="昨天做到哪了？").raise_for_status()
        turn(hub, client, sid, "answer", "待核对去重").raise_for_status()
        assert workflow(hub, client, slug) == paused
        with page.expect_response("**/workflow/control") as response:
            page.locator('[data-workflow-action="resume"]').click()
        assert response.value.ok, response.value.text()
        wait_for(lambda: any("未完成处继续" in line for line in inputs(hub, sid)))
        turn(hub, client, sid, "dedup", "[必验通过] 去重 | 同一项仅执行一次", True).raise_for_status()
        for phase in ("P1", "P2"):
            if phase == "P2":
                with path.open("a", encoding="utf-8") as file:
                    file.write("- [ ] 展示未选原因\n")
                assert client.get(url + "/phases").json()["phases"][1]["total"] == 2
                client.post(url + "/todos/P2/2", json={"checked": True}).raise_for_status()
                turn(hub, client, sid, "details", "[必验通过] 未选原因 | 可展开查看", True).raise_for_status()
            client.post(url + "/todos/" + phase + "/1", json={"checked": True}).raise_for_status()
            state = review("coding", phase, sid)
            assert (state["wf"], state["task"]) == (phase, "passed")
            if phase == "P1":
                assert not any("P2 阶段" in line for line in inputs(hub, sid))
                with page.expect_response("**/dispatch-phase") as response:
                    page.get_by_role("button", name="执行 P2", exact=True).click()
                assert response.value.json()["phase"] == "P2"
                wait_for(lambda: any("P2 阶段" in line for line in inputs(hub, sid)))
        assert state["status"] == "in_progress"
        (hub.data_dir / "verify-chain").touch()
        verify = client.post(url + "/verify-sessions", json={
            "verifies": [{"project": "alpha-app", "name": "ui-smoke"}],
        }).raise_for_status().json()["sessions"][0]
        report = Path(verify["output_dir"]) / "report.md"
        hook(hub, client, verify["session_id"], "SessionStart").raise_for_status()
        wait_for(lambda: report.is_file() and report.stat().st_size)
        stop = hook(hub, client, verify["session_id"]).raise_for_status().json()
        assert stop["status"] == "idle" and "hook_output" not in stop
        assert report.read_text(encoding="utf-8").startswith("# Pass\n" + verify["session_id"] + "\n# Alpha UI")
        log(hub, report=str(report), verify=verify["session_id"])
        for name in ("one", "two"):
            transcript = hub.output_dir / (name + ".jsonl")
            transcript.write_text("".join(json.dumps({
                "type": "user", "message": {"role": "user", "content": name + str(i)}
            }) + "\n" for i in range(4)), encoding="utf-8")
            hook(hub, client, sid, "SessionStart", session_id=name, transcript_path=str(transcript)).raise_for_status()
        suggestion = cli(hub, "pref", "suggest", slug, "--scope", "coding", "--topic", "选测",
                         "--previous", "整个模块", "--rule", "只验证受影响路径",
                         "--evidence", "两次改选范围", "--exception", "明确要求完整回归")
        archived = client.post(url + "/archive", json={}).raise_for_status().json()
        assert client.get(url).raise_for_status().json()["suggestion_ids"] == [suggestion["id"]]
        assert archived["status"] == "archived" and Path(archived["file_path"]).is_file()
        assert not archived["ext_data"].get("release")
        assert [c["name"] for c in archived["ext_data"]["checks"]] == ["单模块", "插件", "去重", "交接", "未选原因"]
        drafts = wait_for(lambda: client.get("/api/active-work").json()["distilling"])
        assert len(drafts) == 1
        lesson = client.get("/api/specs/" + drafts[0]["slug"]).json()
        lid = wait_for(lambda: client.get("/api/specs/" + lesson["slug"]).json().get("session"))["session_id"]
        hook(hub, client, lid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, lid))
        assert all(name in "".join(inputs(hub, lid)) for name in ("one.jsonl", "two.jsonl"))
        wait_for(lambda: client.get("/api/distiller/status").raise_for_status().json()["active_count"] == 0)
        lesson_file = Path(lesson["file_path"])
        lesson_file.write_text(lesson_file.read_text(encoding="utf-8").replace("提炼中…", "复核来源与产物"), encoding="utf-8")
        turn(hub, client, lid, "self-check", "[TASK:passed]", True).raise_for_status()
        assert workflow(hub, client, lesson["slug"])["task"] == "passed"
        reviews = [line for line in inputs(hub, sid) if "review prompt " in line]
        assert len(reviews) == 3
        for line, step in zip(reviews, ("P1 --round 1", "P1 --round 2", "P2 --round 1")):
            assert "--phase " + step in line
        assert sum("review prompt spec" in s for s in inputs(hub, draft_sid)) == 1
        assert sum("review prompt lesson" in s for s in inputs(hub, lid)) == 0
        catalog = cli(hub, "catalog", "--project", "alpha-app", "--kind", "lesson")
        assert len(catalog) == 1 and catalog[0]["source_spec_id"] == doc["id"]
        assert catalog[0]["source_session_id"] in {"one", "two"}
        assert cli(hub, "catalog", "--project", "unrelated-proj", "--kind", "lesson") == []
        assert cli(hub, "show", "outside")["status"] == "draft"
        saved = cli(hub, "lesson", "show", lesson["code"])
        assert saved == cli(hub, "lesson", "show", lesson["slug"])
        assert saved["status"] == "saved" and "复核来源与产物" in saved["content"]
        assert [row["slug"] for row in cli(hub, "lesson", "list")] == [lesson["slug"]]
        log(hub, lesson=lesson["slug"], source=catalog[0], archive=archived["file_path"])
        assert client.delete(url).status_code == 400
        client.delete("/api/specs/" + lesson["slug"]).raise_for_status()
        assert not lesson_file.exists() and not cli(hub, "catalog", "--kind", "lesson")
        replay = offline_distill(hub, slug)
        assert all(r["status"] == "skipped" for r in replay), replay
        assert sorted(r["claude_session_id"] for r in replay
                      if r["claude_session_id"] in {"one", "two"} and r.get("idempotent")) == ["one", "two"]
        assert not cli(hub, "lesson", "list")
