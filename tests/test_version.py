import io
import json
import re
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from datetime import date
from pathlib import Path

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.cli import main


class VersionTests(unittest.TestCase):
    def run_version(self, *args, expected=0):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(list(args)), expected)
        return output.getvalue()

    def test_release_versions_match(self):
        root = Path(__file__).resolve().parents[1]
        with chdir(root):
            result = json.loads(self.run_version("version", "--json"))
        assert result == {
            "tool_version": __version__,
            "release_date": __release_date__,
            "repo_version": __version__,
        }
        assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
        assert date.fromisoformat(__release_date__).isoformat() == __release_date__
        readme = (root / "README.md").read_text(encoding="utf-8")
        assert f"仓库版本 **v{__version__}**" in readme
        assert f"对应工具版本 **v{__version__}**" in readme
        assert f"版本日期 **{__release_date__}**" in readme
        assert json.loads(readme.split("```json", 1)[1].split("```", 1)[0]) == result

    def test_version_distinguishes_checkout_without_creating_data(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            data = Path(tmp) / "data"
            args = ["--data-dir", str(data), "version"]
            self.assertEqual(self.run_version(*args), f"Tool: {__version_display__}\nRepository: N/A\n")
            project = Path("pyproject.toml")
            project.write_text('[project]\nname="other"\nversion="1.0.0"', encoding="utf-8")
            self.assertIsNone(json.loads(self.run_version(*args, "--json"))["repo_version"])
            project.write_text('[project]\nname="spec-hub"\nversion="9.8.7"', encoding="utf-8")
            result = json.loads(self.run_version(*args, "--json"))
            self.assertEqual(result["repo_version"], "9.8.7")
            self.assertEqual(result["tool_version"], __version__)
            self.assertFalse(data.exists())

    def test_invalid_repository_version(self):
        for content in ("[broken", '[project]\nname="spec-hub"'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp, chdir(tmp):
                Path("pyproject.toml").write_text(content, encoding="utf-8")
                result = json.loads(self.run_version("version", "--json", expected=1))
                self.assertIn("pyproject.toml", result["error"])
