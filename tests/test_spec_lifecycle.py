"""Business tests: end-to-end Spec lifecycle (new -> phases/TODO -> status -> search -> archive)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from spec_hub.cli import main as cli_main


def _run_json(data_dir: Path, *args: str) -> tuple[int, dict | list]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", str(data_dir), *args, "--json"])
    return code, json.loads(buf.getvalue())


class TestSpecLifecycle(unittest.TestCase):
    def test_done_cannot_hide_unfinished_phase(self):
        from spec_hub.config import resolve_paths
        from spec_hub.core.spec import SpecService
        from spec_hub.core.workflow import WorkflowEvent
        from spec_hub.core.workflow_store import WorkflowStore

        with tempfile.TemporaryDirectory() as td:
            service = SpecService(resolve_paths(Path(td) / "hub"))
            service.projects.register("test", td)
            doc = service.new_spec("one", project_name="test", title="test", no_hooks=True)
            path = Path(doc["file_path"])
            service.set_status("one", "in_progress", no_hooks=True)
            path.write_text(path.read_text("utf8").replace("- [ ]", "- [x]", 1)
                            + "\n### P2：second\n- [ ] not started\n", "utf8")
            service.sync_spec("one", force=True)
            workflow = WorkflowStore(service.store)
            workflow.dispatch("one", WorkflowEvent("PhaseDispatched", {"phase_id": "P1"}))
            for verdict in ("review", "passed"):
                state, _ = workflow.dispatch("one", WorkflowEvent("AgentTurnFinished", {
                    "turn_id": verdict, "verdict": verdict, "explicit_delivery": True}))
            assert state.task == "passed"
            with self.assertRaisesRegex(RuntimeError, "全部阶段"):
                service.set_status("one", "done", no_hooks=True)
            with self.assertRaisesRegex(RuntimeError, "全部阶段"):
                service.archive_spec("one", no_hooks=True)
            path.write_text(path.read_text("utf8").replace("- [ ] not", "- [x] not"), "utf8")
            service.set_status("one", "done", no_hooks=True)
            stamp = path.stat()
            path.write_text(path.read_text("utf8").replace("- [x] not", "- [ ] not"), "utf8")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            with self.assertRaisesRegex(RuntimeError, "全部阶段"):
                service.archive_spec("one", no_hooks=True)
            forced = service.archive_spec("one", force=True, no_hooks=True)
            assert "- [ ] not started" in Path(forced["file_path"]).read_text("utf8")

    def test_spec_full_lifecycle_from_draft_to_central_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_dir = tmp_path / "demo-proj"
            proj_dir.mkdir()

            assert _run_json(hub_data, "project", "add", "demo", str(proj_dir))[0] == 0

            # 1. Create a new spec draft
            code, created = _run_json(
                hub_data, "new", "fast-distill", "--project", "demo", "--title", "快速蒸馏管线"
            )
            assert code == 0
            assert created["status"] == "draft"
            spec_file = Path(created["file_path"])
            assert spec_file.exists()

            # 2. Check & uncheck TODO deterministically, keeping surrounding content intact
            code, phases_before = _run_json(hub_data, "phases", "fast-distill")
            assert code == 0
            assert phases_before["total"] == 1 and phases_before["done"] == 0

            code, checked = _run_json(hub_data, "todo", "check", "fast-distill", "P1", "1")
            assert code == 0
            assert checked["todo"]["checked"] is True
            assert checked["phase_just_completed"] is True
            assert "- [x] <对应需求和可观察的结果>" in spec_file.read_text(encoding="utf-8")

            code, unchecked = _run_json(hub_data, "todo", "uncheck", "fast-distill", "P1", "1")
            assert code == 0
            assert unchecked["todo"]["checked"] is False

            # 3. Transition status draft -> in_progress -> done
            code, in_prog = _run_json(hub_data, "status", "fast-distill", "in_progress")
            assert code == 0 and in_prog["status"] == "in_progress"

            _run_json(hub_data, "todo", "check", "fast-distill", "P1", "1")
            code, done = _run_json(hub_data, "status", "fast-distill", "done")
            assert code == 0 and done["status"] == "done"

            # 4. Archive moves spec into central archive/<project>/
            code, archived = _run_json(hub_data, "archive", "fast-distill")
            assert code == 0
            assert archived["status"] == "archived"
            assert archived["storage_mode"] == "central"
            archived_path = Path(archived["file_path"])
            assert archived_path.parent == (hub_data / "archive" / "demo").resolve()
            assert archived_path.exists()
            assert not spec_file.exists()

    def test_cross_project_chinese_and_english_search_with_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            p_a = tmp_path / "proj-a"
            p_b = tmp_path / "proj-b"
            p_a.mkdir()
            p_b.mkdir()

            _run_json(hub_data, "project", "add", "proj-a", str(p_a))
            _run_json(hub_data, "project", "add", "proj-b", str(p_b))

            doc_a = p_a / "fast-scan.md"
            doc_a.write_text("# 增量快速扫描\n支持异步索引与批量缓存。\n", encoding="utf-8")
            doc_b = p_b / "eval-grader.md"
            doc_b.write_text("# 独立评测框架\n支持多维度 grader 与批量缓存报告。\n", encoding="utf-8")

            _run_json(hub_data, "register", str(doc_a), "--project", "proj-a", "--status", "in_progress")
            _run_json(hub_data, "register", str(doc_b), "--project", "proj-b", "--status", "archived")

            # 3+ char Chinese trigram search
            _, res_cn3 = _run_json(hub_data, "search", "快速扫描")
            assert [r["slug"] for r in res_cn3] == ["fast-scan"]

            # 2-char Chinese search across projects
            _, res_cn2 = _run_json(hub_data, "search", "缓存")
            assert {r["slug"] for r in res_cn2} == {"fast-scan", "eval-grader"}

            # English search
            _, res_en = _run_json(hub_data, "search", "grader")
            assert [r["slug"] for r in res_en] == ["eval-grader"]

            # Project + status filter
            _, res_filtered = _run_json(
                hub_data, "search", "缓存", "--project", "proj-a", "--status", "in_progress"
            )
            assert [r["slug"] for r in res_filtered] == ["fast-scan"]

    def test_archive_recovers_file_already_moved_to_project_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_dir = tmp_path / "ext-proj"
            req_dir = proj_dir / ".claude" / "spec" / "requirements"
            arc_dir = proj_dir / ".claude" / "spec" / "archive"
            req_dir.mkdir(parents=True)
            arc_dir.mkdir(parents=True)

            doc = req_dir / "ext-done.md"
            doc.write_text("# 外部已完成方案\n\n> 状态：已保存\n", encoding="utf-8")

            assert _run_json(hub_data, "project", "add", "ext", str(proj_dir))[0] == 0
            assert _run_json(hub_data, "register", str(doc), "--project", "ext", "--status", "saved")[0] == 0

            # Simulate legacy spec:archive moving file out of requirements/ into project archive/
            moved = arc_dir / "ext-done.md"
            doc.rename(moved)

            code, archived = _run_json(hub_data, "archive", "ext-done")
            assert code == 0
            assert archived["status"] == "archived"
            dest = Path(archived["file_path"])
            assert dest.parent == (hub_data / "archive" / "ext").resolve()
            assert dest.exists()
            assert "外部已完成方案" in dest.read_text(encoding="utf-8")
            assert not moved.exists()

    def test_archive_from_draft_marks_header_and_excludes_from_search(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_dir = tmp_path / "draft-proj"
            proj_dir.mkdir()

            assert _run_json(hub_data, "project", "add", "draftp", str(proj_dir))[0] == 0
            code, created = _run_json(
                hub_data, "new", "abandoned-idea", "--project", "draftp", "--title", "废弃的探索草稿唯一词"
            )
            assert code == 0 and created["status"] == "draft"

            code, archived = _run_json(hub_data, "archive", "abandoned-idea")
            assert code == 0
            assert archived["status"] == "archived"
            assert archived["ext_data"].get("archived_from") == "draft"
            assert archived["ext_data"].get("exclude_from_search") is True

            dest = Path(archived["file_path"])
            text = dest.read_text(encoding="utf-8")
            assert "草稿直接归档" in text
            assert "不参与搜索检索" in text
            # Checkboxes from draft are not falsely marked completed
            assert "- [ ] <对应需求和可观察的结果>" in text

            # Completely excluded from full-text search (both title and slug)
            _, hits_title = _run_json(hub_data, "search", "废弃的探索草稿唯一词")
            assert hits_title == []
            _, hits_slug = _run_json(hub_data, "search", "abandoned-idea")
            assert hits_slug == []

    def test_move_central_spec_between_projects(self) -> None:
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
                hub_data, "new", "verify-proto", "--project", "proj-a", "--title", "通用校验协议"
            )
            assert code == 0
            old_path = Path(created["file_path"])
            assert old_path.exists()

            code, moved = _run_json(
                hub_data, "move", "verify-proto", "--project", "proj-b"
            )
            assert code == 0
            assert moved["project"] == "proj-b"
            assert moved["code"] == created["code"]
            new_path = Path(moved["file_path"])
            assert new_path.parent == (hub_data / "specs" / "proj-b").resolve()
            assert new_path.exists()
            assert not old_path.exists()
            assert f"> 项目：proj-b (`{proj_b.resolve()}`)" in new_path.read_text(encoding="utf-8")

            # Search index updated to new project
            _, hits_old = _run_json(hub_data, "search", "通用校验协议", "--project", "proj-a")
            assert hits_old == []
            _, hits_new = _run_json(hub_data, "search", "通用校验协议", "--project", "proj-b")
            assert [h["slug"] for h in hits_new] == ["verify-proto"]

            # Moving to the same project is a no-op
            code, same = _run_json(
                hub_data, "move", "verify-proto", "--project", "proj-b"
            )
            assert code == 0 and same["project"] == "proj-b"

    def test_parse_phase_headings_with_annotations_and_space_separators(self) -> None:
        from spec_hub.core.document import parse_spec_text

        md = (
            "# Multi-Phase Spec\n\n"
            "## 落地路径与阶段 TODO\n\n"
            "### P1：基础能力\n"
            "- [x] T1\n\n"
            "### P6（后续规划）：双向关系与解耦接入\n"
            "- [ ] T6\n\n"
            "### P7 (Optional): Follow-up cleanup\n"
            "- [ ] T7\n\n"
            "### P8 空格分隔标题\n"
            "- [ ] T8\n\n"
            "### P9（仅备注）\n"
            "- [ ] T9\n"
        )
        parsed = parse_spec_text(md)
        assert [(p.id, p.title, p.done, p.total) for p in parsed.phases] == [
            ("P1", "基础能力", 1, 1),
            ("P6", "双向关系与解耦接入", 0, 1),
            ("P7", "Follow-up cleanup", 0, 1),
            ("P8", "空格分隔标题", 0, 1),
            ("P9", "（仅备注）", 0, 1),
        ]


if __name__ == "__main__":
    unittest.main()
