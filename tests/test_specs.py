"""Unit tests for semantic facets extraction, unified SPEC+LESSON index, and `spechub catalog`."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from spec_hub.cli import main as cli_main
from spec_hub.core.document import extract_semantic_facets
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths


def _run_json(data_dir: Path, *args: str) -> tuple[int, dict | list]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", str(data_dir), *args, "--json"])
    return code, json.loads(buf.getvalue())


class TestSpecsCatalogAndLessons(unittest.TestCase):
    def test_extract_semantic_facets_new_and_legacy_spec_and_lesson(self) -> None:
        new_spec = """# 新模板需求

> 状态：草稿（draft） · 创建于 2026-12-22

## 目标
把跨项目历史 Spec 的目标、边界与路径做成轻量语义切面，供 Agent 自主召回。

## 边界与契约
- **包含**：SQLite 增量派生索引与 CLI。
- **不包含**：不引入本地 Embedding 或向量库。

## 实现目录结构
```text
spec_hub/
├── specs/
│   ├── document.py   # 切面抽取
│   └── service.py    # catalog 查询
└── cli.py            # CLI 子命令
```
"""
        facets_new = extract_semantic_facets(new_spec)
        assert "轻量语义切面" in facets_new["goal_summary"]
        assert "不引入本地 Embedding" in facets_new["boundary_summary"]
        assert "spec_hub/specs/document.py" in facets_new["touched_paths"]
        assert "spec_hub/specs/service.py" in facets_new["touched_paths"]
        assert "spec_hub/cli.py" in facets_new["touched_paths"]

        legacy_spec = """# 旧模板蓝图布局

## 背景 / 目标
为表达式函数图提供轻量自动布局。

## 范围
- 包含：节点分层与坐标写入。
- 不包含：不引入第三方 GraphFormatter 插件。
"""
        facets_legacy = extract_semantic_facets(legacy_spec)
        assert "轻量自动布局" in facets_legacy["goal_summary"]
        assert "GraphFormatter" in facets_legacy["boundary_summary"]

        lesson_doc = """# 禁止在单测中调用真实 git 子进程

> 编号：LESSON-001
> 状态：已保存（saved） · 创建于 2026-12-22

## 触发场景
编写仓库编排器单元测试时容易直接调用真实 git 命令导致用例变慢。

## 红线与约束
- 常规单测禁止依赖真实 git 子进程，优先使用内存替身。

## 涉及路径
- `coding_orchestrator/git_ops.py`
- `tests/test_flow.py`
"""
        facets_lesson = extract_semantic_facets(lesson_doc)
        assert "仓库编排器单元测试" in facets_lesson["goal_summary"]
        assert "禁止依赖真实 git 子进程" in facets_lesson["boundary_summary"]
        assert "coding_orchestrator/git_ops.py" in facets_lesson["touched_paths"]
        assert "tests/test_flow.py" in facets_lesson["touched_paths"]

    def test_unified_catalog_mtime_sync_legacy_backfill_and_lessons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_a = tmp_path / "proj-a"
            proj_b = tmp_path / "proj-b"
            proj_a.mkdir()
            proj_b.mkdir()

            assert _run_json(hub_data, "project", "add", "proj-a", str(proj_a))[0] == 0
            assert _run_json(hub_data, "project", "add", "proj-b", str(proj_b))[0] == 0

            code, created = _run_json(
                hub_data, "new", "alpha-feature", "--project", "proj-a", "--title", "Alpha 功能"
            )
            assert code == 0
            spec_path = Path(created["file_path"])
            spec_path.write_text(
                "# Alpha 功能\n\n"
                "> 状态：草稿（draft） · 创建于 2026-12-22\n"
                "> 项目：proj-a\n\n"
                "## 目标\n实现增量派生索引。\n\n"
                "## 边界与契约\n- **不包含**：不依赖外部向量库。\n\n"
                "## 实现目录结构\n```text\nsrc/\n└── indexer.py\n```\n",
                encoding="utf-8",
            )

            # Create a LESSON asset linked to the spec in proj-b to verify cross-project unified catalog
            svc = SpecService(resolve_paths(hub_data))
            lesson = svc.lessons.create(
                project_name="proj-b",
                title="归档草稿不应污染搜索索引",
                source_spec_slug="alpha-feature",
                source_session_id="sess-uuid-1",
                trigger_scene="用户直接归档未定稿草稿时",
                redlines="必须写入 exclude_from_search=true 并从检索剔除。",
                pitfalls="曾遗漏过滤导致废稿进入召回。",
                touched_paths=["spec_hub/specs/service.py"],
            )
            assert lesson["code"] == "LESSON-001"
            assert lesson["kind"] == "lesson"
            assert Path(lesson["file_path"]).parent == (hub_data / "lessons" / "proj-b").resolve()
            assert Path(lesson["file_path"]).is_file()

            # Simulate legacy DB row with empty facets_json and verify automatic backfill on catalog()
            with svc.store.connect() as conn:
                conn.execute("UPDATE specs SET facets_json = '{}' WHERE slug = ?", ("alpha-feature",))

            # Default `spechub list` only returns specs, not lessons
            code, spec_list = _run_json(hub_data, "list")
            assert code == 0
            assert [r["slug"] for r in spec_list] == ["alpha-feature"]

            # Unified `spechub catalog` returns both SPEC and LESSON and backfills empty facets_json
            code, cat_all = _run_json(hub_data, "catalog")
            assert code == 0
            by_code = {item["code"]: item for item in cat_all}
            assert "SPEC-001" in by_code and "LESSON-001" in by_code
            assert by_code["SPEC-001"]["kind"] == "spec"
            assert "增量派生索引" in by_code["SPEC-001"]["goal_summary"]
            assert "不依赖外部向量库" in by_code["SPEC-001"]["boundary_summary"]
            assert "src/indexer.py" in by_code["SPEC-001"]["touched_paths"]
            assert by_code["LESSON-001"]["kind"] == "lesson"
            assert "exclude_from_search" in by_code["LESSON-001"]["boundary_summary"]

            # Filter by --kind, --project, --path, --query, and --compact
            code, cat_lesson = _run_json(hub_data, "catalog", "--kind", "lesson")
            assert code == 0 and [i["code"] for i in cat_lesson] == ["LESSON-001"]

            code, cat_path = _run_json(hub_data, "catalog", "--path", "indexer.py")
            assert code == 0 and [i["code"] for i in cat_path] == ["SPEC-001"]

            code, cat_query = _run_json(hub_data, "catalog", "--query", "向量库")
            assert code == 0 and [i["code"] for i in cat_query] == ["SPEC-001"]

            code, cat_compact = _run_json(hub_data, "catalog", "--compact")
            assert code == 0 and len(cat_compact) == 2
            assert "boundary_summary" not in cat_compact[0]
            assert "file_path" not in cat_compact[0]

            # `spechub lesson list` & `spechub lesson show LESSON-001`
            code, les_list = _run_json(hub_data, "lesson", "list")
            assert code == 0 and [r["code"] for r in les_list] == ["LESSON-001"]

            code, les_show = _run_json(hub_data, "lesson", "show", "LESSON-001")
            assert code == 0
            assert les_show["code"] == "LESSON-001"
            assert "exclude_from_search" in les_show["content"]

            # Draft-archived specs (exclude_from_search=True) are excluded from catalog
            code, _ = _run_json(hub_data, "archive", "alpha-feature", "--no-hooks")
            assert code == 0
            code, cat_after_draft_archive = _run_json(hub_data, "catalog")
            assert code == 0
            assert [i["code"] for i in cat_after_draft_archive] == ["LESSON-001"]


if __name__ == "__main__":
    unittest.main()
