"""Local-only archival against isolated data, including externally moved files."""
from pathlib import Path

import httpx
import pytest

from chain_checks import log, workflow
from workbench_checks import cli


@pytest.mark.parametrize("mode", ["draft", "done", "moved", "missing"])
def test_local_archive(live_workbench, mode):
    hub = live_workbench
    doc = cli(hub, "new", "local-case", "--project", "alpha-app", "--title", "local proof")
    slug = doc["slug"]
    path = Path(doc["file_path"])
    if mode == "done":
        cli(hub, "todo", "check", slug, "P1", 1)
        cli(hub, "status", slug, "done")
    if mode in ("moved", "missing"):
        dst = hub.alpha_root / ".claude/spec/archive" / path.name if mode == "moved" else hub.output_dir / "withheld.md"
        dst.parent.mkdir(exist_ok=True, parents=True)
        path.rename(dst)
    with httpx.Client(base_url=hub.base_url) as client:
        if mode == "missing":
            before = workflow(hub, client, slug)
            result = client.post(f"/api/specs/{slug}/archive", json={})
            after = workflow(hub, client, slug)
            targets = list((hub.data_dir / "archive/alpha-app").glob("local-case*.md"))
            log(hub, http_status=result.status_code, archive_files=[str(p) for p in targets],
                original_preserved=dst.is_file())
            assert 400 <= result.status_code < 500 and after == before, (result.status_code, result.text, after)
            assert result.status_code == 404 and slug in result.json()["detail"]
            assert slug in cli(hub, "archive", slug, error=True)["error"]
            assert workflow(hub, client, slug) == before
            assert not list((hub.data_dir / "archive/alpha-app").glob("local-case*.md"))
            assert dst.is_file() and not targets
            assert cli(hub, "show", slug)["status"] == doc["status"]
            return
        result = (cli(hub, "archive", slug) if mode != "done" else
                  client.post(f"/api/specs/{slug}/archive", json={}).raise_for_status().json())
        assert result["status"] == workflow(hub, client, slug)["status"] == "archived"
        archive = Path(result["file_path"])
        assert archive.parent == hub.data_dir / "archive/alpha-app" and not path.exists()
        assert list(archive.parent.glob("local-case*.md")) == [archive]
        if mode == "moved":
            assert not dst.exists()
        text = archive.read_text(encoding="utf-8")
        assert "local proof" in text and "归档" in text
        assert ("- [ ]" in text) == (mode != "done")
        assert bool(result["ext_data"].get("exclude_from_search")) == (mode != "done")
        assert not result["ext_data"].get("release")


def test_force_archive_and_no_publication(live_workbench, browser):
    from workbench_checks import workbench_page

    hub = live_workbench
    with workbench_page(hub, browser) as page:
        page.locator(f'.spec-card[data-slug="{hub.spec_slug}"]').click()
        before = cli(hub, "show", hub.spec_slug)
        assert any(not p["completed"] for p in before["phases"])
        assert page.locator("#btn-stage-action").is_disabled()
        page.get_by_role("button", name="查看结果").click()
        page.click("#btn-force-consequences")
        page.locator("#btn-force-gate", has_text="强制归档").click()
        page.wait_for_function("() => state.selectedSpec.status === 'archived'")
        doc = cli(hub, "show", hub.spec_slug)
        assert not doc["ext_data"].get("release") and Path(doc["file_path"]).exists()
        assert doc["ext_data"]["forced_archive"]
        assert [(p["done"], p["total"]) for p in doc["phases"]] == [
            (p["done"], p["total"]) for p in before["phases"]]
        assert "- [ ]" in Path(doc["file_path"]).read_text(encoding="utf-8")
        assert not list((hub.alpha_root / ".git/refs/heads").iterdir())
