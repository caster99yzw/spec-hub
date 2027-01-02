"""Real-process E2E tests for Coding workflow automation against live `spechub ui`.

Verifies the full Coding domain (`P1..Pn`) automation contract:
1. Dispatching P1 starts `P1/exec`; Stop transitions `P1/review(1/3)`.
2. L2 safety gate blocks forbidden `[NEXT_CMD]` (e.g. `git commit` / editing preferences) -> `escalated`.
3. explicit `继续整改` re-arms `P1/exec`, and clean `[TASK:passed]` advances with prior authorization `P1 -> P2/exec`.
4. Final phase `P2` passing with no remaining phases settles cleanly at `P2/passed`.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
from workbench_checks import cli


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
    expected_wf: str,
    expected_task: str,
    expected_round: int | None = None,
    timeout: float = 5.0,
) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        last = client.get(f"/api/specs/{slug}/workflow").json()
        if (
            last.get("wf") == expected_wf
            and last.get("task") == expected_task
            and (expected_round is None or last.get("review_round") == expected_round)
        ):
            return last
        time.sleep(0.05)
    raise AssertionError(
        f"Workflow for {slug} did not reach wf={expected_wf!r} task={expected_task!r} round={expected_round!r}: {last}"
    )


def test_coding_workflow_e2e_l2_gate_rearm_and_auto_advance_phases(live_workbench) -> None:
    tp_dir = live_workbench.output_dir / "e2e-transcripts"
    tp = tp_dir / "coding-e2e.jsonl"

    with httpx.Client(base_url=live_workbench.base_url, timeout=15.0) as client:
        slug = "e2e-wf-coding"
        content = (
            "# Coding Workflow E2E\n\n"
            "> 状态：已定稿（saved） · 创建于 2026-12-25\n"
            "> 项目：alpha-app\n\n"
            "## 阶段计划\n\n"
            "### P1：核心实现\n"
            "- [ ] 完成模块 A\n\n"
            "### P2：集成验收\n"
            "- [ ] 补齐测试\n"
        )
        created = client.post(
            "/api/specs",
            json={
                "slug": slug,
                "project": "alpha-app",
                "title": "Coding Workflow E2E",
                "no_hooks": True,
            },
        )
        assert created.status_code == 200
        Path(created.json()["file_path"]).write_text(content, encoding="utf-8")
        # Trigger mtime sync so phases (P1, P2) are indexed
        assert client.get(f"/api/specs/{slug}/phases").status_code == 200

        # 1. Dispatch P1 -> P1/exec
        disp = client.post(f"/api/specs/{slug}/dispatch-phase", json={"phase": "P1"}).json()
        sid = disp["session"]["session_id"]
        assert disp["workflow"]["wf"] == "P1"
        assert disp["workflow"]["task"] == "exec"

        # 2. P1 finishes exec -> enters P1/review(1/3)
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-1", "message": {"role": "user", "content": "实现 P1"}},
                {
                    "type": "assistant",
                    "uuid": "ca-1",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}},
                            {"type": "text", "text": "P1 已实现并通过单测。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_wf="P1", expected_task="review", expected_round=1)

        prompt = ("review", "prompt", "coding", slug, "--phase", "P1")
        first = cli(live_workbench, *prompt, "--round", 1)
        assert first["scope"]["snapshot_available"]
        assert first["scope"]["round"] == 1
        cli(live_workbench, *prompt, "--round", 2, error=True)
        (live_workbench.alpha_root / "README.md").write_text("first fix", encoding="utf-8")
        (live_workbench.beta_root / "新增.md").write_text("nested", encoding="utf-8")
        assert cli(live_workbench, *prompt)["scope"]["round"] == 1
        assert cli(live_workbench, "review", "record", slug, "--phase", "P1", "--round", 1,
                   "--issues", "核对文档", "--evidence", "检查 README.md 通过")["ok"]
        _write_transcript(tp, [
            {"type": "user", "uuid": "cu-fix", "message": {"role": "user", "content": "Review 1/3"}},
            {"type": "assistant", "uuid": "ca-fix", "message": {
                "role": "assistant", "content": "[TASK:review]\n[NEXT_CMD] 复核修订"}},
        ])
        client.post(f"/api/sessions/{sid}/hook", json={
            "hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp),
        })
        _wait_workflow(client, slug, expected_wf="P1", expected_task="review", expected_round=2)
        # A real agent emits UserPromptSubmit for the extra auto-injected round.
        client.post(f"/api/sessions/{sid}/hook", json={
            "hook_event_name": "UserPromptSubmit", "session_id": "csid-coding-e2e",
        }).raise_for_status()
        second = cli(live_workbench, *prompt)
        assert second["scope"]["changed"] == [".xbd/repos/beta-lib/新增.md", "README.md"]
        assert second["scope"]["matches_report"]
        assert "核对文档" in second["prompt"] and "检查 README.md 通过" in second["prompt"]
        assert second["scope"]["rules_changed"] and second["scope"]["full_read"]
        assert "完整复读" in second["prompt"]
        (live_workbench.beta_root / "README.md").write_text("second fix", encoding="utf-8")
        assert not cli(live_workbench, *prompt)["scope"]["matches_report"]

        # 3. Review emits forbidden L2 [NEXT_CMD] (`git commit`) -> blocked into P1/escalated
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-2", "message": {"role": "user", "content": "Review 2/3"}},
                {
                    "type": "assistant",
                    "uuid": "ca-2",
                    "message": {
                        "role": "assistant",
                        "content": "准备提交。\n[TASK:review]\n[NEXT_CMD] git commit -m auto",
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        wf_blk = _wait_workflow(client, slug, expected_wf="P1", expected_task="escalated")
        assert "L2 门禁拦截" in wf_blk["gate_reason"]

        # A question cannot renew authorization. Explicit correction starts a new group.
        assert client.post(f"/api/specs/{slug}/workflow/control", json={
            "session_id": sid, "version": wf_blk["version"], "action": "resume",
        }).status_code == 409
        for prompt, expected in (("做到哪里了？", "escalated"), ("继续", "escalated"), ("继续整改", "exec")):
            client.post(f"/api/sessions/{sid}/hook", json={
                "hook_event_name": "UserPromptSubmit", "session_id": "csid-coding-e2e", "prompt": prompt,
            }).raise_for_status()
            assert client.get(f"/api/specs/{slug}/workflow").json()["task"] == expected
        resumed = client.get(f"/api/specs/{slug}/workflow").json()
        assert resumed["review_round"] == 0 and not resumed["gate_reason"]

        # 5. Zero-mutation turn during P1 exec (e.g. discussion/background task) stays in P1/exec!
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-3a", "message": {"role": "user", "content": "先查一下后台任务状态"}},
                {"type": "assistant", "uuid": "ca-3a", "message": {"role": "assistant", "content": "后台任务仍在运行中。"}},
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        wf_nomut = _wait_workflow(client, slug, expected_wf="P1", expected_task="exec", expected_round=0)
        assert "未修改文件" in wf_nomut["last_message"]

        # Authorize exactly one successor, independently of the phase result.
        url = f"/api/specs/{slug}"
        client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()
        doc = client.get(url).raise_for_status().json()
        client.post(url + "/workflow/control", json={
            "action": "schedule", "session_id": sid, "version": doc["workflow"]["version"],
            "name": "P2", "content": doc["content"],
        }).raise_for_status()
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-3", "message": {"role": "user", "content": "继续复验，不要提交"}},
                {
                    "type": "assistant",
                    "uuid": "ca-3",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "a.py"}},
                            {"type": "text", "text": "已按要求修改并复验。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_wf="P1", expected_task="review", expected_round=1)

        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-4", "message": {"role": "user", "content": "Review 1/3"}},
                {"type": "assistant", "uuid": "ca-4", "message": {"role": "assistant", "content": "P1 零缺陷。\n[TASK:passed]"}},
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_wf="P2", expected_task="exec", expected_round=0)

        client.post(url + "/todos/P2/1", json={"checked": True}).raise_for_status()
        # 6. P2 exec with Edit -> review 1/3 -> [TASK:passed] -> settles at P2/passed (no P3)
        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-5", "message": {"role": "user", "content": "实现 P2"}},
                {
                    "type": "assistant",
                    "uuid": "ca-5",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": "b.py"}},
                            {"type": "text", "text": "P2 已完成。\n[TASK:review]"},
                        ],
                    },
                },
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_wf="P2", expected_task="review", expected_round=1)

        _write_transcript(
            tp,
            [
                {"type": "user", "uuid": "cu-6", "message": {"role": "user", "content": "Review 1/3"}},
                {"type": "assistant", "uuid": "ca-6", "message": {"role": "assistant", "content": "P2 全绿。\n[TASK:passed]"}},
            ],
        )
        client.post(
            f"/api/sessions/{sid}/hook",
            json={"hook_event_name": "Stop", "session_id": "csid-coding-e2e", "transcript_path": str(tp)},
        )
        _wait_workflow(client, slug, expected_wf="P2", expected_task="passed")


def test_review_changes_outside_previous_findings(live_workbench):
    from chain_checks import log

    hub = live_workbench
    doc = cli(hub, "show", hub.spec_slug)
    prompt = ("review", "prompt", "coding", hub.spec_slug, "--phase", "P1", "--series", "changes")
    root = hub.alpha_root
    extra = root / "outside.txt"
    extra.write_text("before", encoding="utf-8")
    first = cli(hub, *prompt, "--round", 1)
    assert first["scope"]["full_read"]
    with Path(doc["file_path"]).open("a", encoding="utf-8") as file:
        file.write("\ncentral draft fix\n")
    extra.rename(root / "renamed.txt")
    cli(hub, "review", "record", hub.spec_slug, "--phase", "P1", "--series", "changes",
        "--round", 1, "--issues", "previous issue", "--evidence", "fixture")
    (root / "unreported.txt").write_text("extra problem", encoding="utf-8")
    second = cli(hub, *prompt, "--round", 2)
    scope = second["scope"]
    log(hub, review=scope)
    assert not scope["full_read"] and not scope["matches_report"]
    assert "第 2 轮，仅增量复审。" in second["prompt"]
    assert {"/@spec", "outside.txt", "renamed.txt", "unreported.txt"} <= set(scope["changed"])
    assert "previous issue" in second["prompt"]
    nested = hub.beta_root / "README.md"
    original = nested.read_bytes()
    try:
        nested.write_bytes(original + b"\nChanged project rules\n")
        changed = cli(hub, *prompt, "--round", 2)["scope"]
        log(hub, review=changed)
        assert ".xbd/repos/beta-lib/README.md" in changed["changed"]
        assert changed["rules_changed"] and changed["full_read"]
        assert changed["round"] == 2
    finally:
        nested.write_bytes(original)
    pref = hub.data_dir / "preferences/pref-fixture.md"
    pref.write_text("---\nid: pref-fixture\ntitle: Fixture\nscope: coding\n---\n\n- **Rule**: changed", encoding="utf-8")
    third = cli(hub, *prompt, "--round", 3)
    log(hub, review=third["scope"])
    assert third["scope"]["rules_changed"] and third["scope"]["full_read"]
    assert "/@preference/pref-fixture" in third["scope"]["changed"]
    assert third["scope"]["round"] == 3
