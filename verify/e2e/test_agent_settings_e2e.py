"""B07. Local catalog input, real browser persistence, CLI and ConPTY selection."""
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

from spec_hub.runtime import codex_models as codex
from spec_hub.runtime.settings import load_settings
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from spec_hub.app import create_app
from tests.fakes import FakeRpc
from workbench_checks import cli, agent_page


def test_settings_browser_and_catalog(workbench_output_dir, browser, monkeypatch, agent_bin):
    monkeypatch.setattr(codex, "Rpc", FakeRpc)
    shutil.copyfile(agent_bin / "claude.exe", agent_bin / "codex.exe")
    monkeypatch.setenv("PATH", str(agent_bin))
    app = create_app(resolve_paths(workbench_output_dir / "data"))
    with agent_page(app, browser) as page:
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
        page.reload()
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
        assert not app.state.sessions.list_sessions()



def test_defaults_overrides_and_previews(reviewer_workbench, agent_bin):
    hub = reviewer_workbench
    with httpx.Client(base_url=hub.base_url) as client:
        slug = hub.spec_slug
        url = f"/api/specs/{slug}"
        assert client.get("/api/agents").json()["settings"]["default"]["agent"] == "claude"
        codex_bin = hub.output_dir / "codex-only"
        codex_bin.mkdir()
        shutil.copyfile(agent_bin / "claude.exe", codex_bin / "codex.exe")
        trace = hub.output_dir / "preview-launches.txt"
        codex_only = {"PATH": str(codex_bin), "E2E_AGENT_TRACE": str(trace)}
        both = {**codex_only, "PATH": os.pathsep.join(map(str, (agent_bin, codex_bin)))}
        preview = cli(hub, "agent", slug, env=codex_only)
        assert preview["profile"] == {"agent": "codex", "model": None, "effort": None}
        assert client.get("/api/sessions").json() == []
        previous = client.post(url + "/session", json={}).raise_for_status().json()["session_id"]
        client.post(f"/api/sessions/{previous}/hook", json={
            "hook_event_name": "SessionStart", "session_id": "legacy",
        }).raise_for_status()
        client.delete(f"/api/sessions/{previous}").raise_for_status()
        assert cli(hub, "agent", slug, env=codex_only)["profile"]["agent"] == "claude"
        roles = ("main", "lesson", "verify", "archive", "chat", "reviewer", "enhance")
        settings = {"default": {"agent": "claude", "model": "global", "effort": "low"},
                    "overrides": {role: {"model": role + "-model"} for role in roles}}
        client.put("/api/agents", json=settings).raise_for_status()
        assert cli(hub, "agent", slug, env=both)["profile"]["model"] == "main-model"
        for name in ("agent", "claude", "codex"):
            preview = cli(hub, name, slug, "--phase", "P1", "--effort", "high", "--model", "manual", env=both)
            assert preview["profile"] == {"agent": "codex" if name == "codex" else "claude",
                                          "model": "manual", "effort": "high"}
            assert preview["phase"] == "P1" and "P1" in preview["prompt"]
        assert [s["session_id"] for s in client.get("/api/sessions").json()] == [previous]
        service = SpecService(resolve_paths(hub.data_dir))
        lesson = service.lessons.create(project_name="alpha-app", source_spec_slug=slug,
                                       title="经验", status="draft", redlines="隔离", pitfalls="漂移")
        # Publication requires an authorized Git history. Check its persisted profile without publishing.
        assert load_settings(service.store).resolve("archive").model == "archive-model"

        def post(path, **body):
            return client.post(path, json=body).raise_for_status().json()

        active = {
            "main": post(url + "/session", resume=False, reuse_existing=False),
            "lesson": post(f"/api/specs/{lesson['slug']}/session"),
            "chat": post(url + "/chat-sessions")["session"],
            "enhance": post(url + "/enhance-session")["session"],
            "reviewer": post("/api/reviewer/session")["session"],
            "verify": post(url + "/verify-sessions",
                           verifies=[{"project": "alpha-app", "name": "ui-smoke"}])["sessions"][0],
        }
        assert Path(active["reviewer"]["cwd"]) == hub.output_dir / "reviewer-repo"
        for role, session in active.items():
            assert (session["model"], session["effort"]) == (role + "-model", "low")
        manual = post(url + "/chat-sessions", profile={"agent": "claude", "model": "once"})["session"]
        assert manual["model"] == "once"
        with closing(sqlite3.connect(hub.data_dir / "spec_hub.db")) as db:
            persisted = json.loads(db.execute("SELECT settings FROM agent_settings").fetchone()[0])
        assert persisted == {**settings, "presets": {}}
        client.put("/api/agents", json={"default": {"agent": "codex", "model": "next"}}).raise_for_status()
        assert cli(hub, "agent", slug, env=both)["profile"]["model"] == "next"
        assert client.get(url).json()["session"]["model"] == "main-model"
        assert not trace.exists()
