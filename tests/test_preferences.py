"""Unit tests for Preference parsing, project overlay, scope filtering, and Review CLI."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spec_hub.cli import main as cli_main
from spec_hub.core.preferences import format_preference_index, load_preferences, parse_preference_file
from spec_hub.core.review_snapshot import review_round
from spec_hub.core.spec import SpecService
from spec_hub.core.workflow import WorkflowState
from spec_hub.core.workflow_store import WorkflowStore
from spec_hub.config import get_builtin_preferences_dir, resolve_paths


def _run_cli(data_dir: Path, *args: str) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(["--data-dir", str(data_dir), *args])
    return code, out.getvalue(), err.getvalue()


def _write_pref(
    directory: Path,
    filename: str,
    *,
    pref_id: str,
    title: str,
    scope: str,
    body: str,
    default_severity: str = "important",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fp = directory / filename
    fp.write_text(
        f"---\n"
        f"id: {pref_id}\n"
        f"title: {title}\n"
        f"scope: {scope}\n"
        f"default_severity: {default_severity}\n"
        f"---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return fp


class TestPreferencesAndReviewCli(unittest.TestCase):
    def test_decisions_are_atomic_scoped_and_change_review_baseline(self):
        from spec_hub.core import standards

        with tempfile.TemporaryDirectory() as td:
            svc = SpecService(resolve_paths(Path(td) / "data"))
            svc.projects.register("one", td)
            doc = svc.new_spec("example", project_name="one", title="Example", no_hooks=True)
            store = svc.store

            def propose(topic, evidence, rule):
                return standards.suggest(store, doc, scope="coding", topic=topic, previous="以前",
                                         evidence=evidence, rule=rule, exception="临时讨论")["id"]

            def change(items):
                standards.decide(store, standards.review(store)["version"], items)

            first = propose("布局", "第一条", "合并入口")
            second = propose("布局", "第二条", "保留入口")
            batch = [dict(id=first, action="accept", local=False, rule="合并入口"),
                     dict(id=second, action="accept", local=True, rule="保留入口")]
            with self.assertRaises(ValueError):
                change(batch)
            self.assertEqual(standards.active(store, "one", "coding"), [])
            with patch("spec_hub.core.review_snapshot.snapshot", return_value={"a": "original"}):
                review_round(store, doc, "P1", 1, "compare")
                change(batch[:1])
                scope = review_round(store, doc, "P1", 2, "compare")
                self.assertTrue(scope["rules_changed"] and scope["full_read"])
                change(batch[1:])
                self.assertEqual(standards.active(store, "one", "coding")[0]["rule"], "保留入口")
                self.assertEqual(standards.active(store, "elsewhere", "coding")[0]["rule"], "合并入口")
                self.assertEqual(propose("布局", "再遇到", "保留入口"), second)
                changed = standards.suggest(store, doc, scope="coding", topic="布局", previous="以前",
                                             evidence="新反例", rule="保留入口", exception="限移动设备")
                self.assertEqual(changed["state"], "pending")
                with self.assertRaisesRegex(ValueError, "明确选择"):
                    change([dict(id=changed["id"], action="accept", rule="保留入口")])
                change([dict(id=second, action="revoke")])
                self.assertEqual(standards.active(store, "one", "coding")[0]["rule"], "合并入口")
                self.assertTrue(review_round(store, doc, "P1", 3, "compare")["rules_changed"] is False)
            third = propose("时间", "计时", "先记录")
            fourth = propose("成本", "成本", "先估算")
            change([dict(id=i, action="accept", local=True, rule=r) for i, r in
                    ((third, "先记录"), (fourth, "先估算"))])
            self.assertEqual(len(standards.active(store, "one", "coding")), 3)
            svc.projects.remove("one")
            svc.projects.register("one", td)
            self.assertEqual([r["id"] for r in standards.active(store, "one", "coding")], [first])

    def test_inherited_empty_package_path_uses_current_preferences(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / "spec_hub"
            assets = package / "assets"
            stale = package / "reviews" / "preferences"
            _write_pref(
                assets / "preferences", "pref-current.md", pref_id="pref-current",
                title="Current", scope="coding", body="## 规范\n- **Check** the current rules.",
            )
            with patch("spec_hub.config.ASSETS_DIR", assets), patch.dict(
                "os.environ", SPECHUB_PREFERENCES_DIR=str(stale),
            ):
                for state in ("missing", "empty", "empty-overlay", "metadata"):
                    if state == "empty":
                        stale.mkdir(parents=True, exist_ok=True)
                    elif state == "empty-overlay":
                        (stale / "demo").mkdir()
                    elif state == "metadata":
                        (stale / ".gitkeep").touch()
                    with self.subTest(state=state):
                        code, output, err = _run_cli(root / "data", "pref", "list", "--json")
                        self.assertEqual(code, 0, err)
                        self.assertEqual([row["id"] for row in json.loads(output)], ["pref-current"])
                        self.assertEqual(stale.exists(), state != "missing")
                        paths = resolve_paths(root / "data")
                        self.assertEqual(paths.agent_env["SPECHUB_PREFERENCES_DIR"], str(assets / "preferences"))

                _write_pref(
                    stale / "demo", "custom.MD", pref_id="pref-project",
                    title="Project", scope="coding", body="## 规范\n- **Check** the project rules.",
                )
                code, output, err = _run_cli(root / "data", "pref", "list", "--project", "demo", "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual([row["id"] for row in json.loads(output)], ["pref-project"])

            external = root / "empty"
            with patch.dict("os.environ", SPECHUB_PREFERENCES_DIR=str(external)):
                self.assertEqual(resolve_paths(root / "data").preferences_dir, external)

    def test_manual_review_baselines_are_isolated_and_missing_is_not_clean(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data = Path(td) / "data"
            service = SpecService(resolve_paths(data))
            service.projects.register("demo", Path(td))
            service.new_spec("manual", project_name="demo", title="Manual", no_hooks=True)

            def read_scope(series, number):
                code, out, err = _run_cli(
                    data, "review", "prompt", "coding", "manual", "--phase", "P1",
                    "--series", series, "--round", str(number), "--json",
                )
                self.assertEqual(code, 0, err)
                return json.loads(out)["scope"]

            with patch("spec_hub.core.review_snapshot.snapshot", return_value={"a": "original"}) as scan:
                read_scope("a", 1)
                self.assertIsNone(read_scope("b", 2)["changed"])
                self.assertEqual(read_scope("a", 2)["changed"], [])
                scan.return_value = {"b": "new"}
                self.assertEqual(read_scope("a", 3)["changed"], ["a", "b"])
                scan.return_value = None
                self.assertIsNone(read_scope("a", 3)["changed"])

    def test_review_uses_persisted_codex_thread(self):
        from spec_hub.runtime.bindings import AgentBindings

        with tempfile.TemporaryDirectory() as td:
            service = SpecService(resolve_paths(Path(td) / "data"))
            service.projects.register("demo", Path(td))
            doc = service.new_spec("thread", project_name="demo", no_hooks=True)
            AgentBindings(service.store).record_start(
                session_id="sid", claude_session_id=None, spec_id=doc["id"],
                project_id=doc["project_id"], mode="create", label="", cwd=td,
            )

            def scope(number):
                state = WorkflowState(slug=doc["slug"], wf="S1", task="review",
                                      review_round=number, version=number + 1)
                with patch.object(WorkflowStore, "get_state", return_value=state), patch(
                    "spec_hub.core.review_snapshot.snapshot", return_value={"/@spec": "same"}
                ):
                    return review_round(service.store, doc, None, None, None, domain="spec")

            with service.store.connect() as conn:
                conn.execute(
                    "INSERT INTO agent_bindings(session_id, slug, cwd, role, profile, thread_id) VALUES (?, ?, ?, ?, ?, ?)",
                    ("sid", doc["slug"], td, "main", '{"agent":"codex"}', "original"),
                )
            self.assertTrue(scope(1)["full_read"])
            self.assertFalse(scope(2)["full_read"])
            for thread in ("replacement", None):
                with service.store.connect() as conn:
                    conn.execute("UPDATE agent_bindings SET thread_id=? WHERE session_id='sid'", (thread,))
                result = scope(2)
                self.assertTrue(result["context_lost"])
                self.assertTrue(result["full_read"])
                self.assertEqual(result["round"], 2)

    def test_document_review_requires_same_session_and_available_baseline(self):
        for domain, phase in (("spec", "S1"), ("lesson", "L1")):
            with self.subTest(domain=domain), tempfile.TemporaryDirectory() as td:
                service = SpecService(resolve_paths(Path(td) / "data"))
                doc = {"slug": "draft", "status": "draft", "project_root_path": td}

                def scope(number, inputs):
                    state = WorkflowState(
                        slug="draft", wf=phase, task="review", review_round=number,
                        version=number + 3, max_rounds=2,
                    )
                    with patch.object(WorkflowStore, "get_state", return_value=state), patch(
                        "spec_hub.core.review_snapshot._review_inputs", return_value=inputs
                    ):
                        return review_round(service.store, doc, None, None, None, domain=domain)

                before = {"/@spec": "a", "/@session": ["sid", "thread"]}
                self.assertTrue(scope(1, before)["full_read"])
                current = {**before, "/@spec": "b"}
                self.assertFalse(scope(2, current)["full_read"])
                for inputs in (None, {"/@spec": "b"}, {**current, "/@session": ["sid", "new"]}):
                    result = scope(2, inputs)
                    self.assertTrue(result["context_lost"])
                    self.assertTrue(result["full_read"])
                    self.assertEqual(result["round"], 2)

    def test_builtin_preferences_are_valid_and_cover_all_scopes(self) -> None:
        builtin_dir = get_builtin_preferences_dir()
        self.assertTrue(builtin_dir.is_dir())
        prefs = load_preferences(builtin_dir)
        ids = {p.id for p in prefs}
        expected = {
            "pref-architecture",
            "pref-consistency",
            "pref-code-health",
            "pref-test-verify",
            "pref-docs-version",
            "pref-ux-minimalism",
            "pref-collaboration",
        }
        self.assertEqual(ids, expected)
        for pref in prefs:
            self.assertTrue(pref.highlights, f"{pref.id} should expose concise highlights")
            self.assertEqual(pref.origin, "global")

        spec_ids = {p.id for p in load_preferences(builtin_dir, scope="spec")}
        coding_ids = {p.id for p in load_preferences(builtin_dir, scope="coding")}
        lesson_ids = {p.id for p in load_preferences(builtin_dir, scope="lesson")}
        self.assertIn("pref-architecture", spec_ids)
        self.assertIn("pref-collaboration", spec_ids)
        self.assertNotIn("pref-code-health", spec_ids)
        self.assertEqual(coding_ids, expected)
        self.assertEqual(
            lesson_ids,
            {"pref-architecture", "pref-docs-version", "pref-test-verify", "pref-collaboration"},
        )

    def test_parse_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            no_fm = root / "bad1.md"
            no_fm.write_text("# No frontmatter\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_preference_file(no_fm)

            missing_scope = root / "bad2.md"
            missing_scope.write_text("---\nid: pref-x\ntitle: X\n---\n\nBody\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_preference_file(missing_scope)

            bad_scope = root / "bad3.md"
            bad_scope.write_text(
                "---\nid: pref-x\ntitle: X\nscope: invalid\n---\n\nBody\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_preference_file(bad_scope)

            bad_id = root / "bad4.md"
            bad_id.write_text(
                "---\nid: BAD ID!\ntitle: X\nscope: spec\n---\n\nBody\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                parse_preference_file(bad_id)

    def test_project_overlay_replaces_in_place_and_appends_new(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prefs_dir = Path(td) / "preferences"
            _write_pref(
                prefs_dir,
                "01-arch.md",
                pref_id="pref-arch",
                title="Global Arch",
                scope="spec, coding",
                body="## 规范\n- **第一性原理**：全局规则。",
            )
            _write_pref(
                prefs_dir,
                "02-docs.md",
                pref_id="pref-docs",
                title="Global Docs",
                scope="all",
                body="## 规范\n- **文档同步**：全局文档。",
            )
            _write_pref(
                prefs_dir / "alpha",
                "override-arch.md",
                pref_id="pref-arch",
                title="Alpha Arch Override",
                scope="coding",
                body="## 规范\n- **Alpha 架构红线**：项目覆盖。",
            )
            _write_pref(
                prefs_dir / "alpha",
                "extra-alpha.md",
                pref_id="pref-alpha-only",
                title="Alpha Extra",
                scope="spec, lesson",
                body="## 规范\n- **Alpha 专属**：附加规则。",
            )

            merged = load_preferences(prefs_dir, project="ALPHA")
            self.assertEqual([p.id for p in merged], ["pref-arch", "pref-docs", "pref-alpha-only"])
            self.assertEqual(merged[0].title, "Alpha Arch Override")
            self.assertEqual(merged[0].origin, "project:alpha")
            self.assertEqual(merged[0].scopes, ("coding",))
            self.assertEqual(merged[1].origin, "global")
            self.assertEqual(merged[2].origin, "project:alpha")

            # After override narrowed pref-arch to coding-only, spec scope should exclude it.
            spec_only = load_preferences(prefs_dir, project="alpha", scope="spec")
            self.assertEqual([p.id for p in spec_only], ["pref-docs", "pref-alpha-only"])

            index_text = format_preference_index(merged)
            self.assertIn("pref-arch", index_text)
            self.assertIn("[project:alpha]", index_text)
            self.assertIn("Alpha 架构红线", index_text)

            with self.assertRaises(ValueError):
                load_preferences(prefs_dir, project="../escape")
            with self.assertRaises(ValueError):
                load_preferences(prefs_dir, scope="unknown")

    @patch.dict("os.environ", SPECHUB_PREFERENCES_DIR="")
    def test_cli_pref_list_and_review_prompt_for_all_three_domains(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "hub-data"
            proj_dir = root / "demo-proj"
            proj_dir.mkdir()

            paths = resolve_paths(data_dir)
            self.assertTrue(paths.preferences_dir.is_dir())

            _write_pref(
                paths.preferences_dir,
                "pref-architecture.md",
                pref_id="pref-architecture",
                title="架构红线",
                scope="spec, coding, lesson",
                body="## 规范\n- **重构必全删**：不留兼容层。",
            )
            _write_pref(
                paths.preferences_dir,
                "pref-code-health.md",
                pref_id="pref-code-health",
                title="代码健康度",
                scope="coding",
                body="## 规范\n- **反空壳**：不做无意义包装。",
            )
            _write_pref(
                paths.preferences_dir / "demo",
                "pref-demo.md",
                pref_id="pref-demo-rule",
                title="Demo 专属规则",
                scope="spec, coding, lesson",
                body="## 规范\n- **Demo 约束**：覆盖生效。",
            )

            service = SpecService(paths)
            service.projects.register("demo", proj_dir)
            spec = service.new_spec("demo-feature", project_name="demo", title="Demo Feature", no_hooks=True)
            lesson = service.lessons.create(
                project_name="demo",
                title="不要硬编码黑名单",
                category="架构与规范",
                trigger_scene="编写审查脚本时",
                redlines="- 严禁在脚本里硬编码关键词黑白名单。",
                pitfalls="- 硬编码导致误报。",
                touched_paths=["demo/reviewer.py"],
                source_spec_slug=spec["slug"],
            )

            # 1) spechub pref list --project demo --scope spec --json
            code, stdout, stderr = _run_cli(
                data_dir, "pref", "list", "--project", "demo", "--scope", "spec", "--json"
            )
            self.assertEqual(code, 0, stderr)
            listed = json.loads(stdout)
            self.assertEqual([p["id"] for p in listed], ["pref-architecture", "pref-demo-rule"])
            self.assertEqual(listed[1]["origin"], "project:demo")

            # 2) spechub review prompt spec <slug>
            code, stdout, stderr = _run_cli(data_dir, "review", "prompt", "spec", spec["slug"])
            self.assertEqual(code, 0, stderr)
            self.assertIn("Spec 阶段内 Review", stdout)
            self.assertIn("[TASK:passed]", stdout)
            self.assertIn("[TASK:review]", stdout)
            self.assertIn("[TASK:escalated]", stdout)
            self.assertIn("pref-demo-rule", stdout)
            self.assertNotIn("pref-code-health", stdout)

            # 3) spechub review prompt coding <slug> --phase P1 --json
            code, stdout, stderr = _run_cli(
                data_dir, "review", "prompt", "coding", spec["slug"], "--phase", "P1", "--json"
            )
            self.assertEqual(code, 0, stderr)
            coding_payload = json.loads(stdout)
            self.assertEqual(coding_payload["domain"], "coding")
            self.assertEqual(coding_payload["phase"], "P1")
            self.assertEqual(
                [p["id"] for p in coding_payload["preferences"]],
                ["pref-architecture", "pref-code-health", "pref-demo-rule"],
            )
            self.assertIn("**P1：", coding_payload["prompt"])
            self.assertIn("[TASK:passed]", coding_payload["prompt"])

            # 4) spechub review prompt lesson <LESSON-NNN>
            code, stdout, stderr = _run_cli(data_dir, "review", "prompt", "lesson", lesson["code"])
            self.assertEqual(code, 0, stderr)
            self.assertIn("Lesson 阶段内 Review", stdout)
            self.assertIn(lesson["code"], stdout)
            self.assertIn("pref-demo-rule", stdout)
            self.assertIn("[TASK:escalated]", stdout)


if __name__ == "__main__":
    unittest.main()
