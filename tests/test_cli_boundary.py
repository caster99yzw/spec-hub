"""Ordinary CLI commands must run without loading workbench or starting workers."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


class CliBoundaryTests(unittest.TestCase):
    def test_previews_without_workbench(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(sys.modules),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected child process")),
            patch("threading.Thread.start", side_effect=AssertionError("unexpected worker")),
        ):
            # Other tests import the application at collection time. Exercise a fresh CLI import.
            forbidden = (
                "spec_hub.app", "spec_hub_web", "spec_hub.api", "spec_hub.runtime.desktop",
                "spec_hub.runtime.terminal", "spec_hub.runtime.agent",
                "fastapi", "uvicorn", "winpty", "webview",
            )
            for name in list(sys.modules):
                if name == "spec_hub" or name.startswith("spec_hub."):
                    del sys.modules[name]
            for name in forbidden:
                sys.modules[name] = None

            from spec_hub.cli import main

            project = Path(tmp) / "demo"
            (project / "verify").mkdir(parents=True)
            (project / "verify" / "sample.md").write_text("# Sample", encoding="utf-8")

            def run(*args):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(main(["--data-dir", tmp, *args, "--json"]), 0)
                return json.loads(output.getvalue())

            run("project", "add", "demo", str(project))
            run("new", "one", "--project", "demo", "--no-hooks")
            self.assertEqual(run("catalog")[0]["slug"], "one")
            self.assertIn("idea", run("create-session", "--project", "demo", "--query", "idea")["prompt"])
            self.assertIn("one", run("review", "prompt", "spec", "one")["prompt"])
            preview = run("verify", "run", "one", "--verify", "demo:sample")
            self.assertIn("sample.md", preview["prompt"])
            self.assertFalse(Path(preview["output_dir"]).exists())
            self.assertEqual(run("lesson", "distill", "one")["results"], [])
