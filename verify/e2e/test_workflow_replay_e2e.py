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
        last = ("exec", "implemented", True)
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
        turn(hub, client, sid, "exec", "implemented", True).raise_for_status()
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
        hook(hub, client, sid, **payload).raise_for_status()
        assert workflow(hub, client, slug)["review_round"] == 3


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
        turn(hub, client, sid, "implementation", "changed", True).raise_for_status()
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
