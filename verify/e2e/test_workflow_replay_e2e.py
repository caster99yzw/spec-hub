"""Persisted coding state and exactly-once injection across actual service restarts."""
import httpx
import pytest

from chain_checks import hook, inputs, turn, wait_for, workflow
from workbench_checks import cli


@pytest.mark.parametrize("terminal", ["review", "escalated", "max_rounds", "commit"])
def test_restart_and_duplicate_stop(start_workbench, agent_bin, terminal):
    with start_workbench("r", agent_bin=agent_bin) as hub, httpx.Client(base_url=hub.base_url) as client:
        slug = hub.spec_slug
        url = "/api/specs/" + slug
        for index in (1, 2):
            cli(hub, "todo", "check", slug, "P1", index)
        sid = client.post(url + "/dispatch-phase", json={"phase": "P1"}).raise_for_status().json()["session"]["session_id"]
        hook(hub, client, sid, "SessionStart").raise_for_status()
        wait_for(lambda: inputs(hub, sid))
        last = ("exec", "implemented", True)
        turn(hub, client, sid, *last).raise_for_status()
        wait_for(lambda: any("--round 1" in line for line in inputs(hub, sid)))
        count = 1
        if terminal in ("escalated", "commit"):
            command = ("git commit -m forbidden" if terminal == "commit"
                       else "修改 spec_hub/reviews/preferences/pref-code-health.md")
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
