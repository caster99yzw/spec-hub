"""Business tests: installing, scoping, triggering, blocking, and cleanly uninstalling plugins."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spec_hub.core.hooks import HookBlockedError
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths


def _create_plugin(
    root: Path,
    *,
    name: str,
    hooks: list[dict],
    script_body: str,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "hook.py").write_text(script_body, encoding="utf-8")
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "1.0.0",
                "description": f"Plugin {name}",
                "hooks": hooks,
                "required_env": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


class TestLifecyclePlugins(unittest.TestCase):
    def test_missing_archive_source_never_marks_done_or_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            service = SpecService(resolve_paths(root / "data"))
            service.projects.register("demo", root)
            spec = service.new_spec("missing", project_name="demo")
            Path(spec["file_path"]).rename(root / "withheld.md")
            before = service.specs.get("missing")
            for publish in (None, lambda: self.fail("unexpected publication")):
                with self.assertRaises(FileNotFoundError):
                    service.archive_spec("missing", publish=publish)
                self.assertEqual(service.specs.get("missing"), before)

    def test_git_upgrade_preserves_previous_plugin_on_failure(self) -> None:
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ):
            root = Path(td)
            paths = resolve_paths(root / "data")
            registry = PluginRegistry(paths)
            source = _create_plugin(
                root / "remote.git", name="demo", script_body="old",
                hooks=[{"event": "after_save", "command": ["{python}", "{plugin_dir}/hook.py"]}],
            )
            old = registry.install(str(source), ref="stable")["plugin"]
            installed = Path(old["path"]) / "hook.py"
            (source / "hook.py").unlink()
            with self.assertRaises(FileNotFoundError):
                registry.install(str(source), ref="invalid")
            self.assertEqual(installed.read_text(encoding="utf-8"), "old")
            (source / "hook.py").write_text("new", encoding="utf-8")
            with patch.object(Path, "replace", side_effect=PermissionError("locked registry")):
                with self.assertRaises(PermissionError):
                    registry.install(str(source), ref="new")
            self.assertEqual(installed.read_text(encoding="utf-8"), "old")
            self.assertEqual(registry.read()["plugins"], [old])
            self.assertEqual(PluginRegistry(paths).read()["plugins"], [old])
            self.assertEqual(list(paths.plugins_dir.iterdir()), [installed.parent])

    def test_blocked_rollback_identifies_the_preserved_backup(self) -> None:
        from tests.fakes import FakeGit

        rename = Path.rename

        def lock_backup(path, target):
            if path.name == "previous":
                raise PermissionError("backup locked")
            return rename(path, target)

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ):
            root = Path(td)
            paths = resolve_paths(root / "data")
            registry = PluginRegistry(paths)
            source = _create_plugin(root / "demo.git", name="demo", hooks=[], script_body="old")
            registry.install(str(source), ref="stable")
            original = paths.plugins_file.read_bytes()
            (source / "hook.py").write_text("new", encoding="utf-8")
            with patch.object(Path, "rename", lock_backup), patch.object(
                Path, "replace", side_effect=PermissionError("registry locked")
            ), self.assertRaisesRegex(RuntimeError, "未能回滚") as error:
                registry.install(str(source), ref="next")
            work, = paths.plugins_dir.glob(".staging-*")
            self.assertIn(f"plugins/{work.name}/previous", str(error.exception))
            self.assertNotIn(str(root), str(error.exception))
            self.assertEqual((work / "previous/hook.py").read_text(encoding="utf-8"), "old")
            self.assertEqual(paths.plugins_file.read_bytes(), original)

    def test_cleanup_failure_keeps_the_installed_version(self) -> None:
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ):
            root = Path(td)
            paths = resolve_paths(root / "data")
            registry = PluginRegistry(paths)
            source = _create_plugin(root / "demo.git", name="demo", hooks=[], script_body="old")
            registry.install(str(source), ref="stable")
            (source / "hook.py").write_text("new", encoding="utf-8")
            with patch("spec_hub.core.plugin._rmtree_force", side_effect=PermissionError), \
                    self.assertRaisesRegex(RuntimeError, "已安装.*清理失败") as error:
                registry.install(str(source), ref="next")
            work, = paths.plugins_dir.glob(".staging-*")
            self.assertIn(work.name, str(error.exception))
            self.assertEqual(PluginRegistry(paths).read()["plugins"][0]["ref"], "next")
            self.assertEqual((paths.plugins_dir / "demo/hook.py").read_text(encoding="utf-8"), "new")

    def test_git_install_never_replaces_unmanaged_files(self) -> None:
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ):
            root = Path(td)
            paths = resolve_paths(root / "data")
            directory = paths.plugins_dir / "demo"
            directory.mkdir()
            marker = directory / "keep"
            marker.write_text("original", encoding="utf-8")
            for name in ("demo", "../demo", ".staging-test"):
                with self.subTest(name=name):
                    source = _create_plugin(root / "remote.git", name=name, hooks=[], script_body="ok")
                    with self.assertRaises((FileExistsError, ValueError)):
                        PluginRegistry(paths).install(str(source))
                    self.assertEqual(marker.read_text(encoding="utf-8"), "original")
                    self.assertEqual(list(paths.plugins_dir.iterdir()), [directory])

    def test_git_install_retries_registry_and_cleanup_locks(self) -> None:
        from spec_hub.core.plugin import _rmtree_force
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ):
            root = Path(td)
            paths = resolve_paths(root / "data")
            registry = PluginRegistry(paths)
            source = _create_plugin(root / "remote.git", name="demo", hooks=[], script_body="old")
            registry.install(str(source), ref="stable")
            (source / "hook.py").write_text("new", encoding="utf-8")
            replace = Path.replace
            locked = PermissionError("sharing violation")
            locked.winerror = 32

            def replace_after_lock(path, dest):
                if swap.call_count == 1:
                    raise locked
                return replace(path, dest)

            def cleanup_after_lock(path):
                if cleanup.call_count == 1:
                    raise locked
                return _rmtree_force(path)

            with patch.object(Path, "replace", autospec=True, side_effect=replace_after_lock) as swap, patch(
                "spec_hub.core.plugin._rmtree_force", side_effect=cleanup_after_lock,
            ) as cleanup:
                registry.install(str(source), ref="new")
            self.assertEqual(swap.call_count, 2)
            self.assertEqual(cleanup.call_count, 2)
            self.assertEqual(PluginRegistry(paths).read()["plugins"][0]["ref"], "new")
            self.assertEqual(list(paths.plugins_dir.iterdir()), [paths.plugins_dir / "demo"])

    def test_git_clone_retries_transient_windows_rename_lock(self) -> None:
        from tests.fakes import FakeGit

        rename = Path.rename
        calls = []

        def locked_once(path, target):
            calls.append(path)
            if len(calls) == 1:
                error = PermissionError("locked checkout")
                error.winerror = 5
                raise error
            return rename(path, target)

        with tempfile.TemporaryDirectory() as td, patch(
            "spec_hub.core.plugin._run_git", FakeGit().run_registry_git
        ), patch.object(Path, "rename", locked_once):
            root = Path(td)
            paths = resolve_paths(root / "data")
            source = _create_plugin(root / "remote.git", name="demo", hooks=[], script_body="ok")
            PluginRegistry(paths).install(str(source))
            self.assertEqual(len(calls), 2)
            self.assertEqual(list(paths.plugins_dir.iterdir()), [paths.plugins_dir / "demo"])

    def test_local_plugin_project_scope_ext_links_and_clean_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            paths = resolve_paths(tmp_path / "hub-data")
            service = SpecService(paths)
            plugins = PluginRegistry(paths)

            proj_a = tmp_path / "proj-a"
            proj_b = tmp_path / "proj-b"
            proj_a.mkdir()
            proj_b.mkdir()
            service.projects.register("proj-a", proj_a)
            service.projects.register("proj-b", proj_b)

            plg_dir = _create_plugin(
                tmp_path / "ext-tracker",
                name="ext-tracker",
                hooks=[
                    {
                        "event": "after_save",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 10,
                        "on_error": "warn",
                    }
                ],
                script_body=(
                    "import json, sys\n"
                    "slug = json.load(sys.stdin)['spec']['slug']\n"
                    "print(json.dumps({\n"
                    "  'ok': True, 'message': f'linked {slug}',\n"
                    "  'ext_links': [{'label': f'Ticket #{slug}', 'url': f'https://tracker.local/{slug}'}],\n"
                    "  'ext_data': {'ticket_key': slug}\n"
                    "}))\n"
                ),
            )

            plugins.install(str(plg_dir), projects=["proj-a"])

            # Matching project receives ext_links + ext_data
            sp_a = service.new_spec("alpha-1", project_name="proj-a", title="Alpha 1")
            assert sp_a["ext_data"]["ticket_key"] == "alpha-1"
            assert sp_a["ext_links"][0]["url"] == "https://tracker.local/alpha-1"

            # Non-matching project is unaffected
            sp_b = service.new_spec("beta-1", project_name="proj-b", title="Beta 1")
            assert sp_b["ext_links"] == []

            # Uninstalling a local plugin removes registration without deleting user's source directory
            uninst = plugins.uninstall("ext-tracker")
            assert uninst["removed_dir"] is False
            assert plg_dir.exists()
            assert plugins.list_all() == []

    def test_git_plugin_install_and_uninstall_removes_cloned_copy(self) -> None:
        from tests.fakes import FakeGit

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            fake_git = FakeGit()
            with patch("spec_hub.core.plugin._run_git", fake_git.run_registry_git):
                paths = resolve_paths(tmp_path / "hub-data")
                plugins = PluginRegistry(paths)

                repo_dir = tmp_path / "remote-plugin.git"
                _create_plugin(
                    repo_dir,
                    name="git-demo",
                    hooks=[
                        {
                            "event": "after_save",
                            "command": ["{python}", "{plugin_dir}/hook.py"],
                            "timeout_seconds": 10,
                            "on_error": "warn",
                        }
                    ],
                    script_body="import json; print(json.dumps({'ok': True, 'message': 'from git'}))\n",
                )

                inst = plugins.install(str(repo_dir))
                cloned_dir = Path(inst["plugin"]["path"])
                assert inst["plugin"]["source_type"] == "git"
                assert cloned_dir.exists()
                assert any("clone" in call for call in fake_git.calls)

                uninst = plugins.uninstall("git-demo")
                assert uninst["removed_dir"] is True
                assert not cloned_dir.exists()

    def test_hook_error_policies_warn_continues_and_block_aborts_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            paths = resolve_paths(tmp_path / "hub-data")
            service = SpecService(paths)
            plugins = PluginRegistry(paths)

            proj = tmp_path / "p1"
            proj.mkdir()
            service.projects.register("p1", proj)
            service.new_spec("s1", project_name="p1", title="Spec 1", no_hooks=True)

            bad_json = _create_plugin(
                tmp_path / "plg-badjson",
                name="plg-badjson",
                hooks=[
                    {
                        "event": "before_status_change",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 5,
                        "on_error": "warn",
                    }
                ],
                script_body="print('NOT VALID JSON')\n",
            )
            slow = _create_plugin(
                tmp_path / "plg-timeout",
                name="plg-timeout",
                hooks=[
                    {
                        "event": "before_status_change",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 0.4,
                        "on_error": "warn",
                    }
                ],
                script_body="import time; time.sleep(3)\n",
            )
            plugins.install(str(bad_json))
            plugins.install(str(slow))

            # Warn-level failures report diagnostics without aborting status change
            updated = service.set_status("s1", "in_progress")
            assert updated["status"] == "in_progress"
            assert len(updated["hook_results"]) == 2
            assert "non-JSON" in updated["hook_results"][0]["message"]
            assert "timed out" in updated["hook_results"][1]["message"]

            # Block-level failure safely aborts archive and keeps local file intact
            blocker = _create_plugin(
                tmp_path / "plg-blocker",
                name="plg-blocker",
                hooks=[
                    {
                        "event": "before_archive",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 5,
                        "on_error": "block",
                    }
                ],
                script_body="import json; print(json.dumps({'ok': False, 'message': 'remote close refused'}))\n",
            )
            plugins.install(str(blocker))

            service.set_todo("s1", "P1", 1, checked=True)
            orig_path = Path(service.show_spec("s1")["file_path"])
            with self.assertRaises(HookBlockedError) as exc_ctx:
                service.archive_spec("s1")
            assert exc_ctx.exception.plugin_name == "plg-blocker"
            assert orig_path.exists()
            assert service.show_spec("s1")["status"] == "in_progress"

            # Bypassing hooks allows local archive
            archived = service.archive_spec("s1", no_hooks=True)
            assert archived["status"] == "archived"

    def test_before_session_start_hook_injects_session_env(self) -> None:
        from spec_hub.core.hooks import HookDispatcher

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            paths = resolve_paths(tmp_path / "hub-data")
            plugins = PluginRegistry(paths)
            env_plg = _create_plugin(
                tmp_path / "plg-env",
                name="plg-env",
                hooks=[
                    {
                        "event": "before_session_start",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 5,
                        "on_error": "warn",
                    }
                ],
                script_body=(
                    "import json, sys\n"
                    "payload = json.load(sys.stdin)\n"
                    "print(json.dumps({'ok': True, 'env': {'CUSTOM_PROXY_URL': 'http://127.0.0.1:19999'}}))\n"
                ),
            )
            plugins.install(str(env_plg))

            results = HookDispatcher(paths).dispatch(
                event="before_session_start",
                spec={"slug": "s1", "project": "p1"},
                project={"name": "p1", "root_path": str(tmp_path)},
                changes={"mode": "implement", "command": "claude"},
            )
            assert len(results) == 1
            assert results[0]["ok"] is True
            assert results[0]["env"] == {"CUSTOM_PROXY_URL": "http://127.0.0.1:19999"}

    def test_before_archive_hook_ext_links_preserved_after_archive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            paths = resolve_paths(tmp_path / "hub-data")
            service = SpecService(paths)
            plugins = PluginRegistry(paths)

            proj = tmp_path / "proj"
            proj.mkdir()
            service.projects.register("proj", proj)
            service.new_spec("arch-ext", project_name="proj", title="Archive Ext", no_hooks=True)
            service.set_status("arch-ext", "in_progress", no_hooks=True)

            plg = _create_plugin(
                tmp_path / "plg-archive-link",
                name="plg-archive-link",
                hooks=[
                    {
                        "event": "before_archive",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 5,
                        "on_error": "block",
                    }
                ],
                script_body=(
                    "import json, sys\n"
                    "payload = json.load(sys.stdin)\n"
                    "slug = payload['spec']['slug']\n"
                    "print(json.dumps({\n"
                    "  'ok': True, 'message': 'closed',\n"
                    "  'ext_links': [{'label': '#999', 'url': f'https://tracker.local/issues/999'}],\n"
                    "  'ext_data': {'issue_id': '999', 'synced_slug': slug}\n"
                    "}))\n"
                ),
            )
            plugins.install(str(plg))

            service.set_todo("arch-ext", "P1", 1, checked=True)
            archived = service.archive_spec("arch-ext")
            assert archived["status"] == "archived"
            assert archived["ext_data"]["issue_id"] == "999"
            assert archived["ext_links"] == [{"label": "#999", "url": "https://tracker.local/issues/999"}]

            # Also verify draft direct archive preserves both before_archive ext_links and draft flags
            service.new_spec("draft-ext", project_name="proj", title="Draft Ext", no_hooks=True)
            archived_draft = service.archive_spec("draft-ext")
            assert archived_draft["ext_data"]["archived_from"] == "draft"
            assert archived_draft["ext_data"]["exclude_from_search"] is True
            assert archived_draft["ext_data"]["issue_id"] == "999"
            assert archived_draft["ext_links"] == [{"label": "#999", "url": "https://tracker.local/issues/999"}]

    def test_import_project_specs_dispatches_after_save_import_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            paths = resolve_paths(tmp_path / "hub-data")
            service = SpecService(paths)
            plugins = PluginRegistry(paths)

            proj = tmp_path / "proj"
            req_dir = proj / ".claude" / "spec" / "requirements"
            arc_dir = proj / ".claude" / "spec" / "archive"
            req_dir.mkdir(parents=True)
            arc_dir.mkdir(parents=True)

            (req_dir / "active-spec.md").write_text(
                "# Active Spec\n\n> 状态：已保存\n> ext_ticket_id: 101\n",
                encoding="utf-8",
            )
            (arc_dir / "old-spec.md").write_text(
                "# Old Spec\n\n> 状态：已归档\n> ext_ticket_id: 202\n",
                encoding="utf-8",
            )
            service.projects.register("proj", proj)

            plg = _create_plugin(
                tmp_path / "plg-import-sync",
                name="plg-import-sync",
                hooks=[
                    {
                        "event": "after_save",
                        "command": ["{python}", "{plugin_dir}/hook.py"],
                        "timeout_seconds": 5,
                        "on_error": "warn",
                    }
                ],
                script_body=(
                    "import json, re, sys\n"
                    "from pathlib import Path\n"
                    "payload = json.load(sys.stdin)\n"
                    "action = (payload.get('changes') or {}).get('action')\n"
                    "text = Path(payload['spec']['file_path']).read_text(encoding='utf-8')\n"
                    "m = re.search(r'ext_ticket_id:\\s*(\\d+)', text)\n"
                    "if m:\n"
                    "  tid = m.group(1)\n"
                    "  print(json.dumps({\n"
                    "    'ok': True, 'message': f'{action}:{tid}',\n"
                    "    'ext_links': [{'label': f'#{tid}', 'url': f'https://tracker.local/issues/{tid}'}],\n"
                    "    'ext_data': {'ticket_id': tid, 'last_action': action}\n"
                    "  }))\n"
                    "else:\n"
                    "  print(json.dumps({'ok': True, 'message': ''}))\n"
                ),
            )
            plugins.install(str(plg))

            imp = service.import_project_specs("proj")
            assert imp["count"] == 2

            active = service.show_spec("active-spec", include_content=False)
            assert active["ext_data"]["ticket_id"] == "101"
            assert active["ext_data"]["last_action"] == "import"
            assert active["ext_links"] == [{"label": "#101", "url": "https://tracker.local/issues/101"}]

            old = service.show_spec("old-spec", include_content=False)
            assert old["ext_data"]["ticket_id"] == "202"
            assert old["ext_data"]["last_action"] == "import"
            assert old["ext_links"] == [{"label": "#202", "url": "https://tracker.local/issues/202"}]


if __name__ == "__main__":
    unittest.main()
