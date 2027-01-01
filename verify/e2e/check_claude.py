"""Optional Windows Claude Code display check. No real API key or user profile."""
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from spec_hub.app import create_app
from spec_hub.config import resolve_paths
from workbench_checks import agent_page


class Messages(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        if not self.path.startswith("/v1/messages") or "count_tokens" in self.path:
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"input_tokens":10}')
            return
        req = json.loads(body)
        msg = dict(id="msg_local", type="message", role="assistant", model=req["model"],
                   stop_reason=None, stop_sequence=None, content=[], usage=dict(input_tokens=10, output_tokens=1))
        tools = [tool.get("name") for tool in req.get("tools", [])]
        ask = "Write" in tools and b"display check" in body and not self.server.received.is_set()
        args = dict(file_path=str(self.server.target), content="display")
        if ask:
            self.server.received.set()
        if not req.get("stream"):
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if ask:
                msg.update(content=[dict(type="tool_use", id="toolu_demo", name="Write", input=args)],
                           stop_reason="tool_use")
            else:
                msg.update(content=[dict(type="text", text="Display")], stop_reason="end_turn")
            self.wfile.write(json.dumps(msg).encode())
            return
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if not ask:
            self.wfile.write(b'event: error\ndata: {"type":"error","error":{"type":"invalid_request_error","message":"unexpected turn"}}\n\n')
            return
        events = [
            ("message_start", dict(message=msg)),
            ("content_block_start", dict(index=0, content_block=dict(type="tool_use", id="toolu_demo",
                                                                     name="Write", input={}))),
            ("content_block_delta", dict(index=0, delta=dict(type="input_json_delta", partial_json=json.dumps(args)))),
            ("content_block_stop", dict(index=0)),
            ("message_delta", dict(delta=dict(stop_reason="tool_use", stop_sequence=None), usage=dict(output_tokens=20))),
            ("message_stop", {}),
        ]
        for kind, data in events:
            self.wfile.write(f"event: {kind}\ndata: {json.dumps(dict(type=kind, **data))}\n\n".encode())


def test_claude_approval(native_project, browser, workbench_output_dir, monkeypatch):
    binary = shutil.which("claude.exe")
    if not binary:
        pytest.skip("Requires native Claude Code on PATH")
    out = workbench_output_dir
    monkeypatch.chdir(native_project)
    paths = [p for p in os.environ["PATH"].split(os.pathsep) if p and not shutil.which("codex", path=p)]
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(binary).parent), *paths]))
    for key in ["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_AUTOUPDATER", "DISABLE_TELEMETRY"]:
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "local-display-fixture")
    profile = Path.home() / ".claude.json"
    assert profile.parent.resolve() == (out / "profile").resolve()
    # Use the isolated user's standard ~/.claude.json, shared with the workbench.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    profile.write_text(json.dumps(dict(hasCompletedOnboarding=True, theme="light")), encoding="utf-8")
    config = profile.parent / ".claude"
    config.mkdir(exist_ok=True)
    (config / "settings.json").write_text(json.dumps({
        "permissions": {"defaultMode": "default", "ask": ["Write"]},
    }), encoding="utf-8")
    (out / "version.txt").write_bytes(subprocess.check_output([binary, "--version"], timeout=15))
    with ThreadingHTTPServer(("127.0.0.1", 0), Messages) as server:
        server.target = native_project / "appearance.txt"
        server.received = threading.Event()
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            app = create_app(resolve_paths(out / "data"))
            service = app.state.service
            service.projects.register("demo", str(native_project))
            doc = native_project / "demo.md"
            doc.write_text("# Display check\n", encoding="utf-8")
            service.register_spec(doc, project_name="demo", slug="demo", status="saved", no_hooks=True)
            with agent_page(app, browser) as page:
                page.click('[data-slug="demo"]')
                page.click("#btn-toggle-agent")
                page.wait_for_selector(".xterm-screen")
                page.evaluate("""window.visibleTerminal = () => {
                  const buf = state.termPool[state.activeSessionId].term.buffer.active
                  return Array.from({length:buf.length}, (_,i) => buf.getLine(i).translateToString(true)).join('\\n')
                }""")
                try:
                    page.wait_for_function("() => visibleTerminal().includes('❯')", timeout=25000)
                    page.click(".xterm-screen")
                    page.keyboard.type("display check", delay=90)
                    page.wait_for_function("() => visibleTerminal().includes('display check')")
                    page.keyboard.press("Enter")
                    page.wait_for_function("""() => visibleTerminal().includes('appearance.txt')
                        && visibleTerminal().includes('Yes')""", timeout=20000)
                    assert server.received.is_set()
                finally:
                    page.screenshot(path=out / "claude-light.png")
                session = page.evaluate("state.activeSessionId")
                page.click("#btn-agent-settings")
                page.check('#appearance [value="dark"]')
                page.keyboard.press("Escape")
                page.screenshot(path=out / "claude-dark.png")
                assert page.evaluate("state.activeSessionId") == session
                assert "appearance.txt" in page.evaluate("visibleTerminal()")
                assert "Yes" in page.evaluate("visibleTerminal()")
                assert not server.target.exists()
                app.state.sessions.stop_session(session)
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()
