"""Real headless `claude -p` E2E test for Session -> LESSON silent distillation."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from spec_hub.specs import SpecService
from spec_hub.storage import resolve_paths
from spec_hub.workbench.distiller import LessonDistiller


def _write_real_style_transcript(path: Path, turns: list[tuple[str, str]]) -> None:
    lines = [
        json.dumps(
            {
                "type": role,
                "message": {"role": role, "content": [{"type": "text", "text": text}]},
            },
            ensure_ascii=False,
        )
        for role, text in turns
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture(scope="session")
def authorized_claude_profile():
    """Resolve the one permitted override before the per-test environment is cleared."""
    config = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if os.environ.get("SPECHUB_E2E_ALLOW_CLAUDE") != "1" or not config:
        pytest.skip("Requires explicit opt-in and an authorized isolated Claude profile")
    profile = Path(config).expanduser().resolve()
    home = Path.home().resolve()
    if not profile.is_dir() or profile in (home, (home / ".claude").resolve()):
        pytest.fail("CLAUDE_CONFIG_DIR must point to a dedicated test profile")
    if not shutil.which("claude"):
        pytest.skip("claude CLI not found in PATH")
    return profile


@pytest.mark.usefixtures("isolated_distill_env")
def test_real_headless_claude_distills_lesson_and_indexes_into_catalog(
    authorized_claude_profile, native_project, workbench_output_dir, monkeypatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(authorized_claude_profile))
    hub_data = workbench_output_dir / "data"
    proj_dir = native_project

    svc = SpecService(resolve_paths(hub_data))
    svc.add_project("demo", proj_dir)
    spec = svc.new_spec(
        "sqlite-index-migration",
        project_name="demo",
        title="SQLite 增量加列迁移",
        content=(
            "# SQLite 增量加列迁移\n\n"
            "> 状态：开发中（in_progress） · 创建于 2026-12-22\n"
            "> 项目：demo\n\n"
            "## 目标\n给 specs 表新增 kind 与 facets_json 列并支持检索。\n"
        ),
        no_hooks=True,
    )

    transcript = workbench_output_dir / "real-distill-session.jsonl"
    _write_real_style_transcript(
        transcript,
        [
            ("user", "请给 specs 表加一个 kind 列，并在 SCHEMA_SQL 里加 idx_specs_kind 索引。"),
            ("assistant", "已把 kind 列和 CREATE INDEX idx_specs_kind 加到 SCHEMA_SQL 顶部。"),
            (
                "user",
                "跑真实老库时直接崩了！报 sqlite3.OperationalError: no such column: kind。"
                "原因是老库先执行 SCHEMA_SQL 时 specs 表已经存在但还没跑 _migrate 里的 ALTER TABLE ADD COLUMN kind。",
            ),
            (
                "assistant",
                "定位到根因：SCHEMA_SQL 的 executescript 会在 _migrate() 之前运行，老库上对新增列建索引必然失败。",
            ),
            (
                "user",
                "这条定成硬红线：以后任何给已有 SQLite 表新增列时，对应的新增列索引禁止写在 SCHEMA_SQL 中，"
                "必须统一放到 _migrate() 的 ALTER TABLE 之后创建，并且每次改动都必须用真实老库文件跑一次启动验证。",
            ),
        ],
    )

    svc.specs.record_spec_claude_session(
        spec_id=spec["id"],
        claude_session_id="e2e-real-claude-uuid",
        transcript_path=str(transcript),
        mode="implement",
        cwd=str(proj_dir),
    )

    distiller = LessonDistiller(svc, auto_start=False)
    result = distiller.distill_session(spec["id"], "e2e-real-claude-uuid", force=True)

    assert result["status"] == "done", f"Unexpected real claude distill result: {result}"
    assert result["lesson_code"] == "LESSON-001"

    lesson_file = Path(result["file_path"])
    assert lesson_file.is_file()
    lesson_text = lesson_file.read_text(encoding="utf-8")
    assert "## 红线与约束" in lesson_text
    assert "## 踩坑与教训" in lesson_text

    # Immediately searchable via unified `catalog()`
    cat_lessons = svc.catalog(kind="lesson")
    assert [item["code"] for item in cat_lessons] == ["LESSON-001"]
    assert cat_lessons[0]["boundary_summary"]
