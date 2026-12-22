"""Business tests: registering projects and read-only importing existing .claude/spec/ files."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from spec_hub.cli import main as cli_main


def _run_json(data_dir: Path, *args: str) -> tuple[int, dict | list]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", str(data_dir), *args, "--json"])
    return code, json.loads(buf.getvalue())


class TestProjectOnboarding(unittest.TestCase):
    def test_import_existing_project_specs_is_readonly_and_skips_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_dir = tmp_path / "sample-app"
            req_dir = proj_dir / ".claude" / "spec" / "requirements"
            arc_dir = proj_dir / ".claude" / "spec" / "archive"
            req_dir.mkdir(parents=True)
            arc_dir.mkdir(parents=True)

            active_content = (
                "# 搜索索引优化方案\n\n"
                "> 状态：已保存 · 保存于 2026-12-13\n\n"
                "### P1：核心索引\n"
                "- 可执行 TODO：\n"
                "  - [ ] 实现增量同步\n"
            )
            active_md = req_dir / "search-index.md"
            active_md.write_text(active_content, encoding="utf-8")
            (req_dir / "INDEX.md").write_text("# Index\n", encoding="utf-8")
            archived_md = arc_dir / "legacy-tool.md"
            archived_md.write_text("# 旧工具\n\n> 状态：已归档\n", encoding="utf-8")

            code, proj = _run_json(hub_data, "project", "add", "sample-app", str(proj_dir))
            assert code == 0
            assert proj["name"] == "sample-app"

            code, imp = _run_json(hub_data, "project", "import-specs", "sample-app")
            assert code == 0
            assert imp["count"] == 2

            # Read-only guarantee: original files are untouched in place
            assert active_md.exists()
            assert active_md.read_text(encoding="utf-8") == active_content
            assert archived_md.exists()

            code, listed = _run_json(hub_data, "list", "--project", "sample-app")
            assert code == 0
            by_slug = {s["slug"]: s for s in listed}
            assert set(by_slug.keys()) == {"search-index", "legacy-tool"}
            assert by_slug["search-index"]["status"] == "saved"
            assert by_slug["search-index"]["storage_mode"] == "linked"
            assert by_slug["search-index"]["code"].startswith("SPEC-")
            assert by_slug["legacy-tool"]["status"] == "archived"
            assert by_slug["legacy-tool"]["storage_mode"] == "central"
            assert Path(by_slug["legacy-tool"]["file_path"]).parent == (hub_data / "archive" / "sample-app").resolve()
            assert Path(by_slug["legacy-tool"]["file_path"]).exists()

            # Removing a project cleans DB index without touching source files
            code, removed = _run_json(hub_data, "project", "remove", "sample-app")
            assert code == 0
            assert removed["removed_specs"] == 2
            assert active_md.exists()

    def test_project_default_name_derivation_and_rename_updates_fts(self) -> None:
        from fastapi.testclient import TestClient

        from spec_hub.storage import resolve_paths
        from spec_hub.workbench import create_app

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj_dir = tmp_path / "my-workspace"
            proj_dir.mkdir()
            app = create_app(resolve_paths(tmp_path / "hub-data"))

            with TestClient(app) as client:
                # Omitting `name` derives it from the folder basename
                res = client.post("/api/projects", json={"root_path": str(proj_dir)})
                assert res.status_code == 200
                assert res.json()["name"] == "my-workspace"

                assert (
                    client.post(
                        "/api/specs",
                        json={"slug": "demo-spec", "project": "my-workspace", "title": "重命名索引测试"},
                    ).status_code
                    == 200
                )

                # Rename project and verify both listing and FTS project filter/search update
                renamed = client.patch("/api/projects/my-workspace", json={"name": "renamed-app"})
                assert renamed.status_code == 200
                assert renamed.json()["name"] == "renamed-app"

                specs = client.get("/api/specs", params={"project": "renamed-app"}).json()
                assert [s["slug"] for s in specs] == ["demo-spec"]
                assert specs[0]["project"] == "renamed-app"

                fts_hits = client.get("/api/specs", params={"q": "renamed-app"}).json()
                assert [s["slug"] for s in fts_hits] == ["demo-spec"]


if __name__ == "__main__":
    unittest.main()
