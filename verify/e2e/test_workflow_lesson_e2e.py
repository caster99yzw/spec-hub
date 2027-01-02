"""Real-process E2E tests for Lesson distillation & 2-round Review automation against live `spechub ui`.

Verifies the full Lesson domain (`L1`) automation contract:
1. Two-round Lesson Review budget (`max_rounds = 2`):
   - Distill finishes -> enters `L1/review(1/2)`.
   - Round 1 L1 polish (`mutated=True`) + `[TASK:review]` -> advances to `L1/review(2/2)` (never stalls at max_rounds=1!).
   - Round 2 zero-edit `[TASK:passed]` -> automatically promotes `draft` ('提炼中') -> `saved` ('教训') and locks out new sessions.
2. Empty/smooth session path:
   - `[TASK:escalated]` stops cleanly in `draft` ('提炼中') without entering Review.
   - Discarding via `DELETE /api/specs/{slug}` physically removes the lesson file & DB row.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from workbench_checks import workbench_page

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths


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


def test_lesson_workflow_e2e_two_round_polish_promote_and_discard_empty(live_workbench) -> None:
    tp_dir = live_workbench.output_dir / "e2e-transcripts"
    svc = SpecService(resolve_paths(live_workbench.data_dir))

    with httpx.Client(base_url=live_workbench.base_url, timeout=15.0) as client:
        # Path A: Distill -> Round 1 L1 edit -> Round 2 zero-edit [TASK:passed] -> auto-promote to saved
        les_ok = svc.lessons.create(
            project_name="alpha-app",
            title="E2E 两轮 Review 自动升格教训",
            status="draft",
            trigger_scene="处理自动化 Review 轮次预算时",
            redlines="- 改过文档必须进入下一轮零改动复核。",
            pitfalls="- 轮次设为 1 导致 L1 修订后直接卡 max_rounds。",
        )
        slug_ok = les_ok["slug"]
        sess_ok = client.post(f"/api/specs/{slug_ok}/session", json={}).json()
        sid_ok = sess_ok["session_id"]

        tp_ok = tp_dir / "lesson-ok.jsonl"
        _write_transcript(
            tp_ok,
            [
                {"type": "user", "uuid": "lu-1", "message": {"role": "user", "content": "提炼教训"}},
                {
                    "type": "assistant",
                    "uuid": "la-1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Write", "input": {"file_path": f"{slug_ok}.md"}},
                            {"type": "text", "text": "已完成初版教训提炼。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid_ok}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-les-ok", "transcript_path": str(tp_ok)},
        )
        wf_r1 = _wait_workflow(client, slug_ok, expected_task="review", expected_round=1)
        from chain_checks import check_document_review, log
        from workbench_checks import cli
        removed = live_workbench.alpha_root / "removed-review.txt"
        removed.write_text("before", encoding="utf-8")
        first = cli(live_workbench, "review", "prompt", "lesson", slug_ok)
        assert first["scope"]["round"] == 1 and first["scope"]["full_read"]
        assert "本轮范围为完整复读" in first["prompt"]
        log(live_workbench, review=first["scope"])
        removed.unlink()
        document = client.get(f"/api/specs/{slug_ok}").json()
        with Path(document["file_path"]).open("a", encoding="utf-8") as file:
            file.write("\n复核修订\n")
        (live_workbench.alpha_root / "outside-review.txt").write_text("extra", encoding="utf-8")
        assert wf_r1["wf"] == "L1"
        assert wf_r1["max_rounds"] == 2

        # Round 1: L1 polish (mutated=True) -> [TASK:review] advances cleanly to round 2/2
        _write_transcript(
            tp_ok,
            [
                {"type": "user", "uuid": "lu-2", "message": {"role": "user", "content": "Lesson Review 1/2"}},
                {
                    "type": "assistant",
                    "uuid": "la-2",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": f"{slug_ok}.md"}},
                            {"type": "text", "text": "已完成 L1 精简。\n[TASK:review]\n[NEXT_CMD] 核对终稿零缺陷后通过"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid_ok}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-les-ok", "transcript_path": str(tp_ok)},
        )
        _wait_workflow(client, slug_ok, expected_task="review", expected_round=2)
        check_document_review(live_workbench, "lesson", slug_ok)

        # Round 2: zero-edit [TASK:passed] -> auto-promoted to saved & sessions locked out
        _write_transcript(
            tp_ok,
            [
                {"type": "user", "uuid": "lu-3", "message": {"role": "user", "content": "Lesson Review 2/2"}},
                {
                    "type": "assistant",
                    "uuid": "la-3",
                    "message": {"role": "assistant", "content": "终稿核验零缺陷。\n[TASK:passed]"},
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid_ok}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-les-ok", "transcript_path": str(tp_ok)},
        )
        _wait_workflow(client, slug_ok, expected_task="passed")
        doc_after = client.get(f"/api/specs/{slug_ok}").json()
        assert doc_after["status"] == "saved"
        assert client.post(f"/api/specs/{slug_ok}/session", json={}).status_code == 400

        # Path B: Smooth/empty session -> [TASK:escalated] stops cleanly -> physical DELETE discard
        les_empty = svc.lessons.create(
            project_name="alpha-app",
            title="E2E 顺风局空教训",
            status="draft",
            trigger_scene="提炼中",
            redlines="- （提炼中…）",
            pitfalls="- （提炼中…）",
        )
        slug_empty = les_empty["slug"]
        empty_file = Path(les_empty["file_path"])
        assert empty_file.is_file()

        sess_empty = client.post(f"/api/specs/{slug_empty}/session", json={}).json()
        tp_empty = tp_dir / "lesson-empty.jsonl"
        _write_transcript(
            tp_empty,
            [
                {"type": "user", "uuid": "eu-1", "message": {"role": "user", "content": "提炼教训"}},
                {
                    "type": "assistant",
                    "uuid": "ea-1",
                    "message": {"role": "assistant", "content": "源会话为顺风局，建议丢弃。\n[TASK:escalated]"},
                },
            ],
        )
        client.post(
            f"/api/sessions/{sess_empty['session_id']}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-les-empty", "transcript_path": str(tp_empty)},
        )
        wf_empty = _wait_workflow(client, slug_empty, expected_task="escalated")
        assert wf_empty["status"] == "draft"
        assert wf_empty["review_round"] == 0

        del_res = client.delete(f"/api/specs/{slug_empty}")
        assert del_res.status_code == 200
        assert not empty_file.exists()
        assert client.get(f"/api/specs/{slug_empty}").status_code == 404


def test_lesson_groups_and_promotion_ui(live_workbench, browser):


    svc = SpecService(resolve_paths(live_workbench.data_dir))
    saved_lesson = svc.lessons.create(
        project_name="alpha-app",
        title="E2E 已沉淀教训",
        status="saved",
        source_spec_slug=live_workbench.spec_slug,
        redlines="- 禁止在单测中直连生产数据目录",
        pitfalls="- 曾导致真实数据被污染",
        touched_paths=["spec_hub/database.py"],
    )
    draft_lesson = svc.lessons.create(
        project_name="alpha-app",
        title="E2E 提炼中教训",
        status="draft",
        source_spec_slug=live_workbench.spec_slug,
        redlines="- 提炼中的临时草稿",
        pitfalls="- 过程可见",
    )
    with workbench_page(live_workbench, browser) as page:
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
            '#phases-stepper .feedback-banner[data-wf="L1"][data-task="exec"]',
            timeout=6_000,
        )
        assert page.evaluate("state.selectedSpec.kind") == "lesson"
        assert page.evaluate("state.selectedSpec.status") == "draft"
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
                    "last_assistant_message": "教训提炼完成。\n[TASK:review]",
                },
            )
            les_wf = client.get(f"/api/specs/{draft_lesson['slug']}/workflow").json()
            assert (les_wf["wf"], les_wf["task"], les_wf["review_round"], les_wf["max_rounds"]) == ("L1", "review", 1, 2)
        page.wait_for_selector(
            '#phases-stepper .feedback-banner[data-wf="L1"][data-task="review"]',
            timeout=6_000,
        )
        assert "第 1/2 轮审查" in page.locator("#phases-stepper .feedback-banner").inner_text()
        page.wait_for_function(
            """(sid) => {
                const entry = typeof state !== 'undefined' && state.termPool && state.termPool[sid];
                if (!entry) return false;
                const buf = entry.term.buffer.active;
                let text = '';
                for (let i = 0; i < buf.length; i++) {
                    const line = buf.getLine(i);
                    // Preserve spaces at soft wraps, but keep separate commands on separate lines.
                    const wrapped = buf.getLine(i + 1)?.isWrapped;
                    if (line) text += line.translateToString(!wrapped) + (wrapped ? '' : '\\n');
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
            '#phases-stepper .feedback-banner[data-wf="L1"][data-task="passed"]',
            timeout=6_000,
        )
        assert page.evaluate("state.selectedSpec.status") == "saved"


@pytest.mark.parametrize("action", ["status", "archive"])
def test_visible_distill_first_request_after_restart(start_workbench, agent_bin, action):
    from chain_checks import hook, inputs, wait_for
    from workbench_checks import cli

    with start_workbench("restart", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        url = f"/api/specs/{hub.spec_slug}"
        sid = client.post(url + "/session", json={}).raise_for_status().json()["session_id"]
        for name in ("first", "second"):
            path = hub.output_dir / (name + ".jsonl")
            path.write_text("".join(json.dumps({
                "type": "user", "message": {"role": "user", "content": name + str(i)}
            }) + "\n" for i in range(4)), encoding="utf-8")
            hook(hub, client, sid, "SessionStart", session_id=name, transcript_path=str(path)).raise_for_status()

    with start_workbench("restart", restart=True, agent_bin=agent_bin) as hub, httpx.Client(
        base_url=hub.base_url
    ) as client:
        for phase, index in (("P1", 1), ("P1", 2), ("P2", 1)):
            cli(hub, "todo", "check", hub.spec_slug, phase, index)
        body = {"status": "done"} if action == "status" else {}
        client.post(f"{url}/{action}", json=body).raise_for_status()
        wait_for(lambda: client.get("/api/distiller/status").raise_for_status().json()["active_count"] == 0)
        drafts = client.get("/api/active-work").raise_for_status().json()["distilling"]
        assert len(drafts) == 1
        lesson = client.get("/api/specs/" + drafts[0]["slug"]).raise_for_status().json()
        lid = lesson["session"]["session_id"]
        hook(hub, client, lid, "SessionStart").raise_for_status()
        text = "".join(wait_for(lambda: inputs(hub, lid)))
        assert "first.jsonl" in text and "second.jsonl" in text
        assert [row["slug"] for row in cli(hub, "lesson", "list")] == [lesson["slug"]]


def test_offline_distill_outcomes(probe_workbench):
    from chain_checks import hook, offline_distill
    from workbench_checks import cli

    hub = probe_workbench
    with httpx.Client(base_url=hub.base_url) as client:
        sid = client.post(f"/api/specs/{hub.spec_slug}/session", json={}).raise_for_status().json()["session_id"]
        for name in ("short", "empty", "fail", "valid"):
            path = hub.output_dir / (name + ".jsonl")
            path.write_text("".join(json.dumps({
                "type": "user", "message": {"role": "user", "content": "case-" + name}
            }) + "\n" for _ in range(1 if name == "short" else 4)), encoding="utf-8")
            hook(hub, client, sid, "SessionStart", session_id=name, transcript_path=str(path)).raise_for_status()
        def run(name):
            result, = offline_distill(hub, hub.spec_slug, "--session", name)
            assert result["claude_session_id"] == name
            return result
        assert run("short")["reason"] == "too_short"
        assert run("empty")["reason"] == "NO_LESSON"
        failed = run("fail")
        assert failed["status"] == "failed" and failed["error"]
        assert not cli(hub, "lesson", "list")
        result = run("valid")
        assert result["status"] == "done" and run("valid")["idempotent"]
        row, = cli(hub, "lesson", "list")
        assert row["source_session_id"] == "valid" and row["code"] == result["lesson_code"]
        assert "retain evidence" in Path(result["file_path"]).read_text(encoding="utf-8")
