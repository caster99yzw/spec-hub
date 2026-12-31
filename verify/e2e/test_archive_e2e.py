"""Exercise the archive UI without contacting a hosted repository or model."""
import httpx

from spec_hub.archives.git import git


def test_archive_progress_and_stop(live_workbench, browser, tmp_path):
    root = tmp_path / "archive-project"
    root.mkdir()
    git(root, "init", "-b", "release-test")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "base")
    git(root, "remote", "add", "origin", (tmp_path / "offline.git").as_posix())
    url = "/api/specs/archive-ui"
    with httpx.Client(base_url=live_workbench.base_url) as client:
        client.post("/api/projects", json={"name": "archive-ui", "root_path": str(root)}).raise_for_status()
        client.post("/api/specs", json={"project": "archive-ui", "slug": "archive-ui"}).raise_for_status()
        client.post(url + "/status", json={"status": "in_progress"}).raise_for_status()
        client.post(url + "/todos/P1/1", json={"checked": True}).raise_for_status()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        try:
            page.set_default_timeout(10000)
            page.goto(live_workbench.base_url)
            card = page.locator('.spec-card[data-slug="archive-ui"]')
            card.click()
            page.click("#btn-stage-action")
            page.wait_for_selector("#archive-policy")
            assert "release-test" in page.inner_text("#gate-modal-sub")
            assert page.input_value("#archive-policy") == "release"
            page.click("#btn-force-gate")
            page.locator(".group-archiving + .group-list .spec-card").wait_for()
            page.locator(".term-tab.active .term-tab-close").click()
            page.locator("#btn-stage-action", has_text="继续归档").wait_for()
            page.click("#btn-stage-action")
            page.click("#btn-archive-only")
            page.wait_for_function("() => state.selectedSpec.status === 'archived'")
            assert not git(root, "tag")
        finally:
            page.close()
