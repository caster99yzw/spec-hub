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
        # Wait for the test shell to consume the Verify kickstart and return to
        # the prompt. Its delayed Enter must not split the marker mid-keystroke.
        page.wait_for_function(
            """sid => {
                const buf = state.termPool[sid]?.term.buffer.active;
                if (!buf) return false;
                const lines = Array.from({length: buf.length},
                    (_, i) => buf.getLine(i)?.translateToString(true) || "");
                const text = lines.join("").trimEnd();
                return text.includes("report.md") && /[>$#]$/.test(text);
            }""",
            arg=v1_sid,
            timeout=10_000,
        )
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

        # 8. Dispatch P1 -> WorkflowStore transitions P1 to executing -> Stop hook auto-injects
        #    short CLI kickstart into real ConPTY -> [REVIEW:PASS] converges via WebSocket and marks P1 passed
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            disp_res = client.post(
                f"/api/specs/{live_workbench.spec_slug}/dispatch-phase",
                json={"phase": "P1"},
            )
            assert disp_res.status_code == 200
            main_sid = disp_res.json()["session"]["session_id"]

            p1_tp = live_workbench.output_dir / "p1-exec.jsonl"
            p1_tp.write_text(
                __import__("json").dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p1-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": "alpha.py"}},
                                {"type": "text", "text": "P1 实现完成。"},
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

        # Simulate main-session Stop hook with [TASK:passed] on P1 (zero edits in review turn) -> auto-advances to P2 (`wf:P2`, `task:exec`)
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            p1_pass_tp = live_workbench.output_dir / "p1-pass.jsonl"
            p1_pass_tp.write_text(
                __import__("json").dumps(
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
            '#phases-stepper .wf-status-pills[data-wf="P2"][data-task="exec"]',
            timeout=6_000,
        )
        assert page.locator('#phases-stepper .wf-pill[data-field="kind"]').inner_text() == "kind:spec"
        assert page.locator('#phases-stepper .wf-pill[data-field="status"]').inner_text() == "status:in_progress"
        assert page.locator('#phases-stepper .wf-pill[data-field="wf"]').inner_text() == "wf:P2"
        assert page.locator('#phases-stepper .wf-pill[data-field="task"]').inner_text() == "task:exec"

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
                __import__("json").dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-p2-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Edit", "input": {"file_path": "beta.py"}},
                                {"type": "text", "text": "P2 全部 TODO 已勾选完毕。"},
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
            '#phases-stepper .wf-status-pills[data-wf="P2"][data-task="review"]',
            timeout=6_000,
        )
        assert page.locator('#phases-stepper .wf-pill[data-field="task"]').inner_text() == "task:review 1/3"

        # Escalate P2 -> task:escalated, casual follow-up stays silent, survives full reload
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            p2_esc_tp = live_workbench.output_dir / "p2-esc.jsonl"
            p2_esc_tp.write_text(
                __import__("json").dumps(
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

        page.reload(wait_until="networkidle")
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="P2"][data-task="escalated"]',
            timeout=6_000,
        )

        # 8c. Spec draft 2-round budget E2E: kind:spec | status:draft | wf:S1 | task:exec -> review 1/2 -> review 2/2 -> max_rounds
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            draft_spec = client.post(
                "/api/specs",
                json={"slug": "e2e-draft-state", "project": "alpha-app", "title": "草稿状态机验证", "no_hooks": True},
            ).json()
        page.reload(wait_until="networkidle")
        draft_spec_card = page.locator('.spec-card[data-slug="e2e-draft-state"]')
        draft_spec_card.wait_for(state="visible", timeout=5_000)
        draft_spec_card.click()
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="S1"][data-task="exec"]',
            timeout=6_000,
        )
        page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]').wait_for(
            state="visible", timeout=10_000
        )
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            import json as _json

            d_sid = client.get("/api/specs/e2e-draft-state").json()["session"]["session_id"]
            d_tp = live_workbench.output_dir / "e2e-draft-state.jsonl"
            # Turn 0: clarifying turn without file mutation stays in S1/exec
            client.post(
                f"/api/sessions/{d_sid}/hook",
                json={"hook_event_name": "Stop", "session_id": "e2e-d0", "last_assistant_message": "先确认边界。"},
            )
            assert client.get("/api/specs/e2e-draft-state/workflow").json()["task"] == "exec"

            # Turn 1: draft file written (mutated=True) -> review 1/2
            d_tp.write_text(
                _json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Write", "input": {"file_path": "e2e-draft-state.md"}},
                                {"type": "text", "text": "草稿初版。"},
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            client.post(
                f"/api/sessions/{d_sid}/hook",
                json={"hook_event_name": "Stop", "session_id": "e2e-d1", "transcript_path": str(d_tp)},
            )
            # Turn 2 -> review 2/2
            d_tp.write_text(
                _json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d2",
                        "message": {"role": "assistant", "content": "继续修订。"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            client.post(
                f"/api/sessions/{d_sid}/hook",
                json={"hook_event_name": "Stop", "session_id": "e2e-d2", "transcript_path": str(d_tp)},
            )
            d_wf2 = client.get("/api/specs/e2e-draft-state/workflow").json()
            assert (d_wf2["wf"], d_wf2["task"], d_wf2["review_round"], d_wf2["max_rounds"]) == ("S1", "review", 2, 2)
            # Turn 3 -> hits max_rounds (2)
            d_tp.write_text(
                _json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d3",
                        "message": {"role": "assistant", "content": "仍有分歧。"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            client.post(
                f"/api/sessions/{d_sid}/hook",
                json={"hook_event_name": "Stop", "session_id": "e2e-d3", "transcript_path": str(d_tp)},
            )
            d_wf3 = client.get("/api/specs/e2e-draft-state/workflow").json()
            assert (d_wf3["wf"], d_wf3["task"]) == ("S1", "max_rounds")
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="S1"][data-task="max_rounds"]',
            timeout=6_000,
        )

        # 9. Sidebar splits LESSON into "提炼中" (draft, expanded by default) and "教训" (saved, collapsed by default),
        #    with zero legacy `.distill-badge` on the header; distilling card opens visible terminal & auto-promotes on PASS
        from spec_hub.specs import SpecService
        from spec_hub.storage import resolve_paths

        svc = SpecService(resolve_paths(live_workbench.data_dir))
        saved_lesson = svc.create_lesson(
            project_name="alpha-app",
            title="E2E 已沉淀教训",
            status="saved",
            source_spec_slug=live_workbench.spec_slug,
            redlines="- 禁止在单测中直连生产数据目录",
            pitfalls="- 曾导致真实数据被污染",
            touched_paths=["spec_hub/storage/paths.py"],
        )
        draft_lesson = svc.create_lesson(
            project_name="alpha-app",
            title="E2E 提炼中教训",
            status="draft",
            source_spec_slug=live_workbench.spec_slug,
            redlines="- 提炼中的临时草稿",
            pitfalls="- 过程可见",
        )
        page.reload(wait_until="networkidle")
        # "提炼中" is expanded by default -> draft_lesson card is immediately visible; no legacy .distill-badge
        page.locator(".group-header.group-lesson_distilling").wait_for(state="visible", timeout=5_000)
        page.locator(".group-header.group-lesson").wait_for(state="visible", timeout=5_000)
        assert page.locator(".distill-badge").count() == 0
        draft_card = page.locator(f'.spec-card[data-slug="{draft_lesson["slug"]}"]')
        draft_card.wait_for(state="visible", timeout=5_000)
        # "教训" is collapsed by default -> saved_lesson card is hidden until user expands the group
        saved_card = page.locator(f'.spec-card[data-slug="{saved_lesson["slug"]}"]')
        assert saved_card.count() == 0
        page.click(".group-header.group-lesson")
        saved_card.wait_for(state="visible", timeout=5_000)

        # Open distilling lesson card -> shows unified 5-pill bar (kind:lesson | status:draft | wf:L1 | task:exec),
        # launches visible terminal, Stop triggers 1/2 Lesson review, PASS promotes to "教训"
        draft_card.click()
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('提炼中的临时草稿')",
            timeout=5_000,
        )
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="L1"][data-task="exec"]',
            timeout=6_000,
        )
        assert page.locator('#phases-stepper .wf-pill[data-field="kind"]').inner_text() == "kind:lesson"
        assert page.locator('#phases-stepper .wf-pill[data-field="status"]').inner_text() == "status:draft"
        assert page.locator("#btn-toggle-agent").is_visible()
        page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]').wait_for(
            state="visible", timeout=10_000
        )
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            aw = client.get("/api/active-work").json()
            assert aw["has_active"] is True
            assert any(x["slug"] == draft_lesson["slug"] for x in aw["distilling"])
            les_sid = client.get(f"/api/specs/{draft_lesson['slug']}").json()["session"]["session_id"]
            client.post(
                f"/api/sessions/{les_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-les-1",
                    "last_assistant_message": "教训提炼完成。",
                },
            )
            les_wf = client.get(f"/api/specs/{draft_lesson['slug']}/workflow").json()
            assert (les_wf["wf"], les_wf["task"], les_wf["review_round"], les_wf["max_rounds"]) == ("L1", "review", 1, 2)
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="L1"][data-task="review"]',
            timeout=6_000,
        )
        assert page.locator('#phases-stepper .wf-pill[data-field="task"]').inner_text() == "task:review 1/2"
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
                return text.includes('spechub review prompt lesson');
            }""",
            arg=les_sid,
            timeout=8_000,
        )
        # PASS auto-promotes draft lesson from "提炼中" to "教训" and updates pills to status:saved / task:passed
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            client.post(
                f"/api/sessions/{les_sid}/hook",
                json={
                    "hook_event_name": "Stop",
                    "session_id": "e2e-les-2",
                    "last_assistant_message": "已达标。\n[TASK:passed]",
                },
            )
            assert client.get(f"/api/specs/{draft_lesson['slug']}").json()["status"] == "saved"
        page.wait_for_selector(
            '#phases-stepper .wf-status-pills[data-wf="L1"][data-task="passed"]',
            timeout=6_000,
        )
        assert page.locator('#phases-stepper .wf-pill[data-field="status"]').inner_text() == "status:saved"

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
            rev_sid = client.get("/api/reviewer/profile").json()["session"]["session_id"]
            client.post(f"/api/sessions/{rev_sid}/hook", json={"hook_event_name": "Stop"})
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('E2E_PREF_V2_LIVE')",
            timeout=6_000,
        )
        page.screenshot(path=str(live_workbench.screenshots_dir / "05-reviewer-profile.png"))
        # Clicking a Spec card seamlessly switches back to regular workspace
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.locator("#reviewer-asset-select").wait_for(state="hidden", timeout=5_000)

        # 10. Intake Pool tray popover & live Daemon E2E:
        #     install mock intake_pull plugin (2 same-project Chinese orders),
        #     test dismiss & jump, then click "启动" to verify live Daemon auto-pulls & claims
        #     both into draft Specs with visible terminals, and archiving syncs order -> "已完成"
        import json as _json_intake
        from spec_hub.intake import IntakeRepository
        from spec_hub.plugins import PluginRegistry

        plg_dir = live_workbench.output_dir / "mock-intake-e2e"
        plg_dir.mkdir(parents=True, exist_ok=True)
        (plg_dir / "pull.py").write_text(
            "import json\n"
            "print(json.dumps({\n"
            "  'ok': True, 'cursor': 'e2e-c1',\n"
            "  'items': [\n"
            "    {'external_id': 'E2E-1', 'project': 'alpha-app', 'title': 'E2E 接单池待办', 'priority': 5},\n"
            "    {'external_id': 'E2E-2', 'project': 'alpha-app', 'title': 'E2E 同项目并行草稿A', 'priority': 4},\n"
            "    {'external_id': 'E2E-3', 'project': 'alpha-app', 'title': 'E2E 同项目并行草稿B', 'priority': 3}\n"
            "  ]\n"
            "}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        (plg_dir / "plugin.json").write_text(
            _json_intake.dumps(
                {
                    "name": "mock-intake-e2e",
                    "version": "1.0.0",
                    "description": "E2E mock intake source",
                    "hooks": [
                        {
                            "event": "intake_pull",
                            "command": ["{python}", "{plugin_dir}/pull.py"],
                            "timeout_seconds": 10,
                            "on_error": "warn",
                        }
                    ],
                    "required_env": [],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        PluginRegistry(resolve_paths(live_workbench.data_dir)).install(str(plg_dir))

        # Seed one claimed order bound to live_workbench.spec_slug to verify click-to-jump
        intake_repo = IntakeRepository(svc.store)
        intake_repo.ingest_items(
            "mock-intake-e2e",
            [{"external_id": "E2E-CLAIMED", "project": "alpha-app", "title": "E2E 已接单跳转"}],
            registered_projects={"alpha-app"},
        )
        intake_repo.claim_next_queued(spec_slug=live_workbench.spec_slug)

        # Pull via API first to verify queued UI rendering & dismiss before enabling Daemon
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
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
        page.screenshot(path=str(live_workbench.screenshots_dir / "06-intake-pool.png"))

        # Dismiss E2E-1 inside popover
        pending_row.locator(".intake-dismiss-btn").click()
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
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            import time as _time

            claimed_both = False
            deadline = _time.monotonic() + 12.0
            e2e2_slug = ""
            while _time.monotonic() < deadline:
                orders_now = client.get("/api/intake/orders").json()["orders"]
                by_ext = {o["external_id"]: o for o in orders_now}
                if (
                    by_ext.get("E2E-2", {}).get("status") == "claimed"
                    and by_ext.get("E2E-3", {}).get("status") == "claimed"
                    and by_ext["E2E-2"].get("spec_slug")
                    and by_ext["E2E-3"].get("spec_slug")
                ):
                    claimed_both = True
                    e2e2_slug = by_ext["E2E-2"]["spec_slug"]
                    break
                _time.sleep(0.25)
            assert claimed_both, "Live Daemon did not auto-claim both same-project queued orders"

            # Verify claimed Spec is draft with live visible ConPTY session & intact Chinese title
            sp2 = client.get(f"/api/specs/{e2e2_slug}").json()
            assert sp2["status"] == "draft"
            assert sp2["title"] == "E2E 同项目并行草稿A"
            assert sp2["session"] is not None

            # Archiving the claimed Spec one-way syncs the intake order to `done` ("已完成")
            arch = client.post(f"/api/specs/{e2e2_slug}/archive", json={"no_hooks": True})
            assert arch.status_code == 200

        # Refresh popover & verify E2E-2 shows "已完成", stop Daemon, then click claimed row to jump
        page.click("#btn-intake-toggle-daemon")
        page.wait_for_function(
            "() => (document.getElementById('btn-intake-toggle-daemon')?.innerText || '').trim() === '启动'",
            timeout=5_000,
        )
        done_row = page.locator(f'#intake-order-list .intake-row[data-spec-slug="{e2e2_slug}"]')
        done_row.wait_for(state="visible", timeout=5_000)
        assert "已完成" in done_row.inner_text()

        claimed_row = page.locator(
            f'#intake-order-list .intake-row[data-spec-slug="{live_workbench.spec_slug}"]'
        )
        claimed_row.wait_for(state="visible", timeout=5_000)
        assert "已接单" in claimed_row.inner_text()
        claimed_row.click()
        page.locator("#intake-popover").wait_for(state="hidden", timeout=5_000)
        assert page.locator("#spec-workspace").is_visible()

        assert console_errors == [], f"Unexpected browser console errors: {console_errors}"
        assert page_errors == [], f"Unexpected uncaught page errors: {page_errors}"
    finally:
        context.close()
