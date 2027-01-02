"""Real-process E2E tests for Spec drafting workflow automation against live `spechub ui`.

Verifies the full Spec domain (`S1`) automation contract:
1. Clarifying turn without file mutations stays in `exec` (never prematurely triggers Spec Review).
2. Draft mutation (`Write`/`Edit`) triggers Review round 1/2.
3. `[TASK:escalated]` stops cleanly; explicit `继续整改` re-arms `S1/exec`.
4. L1 edit during Review round 1/2 enforces round 2/2 independent verification; zero-edit `[TASK:passed]` completes `S1/passed`.
5. Lifecycle transition (`saved` / `in_progress`) clears stale draft-stage gate metadata.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from workbench_checks import workbench_page


def _write_transcript(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def _wait_workflow(
    client: httpx.Client,
    slug: str,
    *,
    expected_task: str,
    expected_round: int | None = None,
    timeout: float = 5.0,
) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        last = client.get(f"/api/specs/{slug}/workflow").json()
        if last.get("task") == expected_task and (
            expected_round is None or last.get("review_round") == expected_round
        ):
            return last
        time.sleep(0.05)
    raise AssertionError(
        f"Workflow for {slug} did not reach task={expected_task!r} round={expected_round!r}: {last}"
    )


def test_spec_workflow_e2e_no_premature_review_escalation_rearm_and_pass(live_workbench) -> None:
    tp_dir = live_workbench.output_dir / "e2e-transcripts"
    tp = tp_dir / "spec-e2e.jsonl"

    with httpx.Client(base_url=live_workbench.base_url, timeout=15.0) as client:
        slug = "e2e-wf-spec"
        assert (
            client.post(
                "/api/specs",
                json={
                    "slug": slug,
                    "project": "alpha-app",
                    "title": "Spec Workflow E2E",
                    "no_hooks": True,
                },
            ).status_code
            == 200
        )

        sess = client.post(f"/api/specs/{slug}/session", json={}).json()
        sid = sess["session_id"]

        # 1. Initial clarifying turn (no Write/Edit tool_use) -> MUST remain in S1/exec (no premature review)
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-1", "message": {"role": "user", "content": "帮我起草一个看板需求"}},
                {"type": "assistant", "uuid": "sa-1", "message": {"role": "assistant", "content": "请先确认 3 个边界问题"}},
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        wf = _wait_workflow(client, slug, expected_task="exec", expected_round=0)
        assert wf["wf"] == "S1"

        # 2. Human replies & agent writes draft -> enters S1/review(1/2)
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-2", "message": {"role": "user", "content": "按方案 A 写"}},
                {
                    "type": "assistant",
                    "uuid": "sa-2",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Write", "input": {"file_path": "e2e-wf-spec.md"}},
                            {"type": "text", "text": "已完成初稿落盘。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        wf = _wait_workflow(client, slug, expected_task="review", expected_round=1)
        assert wf["max_rounds"] == 2
        assert client.post(f"/api/specs/{slug}/status", json={"status": "saved"}).status_code == 409
        assert client.get(f"/api/specs/{slug}").json()["status"] == "draft"

        # 3. Review escalates -> terminal escalated
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-3", "message": {"role": "user", "content": "Review 1/2"}},
                {
                    "type": "assistant",
                    "uuid": "sa-3",
                    "message": {"role": "assistant", "content": "架构取舍需人工拍板\n[TASK:escalated]"},
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        wf = _wait_workflow(client, slug, expected_task="escalated")
        assert "escalated" in wf["gate_reason"]

        # A question cannot renew authorization. Explicit correction starts a new group.
        for prompt, expected in (("做到哪里了？", "escalated"), ("继续整改", "exec")):
            client.post(f"/api/sessions/{sid}/hook", json={
                "hook_event_name": "UserPromptSubmit", "session_id": "csid-spec-e2e", "prompt": prompt,
            }).raise_for_status()
            assert client.get(f"/api/specs/{slug}/workflow").json()["task"] == expected
        resumed = client.get(f"/api/specs/{slug}/workflow").json()
        assert resumed["review_round"] == 0 and not resumed["gate_reason"]

        # 5. Revised draft -> Review 1/2 -> L1 edit forces Review 2/2 -> zero-edit [TASK:passed] -> S1/passed
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-4", "message": {"role": "user", "content": "按精简方案修改"}},
                {
                    "type": "assistant",
                    "uuid": "sa-4",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "e2e-wf-spec.md"}},
                            {"type": "text", "text": "已按精简方案修订草稿。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_task="review", expected_round=1)
        from chain_checks import check_document_review, log
        from workbench_checks import cli
        removed = live_workbench.alpha_root / "removed-review.txt"
        removed.write_text("before", encoding="utf-8")
        first = cli(live_workbench, "review", "prompt", "spec", slug)
        assert first["scope"]["round"] == 1 and first["scope"]["full_read"]
        assert "本轮范围为完整复读" in first["prompt"]
        log(live_workbench, review=first["scope"])
        removed.unlink()
        document = client.get(f"/api/specs/{slug}").json()
        with Path(document["file_path"]).open("a", encoding="utf-8") as file:
            file.write("\n复核修订\n")
        (live_workbench.alpha_root / "outside-review.txt").write_text("extra", encoding="utf-8")

        # Round 1 edits doc and tries to self-pass -> gate rejects self-pass and advances to round 2/2
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-5", "message": {"role": "user", "content": "Review 1/2"}},
                {
                    "type": "assistant",
                    "uuid": "sa-5",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "e2e-wf-spec.md"}},
                            {"type": "text", "text": "补了一处边界。\n[TASK:passed]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        wf_r2 = _wait_workflow(client, slug, expected_task="review", expected_round=2)
        check_document_review(live_workbench, "spec", slug)
        assert "驳回自判" in wf_r2["gate_reason"]

        # Round 2 zero-edit [TASK:passed] -> S1/passed
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-6", "message": {"role": "user", "content": "Review 2/2"}},
                {
                    "type": "assistant",
                    "uuid": "sa-6",
                    "message": {"role": "assistant", "content": "复核确认零缺陷。\n[TASK:passed]"},
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-spec-e2e", "transcript_path": str(tp)},
        )
        wf_pass = _wait_workflow(client, slug, expected_task="passed")
        assert wf_pass["wf"] == "S1"

        # 6. Transition to saved clears stale draft fields
        assert client.post(f"/api/specs/{slug}/status", json={"status": "saved", "no_hooks": True}).status_code == 200
        wf_saved = client.get(f"/api/specs/{slug}/workflow").json()
        assert wf_saved["status"] == "saved"
        assert wf_saved["wf"] == ""
        assert wf_saved["task"] == "pending"
        assert wf_saved["gate_reason"] == ""
        assert wf_saved["last_verdict"] == ""


def test_draft_review_budget_ui(live_workbench, browser):

    with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
        draft_spec = client.post(
            "/api/specs",
            json={"slug": "e2e-draft-state", "project": "alpha-app", "title": "草稿状态机验证", "no_hooks": True},
        ).json()
    with workbench_page(live_workbench, browser) as page:
        draft_spec_card = page.locator('.spec-card[data-slug="e2e-draft-state"]')
        draft_spec_card.wait_for(state="visible", timeout=5_000)
        draft_spec_card.click()
        page.wait_for_selector(
            '#phases-stepper .feedback-banner[data-wf="S1"][data-task="exec"]',
            timeout=6_000,
        )
        page.locator('#terminal-tabs .term-tab[data-tab-kind="main"]').wait_for(
            state="visible", timeout=10_000
        )
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:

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
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Write", "input": {"file_path": "e2e-draft-state.md"}},
                                {"type": "text", "text": "草稿初版。\n[TASK:review]"},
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
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d2",
                        "message": {"role": "assistant", "content": "继续修订。\n[TASK:review]\n[NEXT_CMD] 补充暂停后的操作说明"},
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
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "e2e-d3",
                        "message": {"role": "assistant", "content": "仍有分歧。\n[TASK:review]\n[NEXT_CMD] 核实恢复时已有提交"},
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
            '#phases-stepper .feedback-banner[data-wf="S1"][data-task="max_rounds"]',
            timeout=6_000,
        )


def test_missing_recovery_case_recheck(probe_workbench):
    """Use an exact fixture comparison as the offline reviewer, never a production language heuristic."""
    from chain_checks import hook, inputs, log, wait_for, workflow
    from workbench_checks import cli

    hub = probe_workbench
    slug = "recovery"
    rule = "压缩重复背景，逐项保留已确认场景的条件与结果"
    proposal = cli(hub, "pref", "suggest", hub.spec_slug, "--topic", "完整落盘", "--scope", "spec",
                   "--previous", "只写摘要", "--rule", rule, "--exception", "临时摘要",
                   "--evidence", "甲项目两次漏项")
    cli(hub, "new", slug, "--project", "unrelated-proj")
    url = "/api/specs/" + slug
    cases = ["断网时保留草稿", "授权过期时重新登录", "冲突时显示双方差异",
             "误关窗口时恢复进度", "主动暂停时保持停止"]
    with httpx.Client(base_url=hub.base_url, timeout=15) as client:
        decisions = "/api/reviewer/decisions"
        version = client.get(decisions).raise_for_status().json()["version"]
        client.post(decisions, json={"version": version, "decisions": [
            {"id": proposal["id"], "action": "accept", "rule": rule, "local": False}
        ]}).raise_for_status()
        path = Path(client.get(url).raise_for_status().json()["file_path"])
        sid = client.post(url + "/session", json={}).raise_for_status().json()["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        transcript = hub.output_dir / "discussion.jsonl"
        records = [{"type": "user", "uuid": "confirmed", "message": {
            "role": "user", "content": "已确认：\n" + "\n".join(cases)}}]

        def respond(name, message, edited=False):
            blocks = [{"type": "text", "text": message}]
            if edited:
                blocks.insert(0, {"type": "tool_use", "name": "Edit", "input": {"file_path": str(path)}})
            records.append({"type": "assistant", "uuid": name, "message": {"role": "assistant", "content": blocks}})
            _write_transcript(transcript, records)
            hook(hub, client, sid, transcript_path=str(transcript), last_assistant_message=message).raise_for_status()

        def request(text):
            records.append({"type": "user", "uuid": "user-" + str(len(records)),
                            "message": {"role": "user", "content": text}})
            response = hook(hub, client, sid, "UserPromptSubmit", prompt=text).raise_for_status().json()
            context = response["hook_output"]["hookSpecificOutput"]["additionalContext"]
            assert rule in context and "甲项目两次漏项" not in context

        def review(number):
            command = "spechub review prompt spec " + slug
            def dispatched():
                lines = [line for line in inputs(hub, sid) if command in line]
                return lines if len(lines) >= number else None

            lines = wait_for(dispatched)
            assert len(lines) == number
            request(lines[-1])
            report = cli(hub, "review", "prompt", "spec", slug)
            assert report["scope"]["round"] == number
            assert rule in report["prompt"] and "甲项目两次漏项" not in report["prompt"]
            original = json.loads(transcript.read_text(encoding="utf-8").splitlines()[0])
            confirmed = original["message"]["content"].splitlines()[1:]
            draft = client.get(url).raise_for_status().json()["content"]
            assert draft == path.read_text(encoding="utf-8")
            missing = [case for case in confirmed if case not in draft.splitlines()]
            log(hub, review=number, missing=missing, scope=report["scope"])
            return missing, report["scope"]

        request("简洁地整理一下")
        with path.open("a", encoding="utf-8") as file:
            file.write("\n## 恢复行为\n" + "\n".join(cases[:-1]) + "\n")
        respond("delivery", "初稿已写入\n[TASK:review]", edited=True)
        missing, first = review(1)
        assert first["full_read"] and missing == [cases[-1]]
        with path.open("a", encoding="utf-8") as file:
            file.write(missing[0] + "\n")
        respond("repair", "补回遗漏场景\n[TASK:review]\n[NEXT_CMD] 仅复核：核对" + missing[0], edited=True)
        assert workflow(hub, client, slug)["task"] == "review"
        remaining, second = review(2)
        assert not remaining and missing[0] in second["issues"] and "/@spec" in second["changed"]
        completed = path.read_bytes()
        respond("recheck", "[TASK:passed]")
        state = workflow(hub, client, slug)
        assert (state["task"], state["review_round"], state["status"]) == ("passed", 2, "draft")
        request("这次只给我一段会前摘要")
        respond("summary", "五种恢复情况已确认，主动暂停后保持停止。")
        assert path.read_bytes() == completed
        items = client.get(decisions).raise_for_status().json()["items"]
        assert [(r["id"], r["state"]) for r in items] == [(proposal["id"], "active")]
        assert workflow(hub, client, slug)["task"] == "passed"
