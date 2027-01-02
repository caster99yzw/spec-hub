"""Browser → WebSocket → Codex transport test using an isolated native CLI and a loopback model provider."""
import json
from pathlib import Path
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from spec_hub.runtime import codex_models as codex
from spec_hub.runtime.codex import executable
from spec_hub.config import resolve_paths
from spec_hub.app import create_app
from tests.fakes import FakeRpc
from chain_checks import wait_for
from workbench_checks import agent_page, serve_app


def _record(directory, **fields):
    with (directory / "native.jsonl").open("a", encoding="utf-8") as file:
        print(json.dumps(fields, ensure_ascii=False), file=file)


def _completed_turns(directory, session):
    path = Path(session.transcript_path).resolve()
    assert path.is_relative_to((directory / "home/sessions").resolve())
    with path.open(encoding="utf-8") as stream:
        meta = json.loads(next(stream))["payload"]
        assert meta["id"] == session.thread_id
        turns = []
        for line in stream:
            if not line.endswith("\n"):
                break
            row = json.loads(line)
            if row["type"] == "event_msg" and row["payload"]["type"] == "task_complete":
                turns.append(row["payload"]["turn_id"])
    assert len(set(turns)) == len(turns)
    return turns


def test_missing_agent_diagnostics(native_project, workbench_output_dir, monkeypatch):
    monkeypatch.setenv("PATH", str(native_project))
    monkeypatch.delenv("SPECHUB_PTY_CMD", raising=False)
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    with serve_app(app) as port, httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
        client.post("/api/projects", json={"name": "demo", "root_path": str(native_project)}).raise_for_status()
        assert not any(client.get("/api/agents").json()["installed"].values())
        response = client.get("/api/agents/codex/models")
        assert response.status_code == 503 and "Codex" in response.json()["detail"]
        for agent in ("claude", "codex"):
            result = client.post("/api/sessions/create-spec", json={
                "project": "demo", "idea": "offline", "profile": {"agent": agent},
            })
            _record(workbench_output_dir, agent=agent, status=result.status_code, detail=result.json()["detail"])
            assert result.status_code == 400 and agent in result.json()["detail"]
        assert not app.state.sessions.list_sessions()


def test_native_model_refresh(workbench_output_dir, local_provider):
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    with serve_app(app) as port, httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
        for attempt in (1, 2):
            response = client.get("/api/agents/codex/models")
            _record(workbench_output_dir, source="app-server model/list",
                    attempt=attempt, status=response.status_code, result=response.json())
            models = response.raise_for_status().json()
            assert models and all(row["model"] and row["name"] for row in models)
            assert len({row["model"] for row in models}) == len(models)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers['content-length']))
        self.server.requests.append(body)
        if self.server.reject_model:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"model_not_found","message":"ModelUnavailable"}}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        answer = "hello\n[TASK:passed]"
        if "自检来源".encode() in body and hasattr(self.server, "lesson_service"):
            lesson, = self.server.lesson_service.lessons.list_all(project="demo")
            path = Path(lesson["file_path"])
            path.write_text(path.read_text(encoding="utf-8").replace("提炼中…", "核查来源"), encoding="utf-8")
        item = {
            "type": "message", "id": "msg_demo", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": answer, "annotations": []}],
        }
        tools = {t.get("name") for t in json.loads(body).get("tools", [])}
        if getattr(self.server, "approval", False) and tools.intersection({"exec_command", "shell_command"}):
            self.server.approval = False
            name = "exec_command" if "exec_command" in tools else "shell_command"
            args = {"cmd" if name == "exec_command" else "command": "echo DISPLAY-CHECK",
                    "sandbox_permissions": "require_escalated", "justification": "Display approval check?"}
            item = dict(type="function_call", id="fc_demo", call_id="call_demo", name=name,
                        arguments=json.dumps(args), status="completed")
        response = {
            "id": "resp_demo", "object": "response", "status": "completed",
            "output": [item], "created_at": 1, "model": "gpt-5.2",
        }
        events = [
            ("response.created", {"response": {**response, "output": [], "status": "in_progress"}}),
            ("response.output_item.added", {"item": {**item, "content": []}, "output_index": 0}),
            ("response.output_item.done", {"item": item, "output_index": 0}),
            ("response.completed", {"response": response}),
        ]
        if item["type"] == "message":
            events.insert(2, ("response.output_text.delta", {"delta": answer, "item_id": item["id"],
                                                             "output_index": 0, "content_index": 0}))
        for kind, data in events:
            payload = json.dumps({"type": kind, **data})
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())


@pytest.fixture
def local_provider(native_project, workbench_output_dir, monkeypatch):
    if not shutil.which("codex"):
        pytest.skip("Requires Codex CLI")
    monkeypatch.chdir(native_project)
    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.requests = []
    s.reject_model = False
    worker = threading.Thread(target=s.serve_forever, daemon=True)
    worker.start()
    try:
        _configure_provider(workbench_output_dir, monkeypatch, s.server_port)
        binary = executable(shutil.which("codex"))
        version = subprocess.check_output([binary, "--version"], text=True, timeout=10).strip()
        _record(workbench_output_dir, version=version)
        yield s
    finally:
        s.shutdown()
        s.server_close()
        worker.join(timeout=5)
        assert not worker.is_alive(), "Codex provider failed to stop"


def _configure_provider(workbench_output_dir, monkeypatch, port):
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
    base_url="http://127.0.0.1:{port}/v1"
    wire_api="responses"
    """)


def test_unavailable_model(native_project, workbench_output_dir, monkeypatch, local_provider):
    monkeypatch.delenv("SPECHUB_PTY_CMD", raising=False)
    local_provider.reject_model = True
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    with serve_app(app) as port, httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
        client.post("/api/projects", json={"name": "demo", "root_path": str(native_project)}).raise_for_status()
        client.post("/api/sessions/create-spec", json={
            "project": "demo", "idea": "offline", "profile": {"agent": "codex", "model": "gpt-5.2"},
        }).raise_for_status()
        session, = app.state.sessions.list_sessions()
        live = app.state.sessions.get_session(session["session_id"])
        wait_for(lambda: local_provider.requests)
        model = json.loads(local_provider.requests[0])["model"]
        _record(workbench_output_dir, source="loopback HTTP 400", model=model, error="model_not_found")
        assert model == "gpt-5.2"
        wait_for(lambda: "ModelUnavailable" in live.terminal.stream.snapshot_since(0)[0])
        wait_for(lambda: live.prompt_submit_count == 1 and live.status == "idle")
        turns = _completed_turns(workbench_output_dir, live)
        _record(workbench_output_dir, diagnostic="ModelUnavailable", completed=turns)
        assert len(turns) == 1


def test_codex_approval_themes(native_project, browser, workbench_output_dir, local_provider, monkeypatch):
    monkeypatch.setattr(codex, "Rpc", FakeRpc)
    local_provider.approval = True
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    app.state.service.projects.register("demo", str(native_project))
    with agent_page(app, browser) as page:
        assert page.request.put(page.url + "api/agents",
                                data={"default": {"agent": "codex", "model": "gpt-5.2"}}).ok
        page.click("#btn-create-spec")
        page.get_by_label("本次会话 Agent", exact=True).select_option("codex")
        page.select_option("#create-project", "demo")
        page.fill("#create-idea", "审批显示检查")
        page.click("#btn-launch-create")
        page.wait_for_selector(".xterm-screen")
        try:
            page.wait_for_function("""() => {
                const buf = state.termPool[state.activeSessionId].term.buffer.active
                window.screenText = Array.from({length:buf.length}, (_,i) =>
                    buf.getLine(i).translateToString(true)).join('\\n')
                return screenText.includes('DISPLAY-CHECK') && screenText.includes('Yes')
            }""", timeout=15000)
        finally:
            page.screenshot(path=workbench_output_dir / "approval-light.png")
        session = page.evaluate("state.activeSessionId")
        # Codex also sends title-generation requests independently of the active turn.
        submissions = app.state.sessions.get_session(session).prompt_submit_count
        assert submissions == 1
        page.click("#btn-agent-settings")
        page.check('#appearance [value="dark"]')
        page.keyboard.press("Escape")
        page.screenshot(path=workbench_output_dir / "approval-dark.png")
        assert page.evaluate("state.activeSessionId") == session
        assert app.state.sessions.get_session(session).prompt_submit_count == submissions
        screen = page.locator(".slot-active .xterm-rows").inner_text()
        assert "DISPLAY-CHECK" in screen and "Yes" in screen
        app.state.sessions.stop_session(session)


def test_agent_settings_and_codex_terminal(native_project, browser, workbench_output_dir, monkeypatch, local_provider):
    monkeypatch.delenv("SPECHUB_PTY_CMD", raising=False)
    monkeypatch.setattr(codex, "Rpc", FakeRpc)
    app = create_app(resolve_paths(workbench_output_dir / "agents-data"))
    app.state.service.projects.register("demo", str(native_project))
    from spec_hub.core import standards
    service = app.state.service
    origin = service.new_spec("source", project_name="demo")
    item = standards.suggest(service.store, origin, topic="交互", scope="spec", evidence="重复反馈",
                             rule="FLOW_BEFORE", previous="待核对", exception="临时")
    def update(action, rule):
        standards.decide(service.store, standards.review(service.store)["version"],
                         [dict(id=item["id"], action=action, local=True, rule=rule)])
    update("accept", "FLOW_BEFORE")
    with agent_page(app, browser) as page:
        page.click("#btn-create-spec")
        page.get_by_label("本次会话 Agent", exact=True).select_option("codex")
        page.get_by_label("本次会话 模型", exact=True).select_option("@custom")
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
        assert live.thread_id, (live.status, live.prompt_submit_count)
        assert live.profile.effort == "high"
        assert local_provider.requests
        assert not page.locator("#codex-panel").count()
        if live.prompt_submit_count != 2:
            page.screenshot(path=str(workbench_output_dir / "review-stalled.png"))
        assert live.prompt_submit_count == 2
        assert any(f"spechub review prompt spec {live.spec_slug}".encode() in body
                   for body in local_provider.requests)
        assert live.status == "idle"
        # A late startup query (also replayed on reconnect) must not type into Codex.
        page.evaluate(r"""sid => new Promise(resolve => {
            state.termPool[sid].term.write('\x1b]10;?\x07\x1b]11;?\x07', resolve);
        })""", live.session_id)
        page.locator(".xterm-screen").last.click()
        # Codex groups rapid key bursts as a paste, including the following Enter.
        page.keyboard.type("native ping", delay=80)
        page.wait_for_function("""sid => {
            const buf = state.termPool[sid]?.term.buffer.active;
            return buf && Array.from({length: buf.length}, (_, i) =>
                buf.getLine(i).translateToString(true)).join("").includes("native ping");
        }""", arg=live.session_id)
        page.screenshot(path=str(workbench_output_dir / "first-input.png"))
        page.keyboard.press("Enter")
        for _ in range(40):
            if any(b"native ping" in body for body in local_provider.requests):
                break
            page.wait_for_timeout(100)
        assert any(b"native ping" in body for body in local_provider.requests)
        assert all(b"]10;rgb:" not in body and b"]11;rgb:" not in body for body in local_provider.requests)
        wait_for(lambda: live.prompt_submit_count == 3 and live.status == "idle")
        before_resume = _completed_turns(workbench_output_dir, live)
        assert len(before_resume) == 3
        _record(workbench_output_dir, thread=live.thread_id, before_resume=before_resume)
        page.screenshot(path=str(workbench_output_dir / "terminal.png"))
        app.state.sessions.stop_session(live.session_id)
        assert any(b"FLOW_BEFORE" in body for body in local_provider.requests)
        update("revise", "FLOW_AFTER")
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
        assert resumed.prompt_submit_count == 1
        assert b"resume ping" in b"".join(local_provider.requests)
        assert any(b"FLOW_AFTER" in body and b"resume ping" in body for body in local_provider.requests)
        assert resumed.status == "idle" and resumed.transcript_path == live.transcript_path
        turns = _completed_turns(workbench_output_dir, resumed)
        assert len(turns) == 4 and turns[:3] == before_resume
        assert any(b"native ping" in body and b"resume ping" in body for body in local_provider.requests)
        url = f"/api/specs/{live.spec_slug}"
        with httpx.Client(base_url=page.url) as client:
            workflow = client.get(url + "/workflow?include_events=true").raise_for_status().json()
            finished = [event["payload"]["turn_id"] for event in workflow["events"]
                        if event["event_type"] == "AgentTurnFinished"]
            _record(workbench_output_dir, source="native Codex CLI + loopback SSE", thread=live.thread_id,
                    resumed=resumed.thread_id, completed=turns, workflow_turns=finished,
                    review_round=workflow["review_round"])
            assert finished == turns[:2] and workflow["review_round"] == 1
            assert workflow["task"] == "passed" and workflow["status"] == "draft"
            client.put("/api/agents", json={"default": {"agent": "codex", "model": "gpt-5.2"}}).raise_for_status()
            client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()
            local_provider.lesson_service = app.state.service
            client.post(url + "/status", json={"status": "done"}).raise_for_status()
            assert app.state.distiller.wait_idle(15)
            links = app.state.service.specs.list_spec_claude_sessions(live.spec_id)
            link, = [r for r in links if r["claude_session_id"] == "codex-" + live.thread_id]
            _record(workbench_output_dir, source_id=link["claude_session_id"], status=link["distill_status"],
                    lesson_id=link.get("lesson_id"), error=link.get("distill_error"))
            assert link["distill_status"] in {"running", "done"}
            lesson, = app.state.service.lessons.list_all(project="demo")
            assert lesson["source_spec_id"] == live.spec_id and lesson["source_session_id"] == link["claude_session_id"]
            assert lesson["id"] == link["lesson_id"] and Path(lesson["file_path"]).is_file()
            review = f"spechub review prompt lesson {lesson['slug']}".encode()
            wait_for(lambda: any("自检来源".encode() in body for body in local_provider.requests), timeout=30)
            lesson_url = "/api/specs/" + lesson["slug"]
            wait_for(lambda: client.get(lesson_url).raise_for_status().json()["status"] == "saved")
            assert all(review not in body for body in local_provider.requests)
            assert "核查来源" in Path(lesson["file_path"]).read_text(encoding="utf-8")
            _record(workbench_output_dir, lesson_id=lesson["id"], status="saved")
