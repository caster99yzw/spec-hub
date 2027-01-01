from pathlib import Path

import httpx

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from workbench_checks import cli, workbench_page


def test_reviewer_assets_and_live_refresh(reviewer_workbench, browser):
    live_workbench = reviewer_workbench
    with workbench_page(live_workbench, browser) as page:
        # 9b. Bottom-left Reviewer Persona icon opens split workspace (right: assets, left: spec-hub session),
        #     supports switching assets and live-refreshing when a preference file changes on disk
        pref_file = live_workbench.data_dir / "preferences" / "pref-e2e-demo.md"
        pref_file.parent.mkdir(parents=True, exist_ok=True)
        pref_file.write_text(
            "---\nid: pref-e2e-demo\ntitle: E2E 偏好演示\nscope: spec, coding, lesson\n---\n\n"
            "## 规范\n- **初始红线**：E2E_PREF_V1。\n",
            encoding="utf-8",
        )
        page.click("#btn-reviewer-profile")
        page.locator("#reviewer-asset-select").wait_for(state="visible", timeout=5_000)
        page.locator('#terminal-tabs .term-tab[data-tab-kind="reviewer"]').wait_for(
            state="visible", timeout=10_000
        )
        assert "Reviewer 人设" in (page.locator("#ws-code").inner_text() or "")
        assert page.locator("#reviewer-asset-select option").count() >= 2
        # Select our seeded preference asset & verify rendered preview
        page.select_option("#reviewer-asset-select", "pref-e2e-demo")
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('E2E_PREF_V1')",
            timeout=5_000,
        )
        # Switch to a built-in prompt asset & verify preview updates
        page.select_option("#reviewer-asset-select", "prompt:review_spec")
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('[TASK:passed]')",
            timeout=5_000,
        )
        # Switch back to preference, mutate it on disk, trigger Stop idle sync -> preview live-refreshes
        page.select_option("#reviewer-asset-select", "pref-e2e-demo")
        pref_file.write_text(
            "---\nid: pref-e2e-demo\ntitle: E2E 偏好演示\nscope: spec, coding, lesson\n---\n\n"
            "## 规范\n- **更新红线**：E2E_PREF_V2_LIVE。\n",
            encoding="utf-8",
        )
        with httpx.Client(base_url=live_workbench.base_url, timeout=10.0) as client:
            session = client.get("/api/reviewer/profile").raise_for_status().json()["session"]
            assert Path(session["cwd"]) == live_workbench.output_dir / "reviewer-repo"
            rev_sid = session["session_id"]
            client.post(f"/api/sessions/{rev_sid}/hook", json={"hook_event_name": "Stop"}).raise_for_status()
        page.wait_for_function(
            "() => (document.getElementById('doc-rendered')?.innerText || '').includes('E2E_PREF_V2_LIVE')",
            timeout=6_000,
        )
        page.screenshot(path=str(live_workbench.screenshots_dir / "05-reviewer-profile.png"))
        # Clicking a Spec card seamlessly switches back to regular workspace
        page.locator(f'.spec-card[data-slug="{live_workbench.spec_slug}"]').click()
        page.locator("#reviewer-asset-select").wait_for(state="hidden", timeout=5_000)


def test_preference_scope_and_overlays(live_workbench):
    hub = live_workbench
    prefs = hub.data_dir / "preferences"
    for folder, title, scope in (
        (prefs, "GlobalOnly", "spec, coding, lesson"),
        (prefs / "alpha-app", "AlphaOnly", "coding, lesson"),
    ):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "pref-overlay.md").write_text(
            f"---\nid: pref-overlay\ntitle: {title}\nscope: {scope}\n---\n\n## 规范\n- {title}\n",
            encoding="utf-8",
        )
    for project, expected in (("alpha-app", "AlphaOnly"), ("unrelated-proj", "GlobalOnly")):
        rows = cli(hub, "pref", "list", "--project", project, "--scope", "coding")
        assert [p["title"] for p in rows] == [expected]
    assert cli(hub, "pref", "list", "--project", "alpha-app", "--scope", "spec") == []
    cli(hub, "new", "outside", "--project", "unrelated-proj")
    lesson = SpecService(resolve_paths(hub.data_dir)).lessons.create(
        project_name="alpha-app", title="隔离偏好", source_spec_slug=hub.spec_slug,
        status="draft", redlines="限定作用域", pitfalls="跨项目泄漏",
    )
    for domain, slug, label, args in (
        ("spec", "outside", "GlobalOnly", ()),
        ("coding", hub.spec_slug, "AlphaOnly", ("--phase", "P1")),
        ("lesson", lesson["slug"], "AlphaOnly", ()),
    ):
        prompt = cli(hub, "review", "prompt", domain, slug, *args)["prompt"]
        assert label in prompt and ("GlobalOnly" in prompt) != ("AlphaOnly" in prompt)
