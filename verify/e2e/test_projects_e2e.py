"""B02–B03. Exercise project ownership through the browser, REST and new CLI processes."""
from hashlib import sha256
from pathlib import Path

import httpx
from playwright.sync_api import expect

from workbench_checks import cli, workbench_page


def test_project_lifecycle(live_workbench, browser):
    hub = live_workbench
    root = hub.output_dir / "sample"
    root.mkdir()
    source = root / "source.txt"
    source.write_text("unchanged", encoding="utf-8")
    other = hub.output_dir / "other"
    other.mkdir()
    cli(hub, "project", "add", "other", other)
    cli(hub, "project", "add", "missing", other / "absent", error=True)
    with workbench_page(hub, browser) as page, httpx.Client(base_url=hub.base_url) as client:
        page.click("#btn-manage-projects")
        page.fill("#new-proj-path", str(root))
        expect(page.locator("#new-proj-name")).to_have_value("sample")
        page.click("#btn-add-project")
        rows = page.locator("#projects-manage-list .proj-manage-item")
        row = rows.filter(has_text="sample")
        expect(row).to_have_count(1)
        assert client.patch("/api/projects/sample", json={"name": "other"}).status_code == 400
        created = cli(hub, "new", "owned", "--project", "sample", "--title", "归属核对标记")
        session = client.post("/api/specs/owned/session", json={}).raise_for_status().json()
        row.get_by_text("重命名").click()
        expect(page.locator("#gate-input")).to_be_focused()
        page.keyboard.press("Escape")
        page.screenshot(path=hub.screenshots_dir / "rename-escape.png")
        expect(page.locator("#gate-modal")).to_be_hidden()
        expect(row.get_by_text("重命名")).to_be_focused()
        row.get_by_text("重命名").click()
        page.fill("#gate-input", "renamed")
        page.click("#btn-force-gate")
        renamed = rows.filter(has_text="renamed")
        expect(renamed).to_have_count(1)
        assert cli(hub, "show", created["code"])["project"] == "renamed"
        assert [x["slug"] for x in cli(hub, "search", "归属核对", "--project", "renamed")] == ["owned"]
        assert client.get("/api/sessions").json()[0]["project"] == "renamed"
        renamed.get_by_text("删除").click()
        expect(page.locator("#btn-cancel-gate")).to_be_focused()
        page.keyboard.press("Control+k")
        expect(page.locator("#palette-modal")).to_be_hidden()
        page.keyboard.press("Escape")
        expect(renamed).to_be_visible()
        renamed.get_by_text("删除").click()
        page.click("#btn-force-gate")
        expect(renamed).to_have_count(0)
        history = {s["session_id"]: s for s in client.get("/api/sessions").json()}
        assert history[session["session_id"]]["status"] == "exited"
        assert client.get("/api/specs/owned").status_code == 404
    assert {p["name"] for p in cli(hub, "project", "list")} == {"other", "alpha-app", "unrelated-proj"}
    assert source.read_text(encoding="utf-8") == "unchanged"
    assert Path(created["file_path"]).is_file()
    assert cli(hub, "show", hub.spec_slug)["project"] == "alpha-app"
    cli(hub, "project", "remove", "other")
    assert other.is_dir()


def test_import_and_register(live_workbench):
    hub = live_workbench
    root = hub.unrelated_root / ".claude/spec"
    active = root / "requirements/active.md"
    archive = root / "archive/historical.md"
    for path, title in ((active, "已有文档"), (archive, "旧版本"), (active.with_name("INDEX.md"), "索引")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {title}\n\n> 状态：已保存\n", encoding="utf-8")

    def digests():
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in root.rglob("*.md")}

    original = digests()
    project = "unrelated-proj"
    assert cli(hub, "project", "import-specs", project)["count"] == 2
    before = cli(hub, "list", "--project", project)
    with httpx.Client(base_url=hub.base_url) as client:
        client.post(f"/api/projects/{project}/import-specs").raise_for_status()
        rows = client.get("/api/specs", params={"project": project}).json()
        assert len(rows) == len(before) == 2
        assert {s["id"] for s in rows} == {s["id"] for s in before}
        docs = {s["slug"]: s for s in rows}
        assert docs["active"]["storage_mode"] == "linked"
        assert Path(docs["active"]["file_path"]) == active
        old = docs["historical"]
        assert (old["storage_mode"], old["status"]) == ("central", "archived")
        copy = Path(old["file_path"])
        assert copy.parent == hub.data_dir / "archive" / project
        assert "旧版本" in copy.read_text(encoding="utf-8")
        assert digests() == original
        external = hub.unrelated_root / "outside.md"
        cli(hub, "register", external, "--project", project, error=True)
        external.write_text("# 独立文档\n", encoding="utf-8")
        registered = cli(hub, "register", external, "--project", project)
        assert registered["storage_mode"] == "linked"
        moved = cli(hub, "move", registered["slug"], "--project", "alpha-app")
        assert moved["project"] == "alpha-app" and Path(moved["file_path"]) == external
        assert "独立文档" in external.read_text(encoding="utf-8")
        assert client.post("/api/specs/register", json={
            "project": project, "file_path": str(hub.output_dir / "missing.md"),
        }).status_code == 404
        assert len(cli(hub, "list", "--project", project)) == 2
