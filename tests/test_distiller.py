"""Unit tests for silent Session -> LESSON distiller (transcript cleaning, thresholds, idempotency, worker)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from spec_hub.core.distill import (
    DEFAULT_DISTILL_MODEL,
    DISTILL_MODEL_ENV,
    LessonDistiller,
    _build_headless_claude_env,
    clean_claude_transcript,
    parse_distill_response,
    resolve_distill_model,
    run_headless_claude_distill,
)


def _write_transcript(path: Path, turns: list[tuple[str, str]], *, with_tool_noise: bool = True) -> None:
    lines: list[str] = []
    for role, text in turns:
        content: list[dict] = [{"type": "text", "text": text}]
        if with_tool_noise and role == "assistant":
            content.append(
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Read",
                    "input": {"file_path": "huge.txt"},
                }
            )
        if with_tool_noise and role == "user":
            content.append(
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": "X" * 5000,
                    "is_error": False,
                }
            )
            content.append(
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_2",
                    "content": "sqlite3.OperationalError: no such column: kind",
                    "is_error": True,
                }
            )
        lines.append(json.dumps({"type": role, "message": {"role": role, "content": content}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestDistiller(unittest.TestCase):
    def test_clean_claude_transcript_strips_tool_noise_and_keeps_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tfile = Path(td) / "sess.jsonl"
            _write_transcript(
                tfile,
                [
                    ("user", "请帮我加 kind 列 <system-reminder>internal</system-reminder>"),
                    ("assistant", "好的，我去修改 sqlite.py"),
                    ("user", "报错了，旧库没有 kind 列却提前建了索引"),
                    ("assistant", "确认根因：SCHEMA_SQL 里不能在迁移前对新列建索引"),
                    ("user", "以后迁移新列的索引必须放到 _migrate() 里建"),
                ],
            )
            digest = clean_claude_transcript(tfile)
            assert digest.user_turns == 3
            assert digest.assistant_turns == 2
            assert "internal" not in digest.digest_text
            assert "X" * 100 not in digest.digest_text
            assert "sqlite3.OperationalError: no such column: kind" in digest.digest_text
            assert "迁移新列的索引必须放到 _migrate() 里建" in digest.digest_text

    def test_parse_distill_response_handles_no_lesson_and_json(self) -> None:
        for incomplete in ("", "{}", "NO_LESSON\nsource unavailable"):
            with self.assertRaises(ValueError):
                parse_distill_response(incomplete)
        assert parse_distill_response("NO_LESSON") is None
        assert parse_distill_response("no_lesson\n") is None

        payload = {
            "category": "环境与平台陷阱",
            "title": "SQLite 迁移新增列的索引必须放在 _migrate 中",
            "trigger_scene": "为已有 SQLite 表新增列并加索引时",
            "redlines": "- 禁止在 SCHEMA_SQL 中直接为新增列 CREATE INDEX",
            "pitfalls": "- 曾导致老库启动报 no such column 错误",
            "touched_paths": ["spec_hub/database.py"],
        }
        parsed = parse_distill_response(f"```json\n{json.dumps(payload, ensure_ascii=False)}\n```")
        assert parsed is not None
        assert parsed["category"] == "环境与平台陷阱"
        assert parsed["title"] == payload["title"]
        assert parsed["touched_paths"] == ["spec_hub/database.py"]

    def test_distiller_skips_short_sessions_handles_no_lesson_and_persists_lesson_idempotently(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_dir = tmp_path / "demo-proj"
            proj_dir.mkdir()

            svc = SpecService(resolve_paths(hub_data))
            svc.projects.register("demo", proj_dir)
            spec = svc.new_spec("demo-spec", project_name="demo", title="演示规格", no_hooks=True)

            # 1. Short session (< 3 user turns) -> skipped without invoking LLM
            short_t = tmp_path / "short.jsonl"
            _write_transcript(short_t, [("user", "hi"), ("assistant", "hello")], with_tool_noise=False)
            svc.specs.record_spec_claude_session(
                spec_id=spec["id"],
                claude_session_id="uuid-short",
                transcript_path=str(short_t),
                mode="implement",
                cwd=str(proj_dir),
            )

            # 2. Normal session returning NO_LESSON -> skipped
            no_les_t = tmp_path / "no-lesson.jsonl"
            _write_transcript(
                no_les_t,
                [("user", "第一步"), ("assistant", "done"), ("user", "第二步"), ("user", "第三步")],
                with_tool_noise=False,
            )
            svc.specs.record_spec_claude_session(
                spec_id=spec["id"],
                claude_session_id="uuid-no-lesson",
                transcript_path=str(no_les_t),
                mode="implement",
                cwd=str(proj_dir),
            )

            # 3. Valuable session -> generates LESSON-001 and enters unified catalog
            good_t = tmp_path / "good.jsonl"
            _write_transcript(
                good_t,
                [
                    ("user", "实现迁移"),
                    ("assistant", "已修改"),
                    ("user", "旧库报错 no such column"),
                    ("assistant", "定位根因"),
                    ("user", "记住红线：新增列索引放 _migrate"),
                ],
            )
            svc.specs.record_spec_claude_session(
                spec_id=spec["id"],
                claude_session_id="uuid-good",
                transcript_path=str(good_t),
                mode="implement",
                cwd=str(proj_dir),
            )

            calls: list[str] = []

            def fake_llm(prompt: str, _cwd: str | None) -> str:
                calls.append(prompt)
                if "uuid-no-lesson" in prompt:
                    return "NO_LESSON"
                return json.dumps(
                    {
                        "category": "环境与平台陷阱",
                        "title": "SQLite 新增列索引必须在 _migrate 中创建",
                        "trigger_scene": "给既有 SQLite 表增量加列并建索引时",
                        "redlines": "- 新增列的 CREATE INDEX 必须位于 ALTER TABLE 之后",
                        "pitfalls": "- 放在 SCHEMA_SQL 顶部会导致老库启动直接崩溃",
                        "touched_paths": ["spec_hub/database.py"],
                        "suggestion": dict(topic="升级", scope="coding", previous="只验新库",
                                           evidence="旧库两次启动失败", rule="同时验证升级",
                                           exception="无持久化"),
                    },
                    ensure_ascii=False,
                )

            distiller = LessonDistiller(svc, llm_runner=fake_llm, auto_start=True)
            try:
                assert distiller.enqueue_pending_for_spec(spec["id"]) == 3
                assert distiller.wait_idle(timeout=5.0)
            finally:
                distiller.stop()

            # Short session never called LLM; only no-lesson and good called LLM
            assert len(calls) == 2

            links = {r["claude_session_id"]: r for r in svc.list_spec_sessions("demo-spec")}
            assert links["uuid-short"]["distill_status"] == "skipped"
            assert links["uuid-no-lesson"]["distill_status"] == "skipped"
            assert links["uuid-good"]["distill_status"] == "done"
            assert links["uuid-good"]["lesson_code"] == "LESSON-001"

            from spec_hub.core import standards
            assert len(standards.pending_ids(svc.store, spec)) == 1
            assert not standards.active(svc.store, "demo", "coding")
            # Idempotency: calling distill_session again without force does not re-run LLM
            res_again = distiller.distill_session(spec["id"], "uuid-good", force=False)
            assert res_again["idempotent"] is True
            assert len(calls) == 2

            # Generated LESSON-001 is immediately searchable via unified `catalog()`
            cat_lessons = svc.catalog(kind="lesson")
            assert [c["code"] for c in cat_lessons] == ["LESSON-001"]
            lesson = Path(cat_lessons[0]["file_path"]).read_text(encoding="utf-8")
            assert "## 红线与约束" in lesson
            assert "## 踩坑与教训" in lesson
            assert "CREATE INDEX" in cat_lessons[0]["boundary_summary"]
            assert "spec_hub/database.py" in cat_lessons[0]["touched_paths"]

    def test_headless_claude_env_falls_back_to_codemaker_hub_proxy_and_defaults_to_gemini_4_neon(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            hub_dir = fake_home / ".codemaker-hub"
            hub_dir.mkdir()
            (hub_dir / "proxy.port").write_text("15721\n", encoding="utf-8")
            (hub_dir / "settings.json").write_text(
                json.dumps({"claudeModelConfig": {"model": "gemini-4-neon[1m]"}}),
                encoding="utf-8",
            )

            # Desktop shortcut process has no ANTHROPIC_* env vars at all
            env = _build_headless_claude_env(
                base_env={"PATH": "/usr/bin", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"},
                home_dir=fake_home,
            )
            assert "CLAUDECODE" not in env
            assert "CLAUDE_CODE_ENTRYPOINT" not in env
            assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:15721"
            assert env["ANTHROPIC_AUTH_TOKEN"] == "codemaker-hub-local"
            assert env["ANTHROPIC_MODEL"] == DEFAULT_DISTILL_MODEL
            assert DEFAULT_DISTILL_MODEL.startswith("gemini-4-neon")

            # Explicit SPECHUB_DISTILL_MODEL overrides default model
            env_override = _build_headless_claude_env(
                base_env={
                    "ANTHROPIC_BASE_URL": "http://127.0.0.1:9999",
                    "ANTHROPIC_AUTH_TOKEN": "custom-tok",
                    DISTILL_MODEL_ENV: "gemini-4-neon",
                },
                home_dir=fake_home,
            )
            assert env_override["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9999"
            assert env_override["ANTHROPIC_AUTH_TOKEN"] == "custom-tok"
            assert env_override["ANTHROPIC_MODEL"] == "gemini-4-neon"
            assert resolve_distill_model(env_override) == "gemini-4-neon"

    def test_run_headless_claude_distill_passes_explicit_model_flag_and_proxy_env(self) -> None:
        captured: dict = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["env"] = dict(kwargs.get("env") or {})
            captured["creationflags"] = kwargs.get("creationflags", 0)
            res = MagicMock()
            res.returncode = 0
            res.stdout = "NO_LESSON"
            res.stderr = ""
            return res

        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            hub_dir = fake_home / ".codemaker-hub"
            hub_dir.mkdir()
            (hub_dir / "proxy.port").write_text("15721\n", encoding="utf-8")

            isolated_env = _build_headless_claude_env(
                base_env={"PATH": "/usr/bin"},
                home_dir=fake_home,
            )

            with (
                patch("spec_hub.core.distill.shutil.which", return_value="/usr/bin/claude"),
                patch(
                    "spec_hub.core.distill._build_headless_claude_env",
                    return_value=isolated_env,
                ),
                patch("spec_hub.core.distill.subprocess.run", side_effect=_fake_run),
            ):
                out = run_headless_claude_distill("hello prompt")

        assert out == "NO_LESSON"
        assert "--model" in captured["cmd"]
        model_idx = captured["cmd"].index("--model")
        assert captured["cmd"][model_idx + 1] == DEFAULT_DISTILL_MODEL
        assert captured["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:15721"
        assert captured["env"]["ANTHROPIC_AUTH_TOKEN"] == "codemaker-hub-local"
        assert captured["env"]["ANTHROPIC_MODEL"] == DEFAULT_DISTILL_MODEL
        if os.name == "nt":
            assert captured["creationflags"] & subprocess.CREATE_NO_WINDOW

    def test_busy_or_stopped_queue_keeps_retry_available(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc = SpecService(resolve_paths(root / "hub-data"))
            svc.projects.register("demo", root)
            svc.new_spec("retry", project_name="demo", no_hooks=True)
            svc.set_todo("retry", "P1", 1, checked=True)
            svc.set_status("retry", "done", no_hooks=True)
            svc.specs.merge_ext_data("retry", ext_data={"distillation": "failed", "distill_attempt": 2})
            spec = svc.specs.get("retry")
            for busy in (True, False):
                distiller = LessonDistiller(svc, auto_start=False)
                if busy:
                    self.assertTrue(distiller.enqueue(spec["id"], "__spec_batch__"))
                else:
                    distiller.stop()
                self.assertFalse(distiller.queue_archive(spec, retry=True))
                self.assertEqual(svc.specs.get("retry")["ext_data"], spec["ext_data"])

    def test_visible_launch_type_error_is_recorded_without_relaunch(self) -> None:
        self._check_failed_launch(TypeError("after draft creation"), "after draft creation")

    def test_missing_visible_draft_never_starts_background_distillation(self) -> None:
        for outcome in (None, {"lesson": {"id": 1}}):
            with self.subTest(outcome=outcome):
                self._check_failed_launch(outcome, "可见提炼未返回有效的 Lesson 草稿，请检查工作台会话和 Hook 地址")

    def _check_failed_launch(self, outcome, expected):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc = SpecService(resolve_paths(root / "hub-data"))
            svc.projects.register("demo", root)
            spec = svc.new_spec("launch-error", project_name="demo", title="Launch", no_hooks=True)
            for sid in ("one", "two"):
                transcript = root / f"{sid}.jsonl"
                _write_transcript(transcript, [("user", "start")])
                svc.specs.record_spec_claude_session(
                    spec_id=spec["id"], claude_session_id=sid, mode="implement",
                    transcript_path=str(transcript),
                )
            launcher = MagicMock(side_effect=[outcome])
            runner = MagicMock()
            distiller = LessonDistiller(
                svc, visible_distill_launcher=launcher, llm_runner=runner,
                auto_start=False, min_user_turns=1,
            )
            result = distiller.distill_spec_pending(spec["id"])
            self.assertEqual(result["status"], "failed")
            launcher.assert_called_once()
            runner.assert_not_called()
            links = svc.list_spec_sessions("launch-error")
            self.assertEqual(len(links), 2)
            for link in links:
                self.assertEqual(link["distill_status"], "failed")
                self.assertEqual(link["distill_error"], expected)

    def test_visible_distill_consolidates_multiple_sessions_per_spec_and_skips_deleted_spec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proj_dir = tmp / "demo-proj"
            proj_dir.mkdir()
            paths = resolve_paths(tmp / "hub-data")
            svc = SpecService(paths)
            svc.projects.register("demo", proj_dir)
            spec = svc.new_spec("multi-sess-spec", project_name="demo", title="多会话合并提炼", no_hooks=True)

            t1 = tmp / "sess-1.jsonl"
            t2 = tmp / "sess-2.jsonl"
            t_short = tmp / "sess-short.jsonl"
            _write_transcript(
                t1,
                [
                    ("user", "开始做 P1"),
                    ("assistant", "完成初版"),
                    ("user", "不对，不要硬编码"),
                    ("assistant", "已改配置化"),
                    ("user", "可以了"),
                ],
            )
            _write_transcript(
                t2,
                [
                    ("user", "跑 verify"),
                    ("assistant", "发现性能退化"),
                    ("user", "排查 N+1"),
                    ("assistant", "已改为聚合查询"),
                    ("user", "全绿"),
                ],
            )
            _write_transcript(t_short, [("user", "hi")])

            svc.specs.record_spec_claude_session(
                spec_id=spec["id"], claude_session_id="csid-1", mode="implement", transcript_path=str(t1)
            )
            svc.specs.record_spec_claude_session(
                spec_id=spec["id"], claude_session_id="csid-2", mode="verify", transcript_path=str(t2)
            )
            svc.specs.record_spec_claude_session(
                spec_id=spec["id"], claude_session_id="csid-short", mode="chat", transcript_path=str(t_short)
            )

            launched_calls: list[tuple] = []

            def fake_launcher(*, spec, claude_session_id, transcript_path, extra_transcript_paths):
                launched_calls.append((spec["slug"], claude_session_id, transcript_path, extra_transcript_paths))
                lesson = svc.lessons.create(
                    project_name="demo",
                    title="合并提炼教训",
                    status="draft",
                    source_spec_slug=spec["slug"],
                    source_session_id=claude_session_id,
                )
                return {"lesson": lesson}

            distiller = LessonDistiller(
                svc,
                visible_distill_launcher=fake_launcher,
                auto_start=True,
                min_user_turns=3,
            )
            try:
                # Multiple pending sessions collapse into ONE batch enqueue and ONE visible LESSON card
                self.assertEqual(distiller.enqueue_pending_for_spec(spec["id"]), 1)
                self.assertTrue(distiller.wait_idle(timeout=5.0))
            finally:
                distiller.stop()

            self.assertEqual(len(launched_calls), 1)
            self.assertEqual(launched_calls[0][1], "csid-1")
            self.assertEqual(launched_calls[0][2], str(t1))
            self.assertEqual(launched_calls[0][3], [str(t2)])

            links = {r["claude_session_id"]: r for r in svc.list_spec_sessions("multi-sess-spec")}
            self.assertEqual(links["csid-1"]["distill_status"], "done")
            self.assertEqual(links["csid-2"]["distill_status"], "done")
            self.assertEqual(links["csid-1"]["lesson_id"], links["csid-2"]["lesson_id"])
            self.assertEqual(links["csid-short"]["distill_status"], "skipped")

            # Deleted spec orphan session must be marked `skipped` (not `failed`)
            spec_del = svc.new_spec("to-delete-spec", project_name="demo", title="待删 Spec", no_hooks=True)
            svc.specs.record_spec_claude_session(
                spec_id=spec_del["id"], claude_session_id="orphan-csid", mode="implement"
            )
            with patch.object(svc.specs, "get_by_id", return_value=None):
                orphan_res = distiller.distill_session(spec_del["id"], "orphan-csid", force=False)
            self.assertEqual(orphan_res["status"], "skipped")
            self.assertEqual(orphan_res["reason"], "spec_deleted")


if __name__ == "__main__":
    unittest.main()
