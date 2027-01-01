"""Document reads and index consistency across external edits and TODO writes."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths


class DocumentSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.service = SpecService(resolve_paths(self.root / "data"))
        self.service.projects.register("demo", self.root)

    def test_detail_and_fts_share_one_read(self):
        for kind in ("spec", "lesson"):
            with self.subTest(kind=kind):
                if kind == "spec":
                    path = self.root / "linked.md"
                    path.write_text("# Old\npreviousword", encoding="utf-8")
                    rec = self.service.register_spec(path, project_name="demo")
                    show = self.service.show_spec
                else:
                    rec = self.service.lessons.create(
                        project_name="demo", title="Old", content="# Old\npreviousword"
                    )
                    path = Path(rec["file_path"])
                    show = self.service.lessons.show

                body = "# Updated\n### P1: Demo\n- [ ] replacementword\n"
                path.write_text(body, encoding="utf-8")
                stamp = rec["file_mtime_ns"] + 2_000_000_000
                os.utime(path, ns=(stamp, stamp))
                with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
                    result = show(rec["code"])
                    read.assert_called_once_with(path, encoding="utf-8")
                self.assertEqual(result["content"], body)
                self.assertEqual(result["phases"][0]["todos"][0]["text"], "replacementword")
                self.assertEqual(result["title"], "Updated")
                self.assertEqual(self.service.search_specs("previousword", kind=kind), [])
                hits = self.service.search_specs("replacementword", kind=kind)
                self.assertEqual([hit["code"] for hit in hits], [rec["code"]])

                with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
                    self.assertNotIn("content", show(rec["slug"], include_content=False))
                    read.assert_not_called()
                    self.assertEqual(show(rec["slug"])["content"], body)
                    read.assert_called_once_with(path, encoding="utf-8")
                path.unlink()
                self.assertEqual(show(rec["code"])["content"], "")

    def test_todo_indexes_the_text_written_without_reading_it_back(self):
        rec = self.service.new_spec("demo", project_name="demo", content="# Old\n")
        path = Path(rec["file_path"])
        path.write_text("# External\n### P1: Demo\n- [ ] first\n", encoding="utf-8")
        with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
            result = self.service.set_todo(rec["slug"], "P1", 1, checked=True, no_hooks=True)
            reads = [call for call in opened.call_args_list if call.args[0] == path
                     and "r" in (call.args[1] if len(call.args) > 1 else call.kwargs.get("mode", "r"))]
            self.assertEqual(len(reads), 1)
        self.assertTrue(result["phase_just_completed"])
        self.assertEqual(result["phases"], self.service.get_phases(rec["slug"])["phases"])
        self.assertIn("- [x] first", path.read_text(encoding="utf-8"))
        self.assertEqual(self.service.search_specs("first", sync=False)[0]["title"], "External")

    def test_edit_during_registration_does_not_stamp_old_content_as_current(self):
        path = self.root / "linked.md"
        path.write_text("# Old\n", encoding="utf-8")
        stamp = path.stat().st_mtime_ns + 2_000_000_000

        def edit_before_save(event, **kwargs):
            if event == "before_save":
                path.write_text("# New\n> 状态：已保存\n### P1: Demo\n- [ ] newword\n", encoding="utf-8")
                os.utime(path, ns=(stamp, stamp))
            return []

        hooks = Mock()
        hooks.dispatch.side_effect = edit_before_save
        service = SpecService(self.service.paths, hook_runner=hooks)
        rec = service.register_spec(path, project_name="demo")
        self.assertEqual(rec["title"], "New")
        self.assertEqual(rec["status"], "saved")
        detail = service.show_spec(rec["slug"])
        self.assertEqual(detail["title"], "New")
        self.assertEqual(detail["phases"][0]["todos"][0]["text"], "newword")
        self.assertEqual(service.search_specs("newword", sync=False)[0]["slug"], rec["slug"])

    def test_removal_during_detail_read_keeps_missing_file_contract(self):
        rec = self.service.new_spec("demo", project_name="demo", content="# Old\n")
        path = Path(rec["file_path"])
        original_read = Path.read_text

        def remove_after_read(target, **kwargs):
            body = original_read(target, **kwargs)
            if target == path:
                target.unlink()
            return body

        with patch.object(Path, "read_text", remove_after_read):
            detail = self.service.show_spec(rec["slug"])
        self.assertEqual(detail["content"], "")
        self.assertEqual(detail["id"], rec["id"])
        self.assertFalse(path.exists())

    def test_edit_between_stat_and_read_refreshes_cached_phases(self):
        rec = self.service.new_spec("demo", project_name="demo", content="# Old\n")
        path = Path(rec["file_path"])
        original_read = Path.read_text

        def replace_before_read(target, **kwargs):
            if target == path and target.stat().st_mtime_ns == rec["file_mtime_ns"]:
                target.write_text("# New\n### P1: Demo\n- [x] changed\n", encoding="utf-8")
                stamp = rec["file_mtime_ns"] + 2_000_000_000
                os.utime(target, ns=(stamp, stamp))
            return original_read(target, **kwargs)

        with patch.object(Path, "read_text", replace_before_read):
            detail = self.service.show_spec(rec["slug"])
        self.assertEqual(detail["title"], "New")
        self.assertEqual(detail["phases"][0]["done"], 1)
        self.assertIn("[x] changed", detail["content"])

    def test_linked_todo_only_changes_the_checkbox_byte(self):
        path = self.root / "linked.md"
        original = b"# Example\n### P1: Demo\r\n- [ ] first\n- [ ] second"
        path.write_bytes(original)
        rec = self.service.register_spec(path, project_name="demo")
        self.service.set_todo(rec["slug"], "P1", 1, checked=True)
        self.assertEqual(path.read_bytes(), original.replace(b"[ ]", b"[x]", 1))
        self.service.set_todo(rec["slug"], "P1", 1, checked=False)
        self.assertEqual(path.read_bytes(), original)
