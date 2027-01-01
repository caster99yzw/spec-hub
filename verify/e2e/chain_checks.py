"""Observations shared by offline workflow, intake and publication cases."""
import json
import time
from pathlib import Path


def wait_for(read, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        result = read()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {read}")
        time.sleep(0.1)


def log(hub, **entry):
    with (hub.output_dir / "chain.jsonl").open("a", encoding="utf-8") as file:
        print(json.dumps(entry, ensure_ascii=False), file=file)


def workflow(hub, client, slug):
    state = client.get(f"/api/specs/{slug}/workflow?include_events=true").raise_for_status().json()
    log(hub, workflow=state)
    return state


def hook(hub, client, sid, event="Stop", **kwargs):
    body = {"hook_event_name": event, "session_id": "offline-" + sid, **kwargs}
    response = client.post(f"/api/sessions/{sid}/hook", json=body)
    log(hub, sid=sid, hook=body, status=response.status_code, result=response.text)
    return response


def turn(hub, client, sid, name, text, edited=False):
    transcript = hub.output_dir / (name + ".jsonl")
    content = [{"type": "text", "text": text}]
    if edited:
        content.insert(0, {"type": "tool_use", "name": "Edit", "input": {"file_path": "feature.py"}})
    transcript.write_text(json.dumps({
        "type": "assistant", "uuid": name, "message": {"role": "assistant", "content": content},
    }) + "\n", encoding="utf-8")
    return hook(hub, client, sid, transcript_path=str(transcript), last_assistant_message=text)


def inputs(hub, sid):
    path = hub.data_dir / (sid + ".inputs")
    return path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []


def offline_distill(hub, slug, *options):
    from workbench_checks import cli

    directory = hub.output_dir / "bin"
    assert (directory / "claude.exe").is_file()
    return cli(hub, "lesson", "distill", slug, *options, cwd=directory, env={
        "PATH": str(directory), "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
    })["results"]


def plugin(hub, events, *, items=(), required=(), name="observe"):
    root = hub.output_dir / name
    root.mkdir(exist_ok=True)
    manifest = {
        "name": name, "version": "1.0.0", "required_env": list(required),
        "hooks": [
            {"event": event, "command": ["{python}", "{plugin_dir}/observe.py"],
             "timeout_seconds": 1 if policy == "timeout" else 10,
             "on_error": "block" if policy == "block" else "warn"}
            for event, policy in events.items()
        ],
    }
    for filename, data in [("plugin", manifest), ("items", items), ("policy", events)]:
        (root / (filename + ".json")).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (root / "observe.py").write_text("""
import json
import sys
import time
from pathlib import Path

root = Path(__file__).parent
payload = json.load(sys.stdin)
event = payload["event"]
with (root / "calls.jsonl").open("a", encoding="utf-8") as stream:
    print(json.dumps(payload, ensure_ascii=False), file=stream)
policy = json.loads((root / "policy.json").read_text(encoding="utf-8"))[event]
if policy == "timeout":
    time.sleep(10)
if policy == "invalid":
    print("{")
elif policy in ("block", "warn") or payload.get("spec", {}).get("title") == "reject-me":
    print(json.dumps({"ok": False, "message": "synthetic failure"}))
elif event == "intake_pull":
    print(json.dumps({"ok": True, "cursor": "page-1",
                      "items": json.loads((root / "items.json").read_text(encoding="utf-8"))}))
else:
    print(json.dumps({"ok": True, "ext_data": {"observed": event},
                      "ext_links": [{"label": "case", "url": "https://example.invalid/case"}],
                      "env": {"PROBE_PLUGIN": "injected", "SPECHUB_DATA_DIR": "forbidden"}}))
""", encoding="utf-8")
    return root


def calls(root):
    path = Path(root) / "calls.jsonl"
    return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def check_document_review(hub, domain, slug):
    from workbench_checks import cli

    prompt = ("review", "prompt", domain, slug)
    second = cli(hub, *prompt)
    scope = second["scope"]
    log(hub, review=scope)
    assert scope["round"] == 2 and not scope["full_read"]
    assert {"/@spec", "outside-review.txt", "removed-review.txt"} <= set(scope["changed"])
    assert "本轮范围为仅增量复审" in second["prompt"]
    assert "outside-review.txt" in second["prompt"]
    pref = hub.data_dir / "preferences/pref-document-check.md"
    with pref.open("x", encoding="utf-8") as file:
        file.write(f"---\nid: pref-document-check\ntitle: Fixture\nscope: {domain}\n---\n\n- **Rule**: changed")
    try:
        fallback = cli(hub, *prompt)
        scope = fallback["scope"]
        log(hub, review=scope)
        assert scope["round"] == 2 and scope["full_read"] and scope["rules_changed"]
        assert "/@preference/pref-document-check" in scope["changed"]
        assert "本轮范围为完整复读" in fallback["prompt"] and "通读" in fallback["prompt"]
    finally:
        pref.unlink()
