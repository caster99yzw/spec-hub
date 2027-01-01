"""Unit tests for permanent repository `verify/*.md` scanner, prompts, and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

from spec_hub.runtime.bindings import AgentBindings
from spec_hub.core.verify import start_managed
from spec_hub.cli import main as cli_main
from spec_hub.core.project import ProjectRegistry
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths
from spec_hub.database import SQLiteStore
from spec_hub.core.verify import parse_verify_ref
from spec_hub.core.verify_run import VERIFY_OUTPUT_DIR_ENV, prepare_verify_output_dir
from spec_hub.core.verify_scan import (
    VerifyScanner,
    discover_workspace_repos,
    extract_verify_title,
    list_project_verifies,
)
from spec_hub.core.verify import plan_verifications, render_verify_case_prompt
from spec_hub.core.verify_recovery import VerifyRecovery


def _run_json(data_dir: Path, *args: str) -> tuple[int, dict | list]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_main(["--data-dir", str(data_dir), *args, "--json"])
    return code, json.loads(buf.getvalue())


class TestVerifies(unittest.TestCase):
    def test_recovery_without_workbench_filters_closed_missing_and_live(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            service = SpecService(resolve_paths(root / "hub"))
            service.projects.register("app", root)
            spec = service.new_spec("one", project_name="app", no_hooks=True)
            bindings = AgentBindings(service.store)
            runtime = Mock(store=service.store)
            runtime.live_summaries.return_value = [
                dict(spec_id=spec["id"], mode="verify", thread_id=None, claude_session_id="live")
            ]
            recovery = VerifyRecovery(runtime)
            for sid in ("z", "closed", "gone", "live", "a"):
                output = root / sid
                if sid != "gone":
                    output.mkdir()
                bindings.record_start(session_id=sid, spec_id=spec["id"], project_id=spec["project_id"],
                                      mode="verify", label="smoke", cwd=str(root),
                                      claude_session_id=sid, output_dir=str(output))
            recovery.mark_session_closed_by_user("closed")
            with patch("spec_hub.core.verify_recovery.transcript._claude_session_transcript_exists", return_value=True):
                items = recovery.list_resumable_verify_sessions(spec["id"])
                self.assertEqual([item["prior_session_id"] for item in items], ["z", "a"])
                recovery.mark_spec_verify_sessions_closed(spec["id"])
                self.assertEqual(recovery.list_resumable_verify_sessions(spec["id"]), [])
            runtime.start_session.assert_not_called()

    def test_closed_replacement_suppresses_stale_recovery_row(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            service = SpecService(resolve_paths(root / "hub"))
            service.projects.register("app", root)
            spec = service.new_spec("one", project_name="app", no_hooks=True)
            bindings = AgentBindings(service.store)
            runtime = Mock(store=service.store)
            runtime.live_summaries.return_value = []
            recovery = VerifyRecovery(runtime)
            for sid in ("old", "new"):
                bindings.record_start(session_id=sid, spec_id=spec["id"], project_id=spec["project_id"],
                                      mode="verify", label="smoke", cwd=str(root),
                                      claude_session_id="same", output_dir=str(root))
            recovery.mark_session_closed_by_user("new")
            with patch("spec_hub.core.verify_recovery.transcript._claude_session_transcript_exists", return_value=True):
                self.assertEqual(recovery.list_resumable_verify_sessions(spec["id"]), [])

    def test_legacy_recovery_honors_close_per_native_session(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            service = SpecService(resolve_paths(root / "hub"))
            service.projects.register("app", root)
            spec = service.new_spec("one", project_name="app", no_hooks=True)
            bindings = AgentBindings(service.store)
            runtime = Mock(store=service.store)
            runtime.live_summaries.return_value = []
            recovery = VerifyRecovery(runtime)
            for sid, native in (("old", "same"), ("other", "independent"), ("new", "same")):
                bindings.record_start(session_id=sid, spec_id=spec["id"], project_id=spec["project_id"],
                                      mode="verify", label="smoke", cwd=str(root),
                                      claude_session_id=native, output_dir=None)
            recovery.mark_session_closed_by_user("new")
            with patch("spec_hub.core.verify_recovery.transcript._claude_session_transcript_exists", return_value=True):
                items = recovery.list_resumable_verify_sessions(spec["id"])
                self.assertEqual([item["prior_session_id"] for item in items], ["other"])

    def test_plan_rejects_ambiguous_workspace_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            for group in ("first", "second"):
                cases = root / ".xbd/repos" / group / ".xbd/repos/lib/verify"
                cases.mkdir(parents=True)
                (cases / "smoke.md").write_text("# " + group, encoding="utf-8")
            service = SpecService(resolve_paths(root / "hub"))
            service.projects.register("app", root)
            spec = service.new_spec("one", project_name="app", no_hooks=True)
            with self.assertRaisesRegex(ValueError, "lib"):
                plan_verifications(service.projects, spec, [("lib", "smoke")])
            with self.assertRaisesRegex(ValueError, "lib"):
                plan_verifications(service.projects, spec, [("app", "smoke")], ["lib"])

    def test_batch_launch_failure_stops_all_started_tabs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "verify").mkdir()
            (root / "verify/smoke.md").write_text("# Smoke", encoding="utf-8")
            service = SpecService(resolve_paths(root / "data"))
            service.projects.register("app", root)
            spec = service.new_spec("one", project_name="app", no_hooks=True)
            plans = plan_verifications(service.projects, spec, [("app", "smoke")] * 3)
            runtime = Mock()
            runtime.start_session.side_effect = [
                Mock(session_id="first"), Mock(session_id="second"), FileNotFoundError("missing agent")
            ]
            runtime.stop_session.side_effect = [OSError("stop failed"), True]
            with self.assertLogs("spec_hub.core.verify", level="ERROR"):
                with self.assertRaisesRegex(FileNotFoundError, "missing agent"):
                    start_managed(runtime, plans)
            self.assertEqual(runtime.stop_session.call_args_list, [call("first"), call("second")])

    def test_parallel_output_reservations_in_same_second(self):
        with tempfile.TemporaryDirectory() as td:
            def reserve(_):
                return prepare_verify_output_dir(td, "smoke", timestamp=datetime(2027, 1, 1))

            with ThreadPoolExecutor(max_workers=8) as pool:
                paths = list(pool.map(reserve, range(16)))
            self.assertEqual(len(set(paths)), 16)
            self.assertTrue(all(path.is_dir() for path in paths))
            self.assertIn("20270101-000000-smoke-16", {path.name for path in paths})

    def test_plan_workspace_child_without_git_agent_or_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            child = root / ".xbd/repos/lib"
            for repo in (root, child):
                (repo / "verify").mkdir(parents=True)
                (repo / "verify/smoke.md").write_text("# " + repo.name, encoding="utf-8")
            spec = dict(project="app", project_id=1, project_root_path=str(root), slug="one",
                        title="Feature", status="in_progress", file_path=str(root / "one.md"))
            projects = ProjectRegistry(SQLiteStore(resolve_paths(root / "data")))
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
                plans = plan_verifications(projects, spec, [("app", "smoke"), ("lib", "smoke.md")],
                                           ["lib,app", "lib"], "check")
                previews = [plan.preview() for plan in plans]
                with self.assertRaises(FileNotFoundError):
                    plan_verifications(projects, spec, [("app", "smoke"), ("lib", "missing")])
            self.assertEqual([p["cwd"] for p in previews], [str(root), str(child)])
            self.assertEqual([p["name"] for p in previews[1]["changed_projects"]], ["lib", "app"])
            for repo, preview in zip((root, child), previews, strict=True):
                self.assertEqual(preview["verify"]["title"], repo.name)
                self.assertIn(preview["report_path"], preview["prompt"])
                self.assertFalse((repo / "outputs").exists())

    def test_list_project_verifies_parses_titles_filters_entries_and_handles_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            # Missing verify/ directory returns empty list without raising
            empty_proj = tmp_path / "no-verify-proj"
            empty_proj.mkdir()
            assert list_project_verifies("no-verify-proj", empty_proj) == []

            # Populated verify/ directory with edge cases
            proj = tmp_path / "demo-proj"
            vdir = proj / "verify"
            vdir.mkdir(parents=True)

            # Normal H1 title
            (vdir / "b-smoke.md").write_text(
                "# 端到端冒烟验证\n\n运行完整流程并检查输出。\n",
                encoding="utf-8",
            )
            # UTF-8 BOM + code fence containing `# comment` before real H1
            (vdir / "a-perf.md").write_text(
                "\ufeff```bash\n# not a heading\necho hi\n```\n\n# 性能回归检查\n",
                encoding="utf-8",
            )
            # No H1 (only H2) -> fallback to filename stem
            (vdir / "c-no-title.md").write_text(
                "## 仅二级标题\n\n没有一级标题时回退文件名。\n",
                encoding="utf-8",
            )
            # Non-.md files and subdirectories (even one ending with .md) must be ignored
            (vdir / "helper.py").write_text("print('ignore me')\n", encoding="utf-8")
            (vdir / "notes.txt").write_text("# ignore me\n", encoding="utf-8")
            sub_e2e = vdir / "e2e"
            sub_e2e.mkdir()
            (sub_e2e / "nested.md").write_text("# Nested Should Ignore\n", encoding="utf-8")
            (vdir / "fake-dir.md").mkdir()

            cases = list_project_verifies("demo-proj", proj)
            assert [c["name"] for c in cases] == ["a-perf", "b-smoke", "c-no-title"]
            assert [c["title"] for c in cases] == ["性能回归检查", "端到端冒烟验证", "c-no-title"]
            assert all(c["project"] == "demo-proj" for c in cases)
            assert cases[0]["file_path"] == str((vdir / "a-perf.md").resolve())
            assert extract_verify_title(vdir / "missing.md") == "missing"

    def test_parse_verify_ref_and_scanner_filtering(self) -> None:
        assert parse_verify_ref("spec-hub:workbench-e2e") == ("spec-hub", "workbench-e2e")
        assert parse_verify_ref(" spec-hub : workbench-e2e.md ") == ("spec-hub", "workbench-e2e")

        for bad in ("", "no-colon", ":only-name", "only-proj:", "proj:.md"):
            with self.assertRaises(ValueError):
                parse_verify_ref(bad)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            store = SQLiteStore(resolve_paths(hub_data))
            registry = ProjectRegistry(store)

            p1 = tmp_path / "alpha"
            (p1 / "verify").mkdir(parents=True)
            (p1 / "verify" / "ui-e2e.md").write_text("# Alpha UI E2E\n", encoding="utf-8")

            p2 = tmp_path / "beta"
            p2.mkdir()  # no verify/ directory

            p3 = tmp_path / "gamma"
            (p3 / "verify").mkdir(parents=True)
            (p3 / "verify" / "fs-suite.md").write_text("# Gamma FS Suite\n", encoding="utf-8")

            registry.register("alpha", p1)
            registry.register("beta", p2)
            registry.register("gamma", p3)

            scanner = VerifyScanner(registry)

            all_cases = scanner.list_verifies()
            assert [(c["project"], c["name"]) for c in all_cases] == [
                ("alpha", "ui-e2e"),
                ("gamma", "fs-suite"),
            ]

            filtered = scanner.list_verifies(["gamma,alpha", "alpha"])
            assert [(c["project"], c["name"]) for c in filtered] == [
                ("gamma", "fs-suite"),
                ("alpha", "ui-e2e"),
            ]

            grouped = scanner.list_grouped_by_project(["alpha,beta"])
            assert [g["project"] for g in grouped] == ["alpha", "beta"]
            assert len(grouped[0]["verifies"]) == 1
            assert grouped[1]["verifies"] == []

            found = scanner.get_verify("alpha", "ui-e2e.md")
            assert found["title"] == "Alpha UI E2E"

            with self.assertRaises(FileNotFoundError):
                scanner.get_verify("alpha", "does-not-exist")

            with self.assertRaises(KeyError):
                scanner.get_verify("unknown-proj", "ui-e2e")

    def test_render_verify_prompts_inject_required_context_and_conventions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            proj_a = tmp_path / "repo-a"
            proj_b = tmp_path / "repo-b"
            verify_file = proj_b / "verify" / "workbench-e2e.md"

            spec = {
                "slug": "verify-tabs",
                "title": "多页签并行验证",
                "project": "repo-a",
                "project_root_path": str(proj_a),
                "file_path": str(tmp_path / "data" / "specs" / "repo-a" / "verify-tabs.md"),
                "status": "in_progress",
            }
            verify_case = {
                "project": "repo-b",
                "name": "workbench-e2e",
                "title": "工作台端到端验证",
                "file_path": str(verify_file),
            }

            run_dir = prepare_verify_output_dir(
                proj_b,
                "workbench-e2e",
                timestamp=datetime(2026, 12, 15, 14, 30, 0),
                create=True,
            )
            assert run_dir.exists() and run_dir.is_dir()
            assert run_dir == (proj_b / "outputs" / "verify" / "20261215-143000-workbench-e2e").resolve()

            # Same-second parallel run gets a unique suffix without colliding
            run_dir_2 = prepare_verify_output_dir(
                proj_b,
                "workbench-e2e",
                timestamp=datetime(2026, 12, 15, 14, 30, 0),
                create=True,
            )
            assert run_dir_2 == (proj_b / "outputs" / "verify" / "20261215-143000-workbench-e2e-2").resolve()

            # Preview mode (`create=False`) does not touch the filesystem
            dry_dir = prepare_verify_output_dir(
                proj_b,
                "dry-case",
                timestamp=datetime(2026, 12, 15, 14, 30, 0),
                create=False,
            )
            assert not dry_dir.exists()

            run_prompt = render_verify_case_prompt(
                spec=spec,
                verify_case=verify_case,
                verify_project_root=str(proj_b),
                changed_projects=[
                    {"name": "repo-a", "root_path": str(proj_a)},
                    {"name": "repo-b", "root_path": str(proj_b)},
                ],
                note="重点检查零清屏切换与日志报错",
                output_dir=run_dir,
            )
            assert "verify-tabs" in run_prompt
            assert spec["file_path"] in run_prompt
            assert str(proj_a) in run_prompt
            assert str(proj_b) in run_prompt
            assert str(verify_file) in run_prompt
            assert str(run_dir) in run_prompt
            assert str(run_dir / "report.md") in run_prompt
            assert VERIFY_OUTPUT_DIR_ENV in run_prompt
            assert "重点检查零清屏切换与日志报错" in run_prompt
            assert "git commit" in run_prompt and "git push" in run_prompt

    def test_cli_verify_list_and_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            hub_data = tmp_path / "hub-data"
            proj_main = tmp_path / "proj-main"
            proj_dep = tmp_path / "proj-dep"
            proj_empty = tmp_path / "proj-empty"
            (proj_main / "verify").mkdir(parents=True)
            (proj_dep / "verify").mkdir(parents=True)
            proj_empty.mkdir()

            v_main = proj_main / "verify" / "e2e-check.md"
            v_main.write_text("# 主仓 E2E 验证\n\n步骤一...\n", encoding="utf-8")
            v_dep = proj_dep / "verify" / "perf-check.md"
            v_dep.write_text("# 依赖仓性能检查\n\n步骤一...\n", encoding="utf-8")

            assert _run_json(hub_data, "project", "add", "proj-main", str(proj_main))[0] == 0
            assert _run_json(hub_data, "project", "add", "proj-dep", str(proj_dep))[0] == 0
            assert _run_json(hub_data, "project", "add", "proj-empty", str(proj_empty))[0] == 0

            code, created = _run_json(
                hub_data,
                "new",
                "demo-feature",
                "--project",
                "proj-main",
                "--title",
                "演示功能",
                "--no-hooks",
            )
            assert code == 0
            assert created["slug"] == "demo-feature"

            # `spechub verify list --json` across all projects
            code, listed = _run_json(hub_data, "verify", "list")
            assert code == 0
            assert [(i["project"], i["name"], i["title"]) for i in listed] == [
                ("proj-dep", "perf-check", "依赖仓性能检查"),
                ("proj-main", "e2e-check", "主仓 E2E 验证"),
            ]

            # Empty project returns [] safely
            code, empty_listed = _run_json(
                hub_data, "verify", "list", "--project", "proj-empty"
            )
            assert code == 0
            assert empty_listed == []

            # Comma-separated project filter
            code, subset = _run_json(
                hub_data, "verify", "list", "--project", "proj-main,proj-empty"
            )
            assert code == 0
            assert [i["name"] for i in subset] == ["e2e-check"]

            # `spechub verify run --json` with cross-project verify and changed projects
            code, run_payload = _run_json(
                hub_data,
                "verify",
                "run",
                "demo-feature",
                "--verify",
                "proj-dep:perf-check",
                "--changed-projects",
                "proj-main,proj-dep",
                "--note",
                "检查 P95 延迟",
            )
            assert code == 0
            assert run_payload["slug"] == "demo-feature"
            assert run_payload["cwd"] == str(proj_dep.resolve())
            assert run_payload["verify"]["file_path"] == str(v_dep.resolve())
            assert [p["name"] for p in run_payload["changed_projects"]] == ["proj-main", "proj-dep"]
            assert "检查 P95 延迟" in run_payload["prompt"]
            assert run_payload["output_dir"].startswith(str(proj_dep.resolve() / "outputs" / "verify"))
            assert run_payload["report_path"] == str(Path(run_payload["output_dir"]) / "report.md")
            assert run_payload["report_path"] in run_payload["prompt"]
            assert not Path(run_payload["output_dir"]).exists()  # --json dry run does not mkdir

            # `spechub verify run --print-prompt` defaults changed_projects to spec's project
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli_main(
                    [
                        "--data-dir",
                        str(hub_data),
                        "verify",
                        "run",
                        "demo-feature",
                        "--verify",
                        "proj-main:e2e-check",
                        "--print-prompt",
                    ]
                )
            printed = buf.getvalue()
            assert code == 0
            assert str(v_main.resolve()) in printed
            assert str(proj_main.resolve()) in printed

            # Default execution pre-creates output_dir and injects SPECHUB_VERIFY_OUTPUT_DIR
            launched: list[tuple[str, str | None, dict[str, str] | None]] = []

            def fake_launch(
                cwd: str,
                initial_prompt: str | None = None,
                *,
                profile,
                extra_env: dict[str, str] | None = None,
            ) -> int:
                launched.append((cwd, initial_prompt, extra_env))
                return 0

            with patch("spec_hub.cli.verifies._launch_agent_cli", fake_launch):
                code = cli_main(
                    [
                        "--data-dir",
                        str(hub_data),
                        "verify",
                        "run",
                        "demo-feature",
                        "--verify",
                        "proj-dep:perf-check",
                    ]
                )
            assert code == 0
            assert len(launched) == 1
            assert launched[0][0] == str(proj_dep.resolve())
            assert str(v_dep.resolve()) in (launched[0][1] or "")
            env_map = launched[0][2] or {}
            assert VERIFY_OUTPUT_DIR_ENV in env_map
            created_run_dir = Path(env_map[VERIFY_OUTPUT_DIR_ENV])
            assert created_run_dir.exists() and created_run_dir.is_dir()
            assert str(created_run_dir / "report.md") in (launched[0][1] or "")

            # Error handling: invalid verify ref and missing verify case
            code, err = _run_json(
                hub_data,
                "verify",
                "run",
                "demo-feature",
                "--verify",
                "bad-ref",
            )
            assert code == 1
            assert err["ok"] is False

            code, err2 = _run_json(
                hub_data,
                "verify",
                "run",
                "demo-feature",
                "--verify",
                "proj-main:missing-case",
            )
            assert code == 1
            assert err2["ok"] is False

    def test_discover_workspace_repos_recursive_subprojects_and_git_diff(self) -> None:
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_git = FakeGit()
            with patch("spec_hub.core.verify_scan._run_git", fake_git.run_scanner_git):
                root = tmp_path / "main-app"
                xbd_sub = root / ".xbd" / "repos" / "sub-engine"
                nested_submod = xbd_sub / "thirdparty" / "leaf-mod"

                fake_git.init_repo(
                    root,
                    {
                        ".gitignore": ".xbd/\n",
                        "README.md": "root\n",
                        "verify/root-e2e.md": "# Root E2E\n",
                    },
                )
                fake_git.init_repo(
                    xbd_sub,
                    {
                        ".gitignore": "thirdparty/\n",
                        ".gitmodules": '[submodule "leaf"]\n\tpath = thirdparty/leaf-mod\n',
                        "README.md": "sub\n",
                        "verify/sub-e2e.md": "# Sub E2E\n",
                    },
                )
                fake_git.init_repo(
                    nested_submod,
                    {
                        "README.md": "leaf\n",
                    },
                )

                # Modify ONLY sub-engine (root and nested leaf stay clean)
                (xbd_sub / "README.md").write_text("sub modified\n", encoding="utf-8")

                repos = discover_workspace_repos("main-app", root)
                by_name = {r["name"]: r for r in repos}
                assert list(by_name.keys()) == ["main-app", "sub-engine", "leaf-mod"]

                assert by_name["main-app"]["is_root"] is True
                assert by_name["main-app"]["dirty"] is False
                assert [v["name"] for v in by_name["main-app"]["verifies"]] == ["root-e2e"]

                assert by_name["sub-engine"]["is_root"] is False
                assert by_name["sub-engine"]["rel_path"] == ".xbd/repos/sub-engine"
                assert by_name["sub-engine"]["dirty"] is True
                assert by_name["sub-engine"]["changed_files"] == 1
                assert [v["name"] for v in by_name["sub-engine"]["verifies"]] == ["sub-e2e"]

                assert by_name["leaf-mod"]["is_root"] is False
                assert by_name["leaf-mod"]["rel_path"] == ".xbd/repos/sub-engine/thirdparty/leaf-mod"
                assert by_name["leaf-mod"]["dirty"] is False

    def test_external_symlink_verify_dir_is_owned_by_real_repo_and_deduplicated(self) -> None:
        """Symlinked `verify/` or `.md` pointing outside the project must stay owned by its real repo."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            real_proj = tmp_path / "vfx-skills"
            real_verify = real_proj / "verify"
            real_verify.mkdir(parents=True)
            real_case = real_verify / "eval-a.md"
            real_case.write_text("# Real Eval A\n", encoding="utf-8")

            # Mirror 1: whole `verify/` directory symlinked into another repo
            mirror_dir_proj = tmp_path / "marvel-host"
            mirror_dir_proj.mkdir(parents=True)
            mirror = mirror_dir_proj / "verify"
            try:
                mirror.symlink_to(real_verify, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                # Windows junctions support real path traversal without symlink privileges.
                import _winapi

                _winapi.CreateJunction(str(real_verify), str(mirror))
            assert mirror.resolve() == real_verify.resolve()

            # Mirror 2: real `verify/` directory containing both a local case and an external symlinked .md
            mixed_proj = tmp_path / "mixed-host"
            mixed_verify = mixed_proj / "verify"
            mixed_verify.mkdir(parents=True)
            (mixed_verify / "local-only.md").write_text("# Local Only\n", encoding="utf-8")
            linked = mixed_verify / "linked-eval.md"
            try:
                linked.symlink_to(real_case)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                # Hard links share content but retain their own paths. Simulate only
                # the file symlink's resolved target, leaving all other I/O real.
                linked.hardlink_to(real_case)
                resolve = Path.resolve

                def resolve_link(path: Path, strict: bool = False) -> Path:
                    return resolve(real_case if path == linked else path, strict=strict)

                self.enterContext(patch.object(Path, "resolve", resolve_link))
            assert linked.resolve() == real_case.resolve()
            assert len(list_project_verifies("mixed-host", mixed_proj, allow_external_symlinks=True)) == 2

            # Canonical repo owns its own verify
            assert [c["name"] for c in list_project_verifies("vfx-skills", real_proj)] == ["eval-a"]
            # Mirrored verify/ directory pointing outside root is excluded
            assert list_project_verifies("marvel-host", mirror_dir_proj) == []
            # Mixed verify/ keeps only local files and excludes external symlinked .md
            assert [c["name"] for c in list_project_verifies("mixed-host", mixed_proj)] == ["local-only"]

            # Scanner across all registered projects reports each physical verify file once under its real owner
            hub_data = tmp_path / "hub-data"
            store = SQLiteStore(resolve_paths(hub_data))
            registry = ProjectRegistry(store)
            registry.register("marvel-host", mirror_dir_proj)
            registry.register("mixed-host", mixed_proj)
            registry.register("vfx-skills", real_proj)

            scanner = VerifyScanner(registry)
            flat = scanner.list_verifies()
            assert [(c["project"], c["name"]) for c in flat] == [
                ("mixed-host", "local-only"),
                ("vfx-skills", "eval-a"),
            ]
            grouped = {g["project"]: g["verifies"] for g in scanner.list_grouped_by_project()}
            assert grouped["marvel-host"] == []
            assert [c["name"] for c in grouped["mixed-host"]] == ["local-only"]
            assert [c["name"] for c in grouped["vfx-skills"]] == ["eval-a"]


if __name__ == "__main__":
    unittest.main()
