"""Browser → WebSocket → Codex transport test using an isolated native CLI and a loopback model provider."""
import json
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import uvicorn

from spec_hub.agents import codex
from spec_hub.storage import resolve_paths
from spec_hub.workbench import create_app
from tests.fakes import FakeRpc


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['content-length']))
        self.server.requests.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        answer = "hello\n[TASK:passed]"
        item = {
            "type": "message", "id": "msg_demo", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": answer, "annotations": []}],
        }
        response = {
            "id": "resp_demo", "object": "response", "status": "completed",
            "output": [item], "created_at": 1, "model": "gpt-5.2",
        }
        events = [
            ("response.created", {"response": {**response, "output": [], "status": "in_progress"}}),
            ("response.output_item.added", {"item": {**item, "content": []}, "output_index": 0}),
            ("response.output_text.delta", {"delta": answer, "item_id": item["id"],
                                            "output_index": 0, "content_index": 0}),
            ("response.output_item.done", {"item": item, "output_index": 0}),
            ("response.completed", {"response": response}),
        ]
        for kind, data in events:
            payload = json.dumps({"type": kind, **data})
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())


@pytest.fixture
def local_provider(workbench_output_dir, monkeypatch):
    if not shutil.which("codex"):
        pytest.skip("Requires Codex CLI")
    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.requests = []
    threading.Thread(target=s.serve_forever, daemon=True).start()
    home = workbench_output_dir / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_THREAD_ID", "CODEX_CI"):
        monkeypatch.delenv(key, raising=False)
    (home/'config.toml').write_text(f"""check_for_update_on_startup = false
    sandbox_mode = "read-only"
    model_provider = "localtest"
    model = "gpt-5.2"
    [windows]
    sandbox = "unelevated"
    [model_providers.localtest]
    name="localtest"
    base_url="http://127.0.0.1:{s.server_port}/v1"
    wire_api="responses"
    """)

    try:
        yield s
    finally:
        s.shutdown()
        s.server_close()


def test_agent_settings_and_codex_terminal(tmp_path, browser, workbench_output_dir, monkeypatch, local_provider):
    monkeypatch.delenv("SPECHUB_PTY_CMD", raising=False)
    monkeypatch.setattr(codex, "Rpc", FakeRpc)
    app = create_app(resolve_paths(workbench_output_dir / "agents-data"))
    root = tmp_path / "agents-repo"
    root.mkdir(exist_ok=True)
    app.state.service.add_project("demo", str(root))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        page = browser.new_page(viewport={"width": 1350, "height": 850})
        page.set_default_timeout(7000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            page.goto(f"http://127.0.0.1:{port}")
            page.click("#btn-agent-settings")
            page.get_by_label("全局默认 Agent", exact=True).select_option("codex")
            model = page.get_by_label("全局默认 模型", exact=True)
            effort = page.get_by_label("全局默认 Effort", exact=True)
            expected = ["test"] + [f"test-{i}" for i in range(2, 10)]

            def check_catalog(picker):
                options = picker.locator("optgroup option")
                options.nth(8).wait_for(state="attached")
                assert options.evaluate_all("opts => opts.map(o => o.value)") == expected

            check_catalog(model)
            model.select_option("test")
            effort.select_option("ultra")
            check_catalog(model)
            model.select_option("test-9")
            assert effort.input_value() == ""
            effort.select_option("low")
            check_catalog(model)
            model.select_option("test")
            effort.select_option("ultra")
            page.click("#agent-settings summary")
            override = page.get_by_label("Verify 验证 模型", exact=True)
            override.select_option("test-4")
            check_catalog(override)
            page.screenshot(path=str(workbench_output_dir / "agents.png"))
            page.click("#agent-form button[type=submit]")
            page.wait_for_selector("#agent-settings", state="hidden")
            page.click("#btn-agent-settings")
            check_catalog(model)
            assert model.input_value() == "test"
            assert override.input_value() == "test-4"
            check_catalog(override)
            model.select_option("@custom")
            page.get_by_label("全局默认 自定义模型", exact=True).fill("custom-test")
            check_catalog(model)
            page.keyboard.press("Escape")
            page.click("#btn-create-spec")
            temporary = page.get_by_label("本次会话 模型", exact=True)
            check_catalog(temporary)
            assert temporary.input_value() == "test"
            temporary.select_option("test-8")
            check_catalog(temporary)
            temporary.select_option("@custom")
            page.get_by_label("本次会话 自定义模型", exact=True).fill("gpt-5.2")
            page.get_by_label("本次会话 Effort", exact=True).select_option("high")
            page.select_option("#create-project", "demo")
            page.fill("#create-idea", "示例需求")
            page.click("#btn-launch-create")
            page.wait_for_selector(".xterm-screen")
            session = app.state.sessions.list_sessions()[0]
            live = app.state.sessions.get_session(session["session_id"])
            for _ in range(100):
                if live.prompt_submit_count >= 2 and live.status == "idle":
                    break
                page.wait_for_timeout(100)
            assert live.thread_id, str(live.snapshot_since(0))[-1100:]
            assert live.profile.effort == "high"
            assert local_provider.requests
            assert not page.locator("#codex-panel").count()
            if live.prompt_submit_count != 2:
                page.screenshot(path=str(workbench_output_dir / "review-stalled.png"))
            assert live.prompt_submit_count == 2, str(live.snapshot_since(0))[-900:]
            assert b"spechub review prompt" in b"".join(local_provider.requests)
            page.wait_for_timeout(300)
            page.locator(".xterm-screen").last.click()
            page.keyboard.type("native ping")
            page.wait_for_timeout(400)
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)
            for _ in range(40):
                if any(b"native ping" in body for body in local_provider.requests):
                    break
                page.wait_for_timeout(100)
            assert any(b"native ping" in body for body in local_provider.requests), str(live.snapshot_since(0))[-600:]
            page.screenshot(path=str(workbench_output_dir / "terminal.png"))
            app.state.sessions.stop_session(live.session_id)
            resumed = app.state.sessions.start_session(
                spec_id=live.spec_id, spec_slug=live.spec_slug, project_id=live.project_id,
                project_name=live.project_name, cwd=live.cwd, mode=live.mode,
                resume=True, initial_input="resume ping",
            )
            for _ in range(100):
                if resumed.prompt_submit_count and resumed.status == "idle":
                    break
                page.wait_for_timeout(100)
            assert resumed.thread_id == live.thread_id
            assert resumed.prompt_submit_count == 1, str(resumed.snapshot_since(0))[-600:]
            assert b"resume ping" in b"".join(local_provider.requests)
            assert not errors
        finally:
            page.close()
            time.sleep(0.3)
            server.should_exit = True
            worker.join(timeout=5)
