"""Real-process E2E tests for Spec drafting workflow automation against live `spechub ui`.

Verifies the full Spec domain (`S1`) automation contract:
1. Clarifying turn without file mutations stays in `exec` (never prematurely triggers Spec Review).
2. Draft mutation (`Write`/`Edit`) triggers Review round 1/2.
3. `[TASK:escalated]` stops cleanly; a subsequent human `UserPromptSubmit` re-arms `S1/exec`.
4. L1 edit during Review round 1/2 enforces round 2/2 independent verification; zero-edit `[TASK:passed]` completes `S1/passed`.
5. Lifecycle transition (`saved` / `in_progress`) clears stale draft-stage gate metadata.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx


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
                            {"type": "text", "text": "已完成初稿落盘。"},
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

        # 4. Human replies in terminal -> UserPromptSubmit re-arms workflow back to S1/exec
        #    (wait briefly so delayed auto-inject from step 2 finishes first, then send human prompt)
        time.sleep(0.35)
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "UserPromptSubmit", "session_id": "csid-spec-e2e"},
        )
        # Send one more in case the first consumed the auto-inject counter from step 2
        wf_cur = client.get(f"/api/specs/{slug}/workflow").json()
        if wf_cur["task"] == "escalated":
            client.post(
                f"/api/sessions/{sid}/hook",
                json={"hook_event_name": "UserPromptSubmit", "session_id": "csid-spec-e2e"},
            )
        wf = _wait_workflow(client, slug, expected_task="exec", expected_round=0)
        assert wf["gate_reason"] == ""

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
                            {"type": "text", "text": "已按精简方案修订草稿。"},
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
        assert "驳回自判" in wf_r2["gate_reason"]

        # Round 2 zero-edit [TASK:passed] -> S1/passed
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "su-6", "message": {"role": "user", "content": "Review 2/2"}},
                {
                    "type": "assistant",
                    "uuid": "sa-6",
                    "message": {"role": "assistant", "content": "通读确认零缺陷。\n[TASK:passed]"},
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
