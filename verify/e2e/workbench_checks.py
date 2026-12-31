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
def workbench_page(live_workbench, browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = None
    try:
        page = context.new_page()
        page.set_default_timeout(10000)
        with observe_page(page):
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
def observe_page(page):
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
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
    from spec_hub.workbench.sessions import _claude_project_slug

    transcript = instance.output_dir / "profile/.claude/projects" / _claude_project_slug(tab["cwd"])
    # The profile path and encoded cwd both include the full evidence directory.
    if sys.platform == "win32" and len(str(transcript)) >= 248:
        transcript = Path("\\\\?\\" + str(transcript))
    transcript.mkdir(parents=True, exist_ok=True)
    (transcript / f"{sid}.jsonl").write_text('{"type":"user","message":{"content":"probe"}}\n')
    client.post(f"/api/sessions/{tab['session_id']}/hook", json={
        "hook_event_name": "SessionStart", "session_id": sid,
    }).raise_for_status()
