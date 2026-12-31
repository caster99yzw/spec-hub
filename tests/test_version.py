import json
import re
from datetime import date
from pathlib import Path

import pytest

from spec_hub import __release_date__, __version__, __version_display__
from spec_hub.cli import main


def test_release_versions_match(monkeypatch, capsys):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(root)
    assert main(["version", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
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


def test_version_distinguishes_checkout_without_creating_data(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    args = ["--data-dir", str(data), "version"]
    assert main(args) == 0
    assert capsys.readouterr().out == f"Tool: {__version_display__}\nRepository: N/A\n"
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="other"\nversion="1.0.0"')
    assert main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["repo_version"] is None
    project.write_text('[project]\nname="spec-hub"\nversion="9.8.7"')
    assert main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["repo_version"] == "9.8.7"
    assert result["tool_version"] == __version__
    assert not data.exists()


@pytest.mark.parametrize("content", ["[broken", '[project]\nname="spec-hub"'])
def test_invalid_repository_version(tmp_path, monkeypatch, capsys, content):
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text(content)
    assert main(["version", "--json"]) == 1
    assert "pyproject.toml" in json.loads(capsys.readouterr().out)["error"]
