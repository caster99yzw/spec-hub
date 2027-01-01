"""Unit tests for P1: intake_pull plugin contract, SQLite intake pool, and CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from spec_hub.cli import main as cli_main
from spec_hub.core.intake import IntakeRepository, pull_intake_plugins
from spec_hub.core.hooks import HookDispatcher
from spec_hub.core.plugin import PluginRegistry
from spec_hub.core.spec import SpecService
from spec_hub.config import resolve_paths


def _create_intake_plugin(root: Path, *, name: str, script_body: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pull.py").write_text(script_body, encoding="utf-8")
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "name": name,
                "version": "1.0.0",
                "description": f"Mock intake plugin {name}",
                "hooks": [
                    {
                        "event": "intake_pull",
                        "command": ["{python}", "{plugin_dir}/pull.py"],
                        "timeout_seconds": 10,
                        "on_error": "warn",
                    }
                ],
                "required_env": [],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


class TestIntakeRepository(unittest.TestCase):
    def test_ingest_dedup_invalid_project_error_and_atomic_serial_claim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            paths = resolve_paths(tmp / "hub-data")
            service = SpecService(paths)
            repo = IntakeRepository(service.store)

            items = [
                {
                    "external_id": "101",
                    "project": "alpha",
                    "title": "Low priority alpha",
                    "description": "desc-101",
                    "priority": 1,
                    "ext_links": [{"label": "Ticket #101", "url": "https://example.local/101"}],
                    "ext_data": {"ticket_id": "101"},
                },
                {
                    "external_id": "102",
                    "project": "alpha",
                    "title": "High priority alpha",
                    "description": "desc-102",
                    "priority": 10,
                },
                {
                    "external_id": "103",
                    "project": "beta",
                    "title": "Beta task",
                    "priority": 5,
                },
                {
                    "external_id": "104",
                    "project": "unknown-proj",
                    "title": "Unregistered project item",
                },
                {
                    "external_id": "105",
                    "project": "",
                    "title": "Missing project item",
                },
            ]
            ing = repo.ingest_items("mock-src", items, registered_projects={"alpha", "beta"})
            self.assertEqual(ing["inserted"], 5)
            self.assertEqual(ing["errors"], 2)

            err_orders = repo.list_orders(status="error")
            self.assertEqual({o["external_id"] for o in err_orders}, {"104", "105"})
            self.assertTrue(all(o["reason"] for o in err_orders))

            # Claim highest priority queued order -> 102 (alpha, prio 10), then 103 (beta, prio 5)
            claimed1 = repo.claim_next_queued(spec_slug="alpha-102")
            self.assertIsNotNone(claimed1)
            assert claimed1 is not None
            self.assertEqual(claimed1["external_id"], "102")
            self.assertEqual(claimed1["status"], "claimed")
            self.assertEqual(claimed1["spec_slug"], "alpha-102")

            claimed2 = repo.claim_next_queued(spec_slug="beta-103")
            self.assertIsNotNone(claimed2)
            assert claimed2 is not None
            self.assertEqual(claimed2["external_id"], "103")

            # Re-ingesting the same items must NOT re-queue already claimed orders
            ing2 = repo.ingest_items("mock-src", items, registered_projects={"alpha", "beta"})
            self.assertEqual(ing2["inserted"], 0)
            self.assertEqual(ing2["skipped"], 2)  # 102 and 103 remain claimed
            self.assertEqual(repo.get(claimed1["id"])["status"], "claimed")

            # Skipped claimed orders must not inflate error count even if project is no longer registered
            ing3 = repo.ingest_items(
                "mock-src",
                [{"external_id": "102", "project": "removed-proj", "title": "Already claimed"}],
                registered_projects={"alpha"},
            )
            self.assertEqual(ing3["skipped"], 1)
            self.assertEqual(ing3["errors"], 0)

            # Dismiss works on queued/error but rejects claimed
            dismissed = repo.dismiss(err_orders[0]["id"], reason="not needed")
            self.assertEqual(dismissed["status"], "dismissed")
            with self.assertRaises(ValueError):
                repo.dismiss(claimed1["id"])

            # One-way terminal sync by spec_slug
            done_order = repo.mark_done_by_spec_slug("alpha-102")
            self.assertIsNotNone(done_order)
            assert done_order is not None
            self.assertEqual(done_order["status"], "done")

            # Settings persistence
            s0 = repo.get_settings()
            self.assertFalse(s0["enabled"])
            s1 = repo.update_settings(enabled=True, poll_interval_seconds=30, max_concurrent=3)
            self.assertTrue(s1["enabled"])
            self.assertEqual(s1["poll_interval_seconds"], 30)
            self.assertEqual(s1["max_concurrent"], 3)

    def test_pull_plugin_cursor_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            data_dir = tmp / "hub-data"
            paths = resolve_paths(data_dir)
            service = SpecService(paths)
            proj_dir = tmp / "proj-alpha"
            proj_dir.mkdir()
            service.projects.register("alpha", proj_dir)

            script = (
                "import json, sys\n"
                "req = json.load(sys.stdin)\n"
                "cur = req.get('cursor') or ''\n"
                "if not cur:\n"
                "    out = {\n"
                "        'ok': True,\n"
                "        'cursor': 'c-1',\n"
                "        'items': [\n"
                "            {'external_id': 'T-1', 'project': 'alpha', 'title': '修复中文标题编码', 'description': '包含中文描述与标点，绝不乱码', 'priority': 5},\n"
                "            {'external_id': 'T-2', 'project': 'ghost', 'title': 'Bad proj'},\n"
                "        ],\n"
                "    }\n"
                "else:\n"
                "    out = {'ok': True, 'cursor': 'c-2', 'items': [{'external_id': 'T-1', 'project': 'alpha', 'title': '修复中文标题编码'}]}\n"
                "print(json.dumps(out, ensure_ascii=False))\n"
            )
            plg_dir = _create_intake_plugin(tmp / "mock-intake", name="mock-intake", script_body=script)
            reg = PluginRegistry(paths)
            reg.install(str(plg_dir))

            # CLI: spechub intake pull --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--data-dir", str(data_dir), "intake", "pull", "--json"])
            self.assertEqual(rc, 0)
            pull_res = json.loads(buf.getvalue())
            self.assertEqual(pull_res["total_inserted"], 2)
            self.assertEqual(pull_res["total_errors"], 1)
            self.assertEqual(pull_res["plugins"][0]["cursor"], "c-1")

            # Second pull passes cursor='c-1' and advances to 'c-2' without duplicating T-1
            repo = IntakeRepository(service.store)
            dispatcher = HookDispatcher(paths, reg)
            res2 = pull_intake_plugins(
                repo=repo,
                dispatcher=dispatcher,
                registered_projects=["alpha"],
            )
            self.assertEqual(res2["plugins"][0]["cursor"], "c-2")
            self.assertEqual(res2["total_inserted"], 0)
            self.assertEqual(repo.get_cursor("mock-intake")["cursor"], "c-2")

            # CLI: spechub intake list --json
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["--data-dir", str(data_dir), "intake", "list", "--json"])
            self.assertEqual(rc2, 0)
            listed = json.loads(buf2.getvalue())
            self.assertEqual(len(listed), 2)
            by_ext = {o["external_id"]: o for o in listed}
            self.assertEqual(by_ext["T-1"]["status"], "queued")
            self.assertEqual(by_ext["T-1"]["title"], "修复中文标题编码")
            self.assertEqual(by_ext["T-1"]["description"], "包含中文描述与标点，绝不乱码")
            self.assertEqual(by_ext["T-2"]["status"], "error")


if __name__ == "__main__":
    unittest.main()
