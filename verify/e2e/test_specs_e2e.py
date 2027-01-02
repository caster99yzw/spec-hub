"""B03–B06. Cross-check CLI, disk, live APIs and refreshed browser state."""
import hashlib
from pathlib import Path

import httpx
from playwright.sync_api import expect

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from chain_checks import hook, inputs, plugin, turn, wait_for, workflow
from workbench_checks import cli, workbench_page


def test_create_move_and_conflicts(live_workbench, browser):
    hub = live_workbench
    idea = "为目录新增中文检索"
    preview = cli(hub, "create-session", "--project", "alpha-app", "--query", idea)
    assert idea in preview["prompt"] and "spechub catalog" in preview["prompt"]
    assert Path(preview["cwd"]) == hub.alpha_root
    with workbench_page(hub, browser) as page:
        page.click("#btn-create-spec")
        page.select_option("#create-project", "alpha-app")
        page.fill("#create-idea", idea)
        with page.expect_response("**/api/sessions/create-spec") as response:
            page.click("#btn-launch-create")
        result = response.value.json()
        assert "spechub catalog" in result["prompt"]
        draft = result["spec"]
        expect(page.locator(f'.spec-card[data-slug="{draft["slug"]}"]')).to_contain_text(idea)
        shown = cli(hub, "show", draft["code"])
        assert shown["status"] == "draft" and shown["slug"] == draft["slug"]
        assert Path(shown["file_path"]).read_text(encoding="utf-8").startswith("# " + idea)
        assert result["session"]["spec_id"] == shown["id"]

    doc = cli(hub, "new", "moving", "--project", "alpha-app")
    assert doc["code"].startswith("SPEC-")
    src = Path(doc["file_path"])
    content = src.read_bytes()
    cli(hub, "new", "moving", "--project", "unrelated-proj", error=True)
    dst = hub.data_dir / "specs/unrelated-proj" / src.name
    dst.parent.mkdir(exist_ok=True)
    dst.write_bytes(b"occupied")
    move = ("move", "moving", "--project", "unrelated-proj")
    cli(hub, *move, error=True)
    assert src.read_bytes() == content and dst.read_bytes() == b"occupied"
    assert cli(hub, "show", doc["code"])["project"] == "alpha-app"
    dst.rename(dst.with_suffix(".backup"))
    moved = cli(hub, *move)
    assert Path(moved["file_path"]) == dst and dst.is_file() and not src.exists()
    assert "unrelated-proj" in dst.read_text(encoding="utf-8")
    assert httpx.get(hub.base_url + "/api/specs/moving").json()["project"] == "unrelated-proj"


def _slugs(rows):
    return {row["slug"] for row in rows}


def _search_snapshot(hub):
    hits = cli(hub, "search", "nebula")
    assert _slugs(hits) == {"first", "second"}
    assert _slugs(cli(hub, "search", "星云检索", "--project", "alpha-app")) == {"first"}
    assert _slugs(cli(hub, "search", "nebula", "--status", "saved")) == {"second"}
    assert len(cli(hub, "search", "nebula", "--limit", 1)) == 1
    assert cli(hub, "search", "oldquasar") == []
    return _slugs(hits)


def test_search_catalog_and_restart(start_workbench, browser):
    with start_workbench("search") as hub:
        doc = cli(hub, "new", "first", "--project", "alpha-app", "--title", "oldquasar")
        path = Path(doc["file_path"])
        assert _slugs(cli(hub, "search", "oldquasar")) == {"first"}
        cli(hub, "new", "second", "--project", "unrelated-proj", "--title", "nebula 星云检索")
        cli(hub, "status", "second", "saved")
        cli(hub, "new", "abandoned", "--project", "alpha-app", "--title", "nebula 星云检索")
        cli(hub, "archive", "abandoned")
        assert _slugs(cli(hub, "list", "--status", "archived")) == {"abandoned"}
        path.write_text(path.read_text(encoding="utf-8").replace("oldquasar", "nebula 星云检索"), encoding="utf-8")
        digest = hashlib.sha256(path.read_bytes()).digest()
        expected = _search_snapshot(hub)
        assert "星云检索" in cli(hub, "show", doc["code"])["title"]
        lesson = SpecService(resolve_paths(hub.data_dir)).lessons.create(
            project_name="alpha-app", title="查询经验", source_spec_slug="first", status="saved",
            redlines="保留隔离目录", pitfalls="命中集合漂移", touched_paths=["src/index.py"],
        )
        catalog = cli(hub, "catalog", "--project", "alpha-app", "--kind", "lesson",
                      "--path", "index.py", "--query", "查询经验")
        assert len(catalog) == 1 and catalog[0]["code"] == lesson["code"]
        assert catalog[0]["source_spec_id"] == doc["id"]
        assert catalog[0]["file_path"] == lesson["file_path"] and catalog[0]["boundary_summary"]
        assert cli(hub, "catalog", "--kind", "lesson", "--path", "unrelated.py") == []
        compact = cli(hub, "catalog", "--compact", "--kind", "spec", "--query", "NEBULA")
        assert _slugs(compact) == expected
        assert all("boundary_summary" not in row for row in compact)
    with start_workbench("search", restart=True) as restored:
        assert _search_snapshot(restored) == expected
        assert hashlib.sha256(path.read_bytes()).digest() == digest
        with workbench_page(restored, browser) as page:
            page.fill("#search-input", "nebula")
            cards = page.locator(".spec-card")
            expect(cards).to_have_count(2)
            assert set(cards.evaluate_all("els => els.map(el => el.dataset.slug)")) == expected
            page.wait_for_function("() => state.specs.length === 2")
            assert set(page.evaluate("state.specs.map(s => s.slug)")) == expected
            page.fill("#search-input", "oldquasar")
            page.wait_for_function("() => !state.specs.length")
            expect(page.locator(".spec-card")).to_have_count(0)


def test_todo_status_and_archive(probe_workbench, browser):
    hub = probe_workbench
    (hub.data_dir / "phase-ready").touch()
    doc = cli(hub, "new", "gates", "--project", "alpha-app")
    path = Path(doc["file_path"])
    def check_status(expected):
        assert cli(hub, "show", "gates")["status"] == expected
        assert httpx.get(hub.base_url + "/api/specs/gates/workflow").json()["status"] == expected

    check_status("draft")
    before = path.read_text(encoding="utf-8")
    assert cli(hub, "phases", "gates")["done"] == 0
    with httpx.Client(base_url=hub.base_url + "/api/specs/gates/") as client:
        cli(hub, "todo", "check", "gates", "P1", 1)
        assert client.get("phases").json()["done"] == 1
        assert path.read_text(encoding="utf-8") == before.replace("- [ ]", "- [x]", 1)
        client.post("todos/P1/1", json={"checked": False}).raise_for_status()
        assert cli(hub, "phases", "gates")["done"] == 0
        client.post("todos/P1/1", json={"checked": True}).raise_for_status()
        assert cli(hub, "phases", "gates")["done"] == 1
        cli(hub, "todo", "uncheck", "gates", "P1", 1)
        assert client.get("phases").json()["done"] == 0
        cli(hub, "todo", "uncheck", "gates", "P1", 99, error=True)
        assert client.post("todos/P1/99", json={"checked": True}).status_code == 400
        assert path.read_text(encoding="utf-8") == before
    with workbench_page(hub, browser) as page:
        page.locator('.spec-card[data-slug="gates"]').click()
        stage = page.locator("#btn-stage-action")
        expect(stage).to_have_text("保存")
        selection = page.evaluate("state.selection")
        pending = []
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method == "POST" else None)
        page.route("**/gates/status", lambda route: pending.append(route), times=1)
        with page.expect_request("**/gates/status"):
            stage.click()
            if page.locator("#btn-force-gate").is_visible():
                page.click("#btn-force-gate")
        stage.click()
        assert len(pending) == 1
        pending.pop().continue_()
        expect(stage).to_have_text("开始执行 P1")
        assert page.evaluate("state.selection") == selection
        assert writes == [hub.base_url + "/api/specs/gates/status"]
        check_status("saved")
        stage.click()
        page.wait_for_function("() => state.selectedSpec.status === 'in_progress'")
        check_status("in_progress")
        assert "in_progress" in path.read_text(encoding="utf-8")
        cli(hub, "todo", "check", "gates", "P1", 1)
        page.reload()
        page.locator('.spec-card[data-slug="gates"]').click()
        page.locator("#spec-workspace").wait_for()
        if page.get_attribute("#btn-toggle-doc", "aria-pressed") == "false":
            page.click("#btn-toggle-doc")
        page.click("#btn-doc-raw")
        expect(page.locator("#doc-raw")).to_contain_text("[x]")
    assert "尚未通过阶段审查" in cli(hub, "status", "gates", "done", error=True)["error"]
    check_status("in_progress")
    with httpx.Client(base_url=hub.base_url) as client:
        sid = client.get("/api/specs/gates").raise_for_status().json()["session"]["session_id"]
        wait_for(lambda: inputs(hub, sid))
        hook(hub, client, sid, "SessionStart").raise_for_status()
        turn(hub, client, sid, "delivery", "[TASK:review]").raise_for_status()
        wait_for(lambda: len(inputs(hub, sid)) >= 2)
        turn(hub, client, sid, "clean", "[TASK:passed]").raise_for_status()
        assert workflow(hub, client, "gates")["task"] == "passed"
    cli(hub, "status", "gates", "done")
    check_status("done")
    assert path.is_file() and "done" in path.read_text(encoding="utf-8")
    assert httpx.get(hub.base_url + "/api/specs/gates").json()["status"] == "done"
    archived = cli(hub, "archive", "gates")
    check_status("archived")
    assert archived["status"] == "archived" and not path.exists()
    assert Path(archived["file_path"]).is_file()


def test_linked_todo_preserves_original_bytes(live_workbench):
    hub = live_workbench
    external = hub.unrelated_root / "linked.md"
    original = "# 独立文档\n### P1: Demo\r\n- [ ] first\n- [ ] second".encode("utf-8")
    external.write_bytes(original)
    slug = cli(hub, "register", external, "--project", "unrelated-proj")["slug"]
    cli(hub, "todo", "check", slug, "P1", 1)
    assert external.read_bytes() == original.replace(b"[ ]", b"[x]", 1)
    with httpx.Client(base_url=hub.base_url) as client:
        detail = client.get(f"/api/specs/{slug}").raise_for_status().json()
        assert detail["phases"][0]["done"] == 1 and "[x] first" in detail["content"]
        client.post(f"/api/specs/{slug}/todos/P1/1", json={"checked": False}).raise_for_status()
    assert external.read_bytes() == original
    assert cli(hub, "phases", slug)["done"] == 0


def test_register_after_hook_edit(live_workbench):
    hub = live_workbench
    root = plugin(hub, {"before_save": "block"})
    (root / "observe.py").write_text("""
import json
import os
import sys
from pathlib import Path

payload = json.load(sys.stdin)
path = Path(payload["spec"]["file_path"]).resolve()
assert path.parent == Path(__file__).resolve().parent
stamp = path.stat().st_mtime_ns + 2_000_000_000
path.write_text("# Revised\\n> 状态：已保存\\n", encoding="utf-8")
os.utime(path, ns=(stamp, stamp))
print(json.dumps({"ok": True}))
""", encoding="utf-8")
    cli(hub, "plugin", "install", root)
    with httpx.Client(base_url=hub.base_url) as client:
        for name, explicit in (("infer", None), ("override", "in_progress")):
            path = root / f"{name}.md"
            path.write_text("# Original\n", encoding="utf-8")
            options = ["--status", explicit] if explicit else []
            rec = cli(hub, "register", path, "--project", "alpha-app", *options)
            detail = client.get(f"/api/specs/{rec['slug']}").raise_for_status().json()
            assert rec["status"] == detail["status"] == (explicit or "saved")
            assert rec["title"] == detail["title"] == "Revised"
            assert detail["content"] == path.read_text(encoding="utf-8")
