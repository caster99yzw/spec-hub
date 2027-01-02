"""Public CLI and browser observations shared by independent E2E cases."""
import json
import os
import subprocess
import socket
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import uvicorn


def cli(instance, *args, cwd=None, error=False, raw=False, env=None):
    """Run each read in a fresh process, keeping a per-instance evidence trail."""
    command = [sys.executable, "-m", "spec_hub.cli", "--data-dir", str(instance.data_dir), *map(str, args)]
    if not raw:
        command.append("--json")
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        command, cwd=cwd or root, encoding="utf-8", capture_output=True, timeout=20,
        env={**os.environ, "PYTHONPATH": str(root), **instance_env(instance), **(env or {})},
    )
    with (instance.output_dir / "cli.jsonl").open("a", encoding="utf-8") as log:
        print(json.dumps({"args": command[5:], "exit": result.returncode, "stdout": result.stdout,
                          "stderr": result.stderr}, ensure_ascii=False), file=log)
    assert (result.returncode != 0) == error, (args, result.stderr, result.stdout)
    if raw:
        return result.stdout.strip()
    data = json.loads(result.stdout)
    if error:
        assert data["ok"] is False and data["error"]
    return data


def instance_env(instance):
    return {
        "SPECHUB_DATA_DIR": str(instance.data_dir),
        "SPECHUB_PREFERENCES_DIR": str(instance.data_dir / "preferences"),
    }


@contextmanager
def workbench_page(live_workbench, browser, *, expected_console_errors=()):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = None
    try:
        page = context.new_page()
        page.set_default_timeout(10000)
        with observe_page(page, expected_console_errors=expected_console_errors):
            page.goto(live_workbench.base_url, wait_until="networkidle")
            yield page
    except Exception:
        from playwright.sync_api import Error as PlaywrightError

        if page is not None and not page.is_closed():
            try:
                page.screenshot(path=str(live_workbench.screenshots_dir / "failure.png"), timeout=3000)
                lines = page.evaluate("""() => Object.values(state.termPool).map(entry => {
                    const buf = entry.term.buffer.active;
                    return Array.from({length: buf.length}, (_, i) => {
                        const line = buf.getLine(i);
                        return [line.isWrapped, line.translateToString(false)];
                    });
                })""")
                (live_workbench.output_dir / "failure-terminal.txt").write_text(repr(lines), encoding="utf-8")
            except (PlaywrightError, OSError):
                pass  # Preserve the original test failure if the browser is unhealthy.
        raise
    finally:
        context.close()


@contextmanager
def observe_page(page, *, expected_console_errors=()):
    # Expose diagnostics only to Playwright, using the same module URLs as the page.
    page.add_init_script("""document.addEventListener("DOMContentLoaded", async () => {
        const entry = document.querySelector('script[type="module"][src*="/static/app.js"]');
        if (!entry) return;
        const version = new URL(entry.src).search;
        const {state} = await import("/static/core/state.js" + version);
        const {disposeTerminal} = await import("/static/features/terminal.js" + version);
        Object.assign(window, {state, disposeTerminal});
    })""")
    errors = []
    console_errors = []
    page.on("console", lambda msg: console_errors.append((msg.location["url"], msg.text)) if msg.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.status >= 500 else None)
    yield
    # Closing Chromium with live ConPTY sockets can reset the Windows server transport.
    page.wait_for_function("""() => Object.values(state.termPool).every(
        entry => entry.ws?.readyState !== WebSocket.CONNECTING)""")
    sockets = page.evaluate_handle("""() => {
        const sockets = Object.values(state.termPool).map(entry => entry.ws).filter(Boolean);
        Object.keys(state.termPool).forEach(disposeTerminal);
        return sockets;
    }""")
    try:
        page.wait_for_function("sockets => sockets.every(ws => ws.readyState === WebSocket.CLOSED)", arg=sockets)
    finally:
        sockets.dispose()
    assert not errors, errors
    assert console_errors == list(expected_console_errors), console_errors


@contextmanager
def agent_page(app, browser):
    with serve_app(app) as port:
        page = browser.new_page(viewport={"width": 1350, "height": 850})
        try:
            page.set_default_timeout(7000)
            with observe_page(page):
                page.goto(f"http://127.0.0.1:{port}")
                yield page
        finally:
            page.close()


@contextmanager
def serve_app(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Codex test server failed to start")
                worker.join(timeout=0.05)
            yield port
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive(), "Codex test server failed to stop"


def record_transcript(instance, client, tab, sid):
    from spec_hub.runtime.claude_transcript import _claude_project_slug, _transcript_path

    project = instance.output_dir / "profile/.claude/projects" / _claude_project_slug(tab["cwd"])
    transcript = _transcript_path(project / f"{sid}.jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type":"user","message":{"content":"probe"}}\n', encoding="utf-8")
    client.post(f"/api/sessions/{tab['session_id']}/hook", json={
        "hook_event_name": "SessionStart", "session_id": sid,
    }).raise_for_status()


def run_configured_hook(hub, client, session, *, python=sys.executable, package=None):
    sid = session["session_id"]
    probe = hub.data_dir / (sid + ".probe")
    deadline = time.monotonic() + 5
    while not probe.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    args = json.loads(probe.read_text("utf-8-sig"))["args"]
    settings = Path(args[args.index("--settings") + 1])
    hook = json.loads(settings.read_text("utf-8"))["hooks"]["PermissionRequest"][0]["hooks"][0]
    package = package or Path(__file__).resolve().parents[2] / "spec_hub"
    bridge = package / "runtime/hook_bridge.py"
    assert hook["command"] == f'"{python}" "{bridge}"'
    subprocess.run(
        [str(python), str(bridge)], cwd=hub.alpha_root, check=True, timeout=10,
        input=b'{"hook_event_name":"PermissionRequest","tool_name":"Read"}',
        env={**os.environ, "SPECHUB_HOOK_URL": f"{hub.base_url}/api/sessions/{sid}/hook"},
    )
    current = client.get(f"/api/specs/{hub.spec_slug}").raise_for_status().json()["session"]
    assert current["session_id"] == sid and current["status"] == "waiting" and current["active_tool"] == "Read"
    return settings
