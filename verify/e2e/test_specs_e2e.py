"""B04–B06. Cross-check CLI, disk, live APIs and refreshed browser state."""
import hashlib
from pathlib import Path

import httpx
from playwright.sync_api import expect

from spec_hub.specs import SpecService
from spec_hub.storage import resolve_paths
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
        lesson = SpecService(resolve_paths(hub.data_dir)).create_lesson(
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


def test_todo_status_and_archive(live_workbench, browser):
    hub = live_workbench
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
        stage.click()
        page.locator('#btn-force-gate:visible, #btn-stage-action[data-action="implement"]').first.wait_for()
        if page.locator("#btn-force-gate").is_visible():
            page.click("#btn-force-gate")
        expect(stage).to_have_text("开始执行")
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
    cli(hub, "status", "gates", "done")
    check_status("done")
    assert path.is_file() and "done" in path.read_text(encoding="utf-8")
    assert httpx.get(hub.base_url + "/api/specs/gates").json()["status"] == "done"
    archived = cli(hub, "archive", "gates")
    check_status("archived")
    assert archived["status"] == "archived" and not path.exists()
    assert Path(archived["file_path"]).is_file()
