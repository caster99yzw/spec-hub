"""Isolated E2E fixtures for Spec Hub Workbench (strictly under `outputs/verify/`)."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Iterator

import httpx
import pytest

from workbench_process import serve

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _init_git_repo(repo_dir: Path, initial_files: dict[str, str]) -> None:
    """Stage synthetic files in an unborn repository. The scanner uses git status."""
    repo_dir.mkdir(parents=True)
    for rel, content in initial_files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)


@dataclass
class LiveWorkbench:
    base_url: str
    port: int
    pid: int
    output_dir: Path
    data_dir: Path
    screenshots_dir: Path
    alpha_root: Path
    beta_root: Path
    unrelated_root: Path
    spec_slug: str
    server_log_path: Path


@pytest.fixture(scope="session")
def output_root() -> Path:
    env_dir = os.environ.get("SPECHUB_VERIFY_OUTPUT_DIR", "").strip()
    if env_dir:
        out = Path(env_dir).expanduser().resolve()
    else:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = (REPO_ROOT / "outputs" / "verify" / f"{ts}-workbench-e2e").resolve()
    if out.is_relative_to((REPO_ROOT / "data").resolve()):
        raise ValueError("Verify output cannot be inside the live data directory")
    out.mkdir(parents=True, exist_ok=True)
    return out


@pytest.fixture
def workbench_output_dir(output_root, request):
    prefix = request.path.stem.removeprefix("test_").removesuffix("_e2e")
    directory = output_root / f"{prefix}-{uuid.uuid4().hex[:8]}"
    directory.mkdir()
    return directory


def isolated_env(directory):
    home = directory / "profile"
    home.mkdir(exist_ok=True)
    data = directory / "data"
    allowed = {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "SYSTEMDRIVE",
        "TEMP", "TMP", "LANG", "USER", "USERNAME", "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
        "PLAYWRIGHT_BROWSERS_PATH",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update(
        # Windows executable lookup must not prefer a namesake in the working tree.
        NoDefaultCurrentDirectoryInExePath="1",
        HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "Roaming"),
        LOCALAPPDATA=str(home / "Local"), CODEX_HOME=str(home / ".codex"),
        CLAUDE_CONFIG_DIR=str(home / ".claude"), PYTHONUTF8="1",
        SPECHUB_DATA_DIR=str(data), SPECHUB_PREFERENCES_DIR=str(data / "preferences"),
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf",
        GIT_CONFIG_VALUE_0="true" if sys.platform == "win32" else "false",
    )
    return env


def _apply_environment(monkeypatch, env):
    for key in os.environ.keys() - env.keys():
        monkeypatch.delenv(key)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def isolate_environment(workbench_output_dir, monkeypatch):
    _apply_environment(monkeypatch, isolated_env(workbench_output_dir))


def _seed_repos(alpha_root, beta_root, unrelated_root):
    _init_git_repo(
        alpha_root,
        {
            ".gitignore": ".xbd/\noutputs/\n",
            "README.md": "# alpha-app\n",
            "verify/ui-smoke.md": "# Alpha UI 冒烟验证\n\n运行 Alpha 端到端 UI 检查。\n",
        },
    )
    _init_git_repo(
        beta_root,
        {
            ".gitignore": "outputs/\n",
            "README.md": "# beta-lib\n",
            "verify/perf-check.md": "# Beta 性能回归\n\n运行 Beta 性能基线检查。\n",
        },
    )
    # Introduce real uncommitted edits in BOTH alpha-app and nested subproject beta-lib
    (alpha_root / "README.md").write_text("# alpha-app (modified)\n", encoding="utf-8")
    (beta_root / "README.md").write_text("# beta-lib (modified)\n", encoding="utf-8")

    (unrelated_root / "verify").mkdir(parents=True, exist_ok=True)
    (unrelated_root / "verify" / "other.md").write_text("# 无关项目验证\n", encoding="utf-8")


def _seed_data(base_url, alpha_root, unrelated_root):
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        assert client.post(
            "/api/projects",
            json={"name": "alpha-app", "root_path": str(alpha_root)},
        ).status_code == 200
        assert client.post(
            "/api/projects",
            json={"name": "unrelated-proj", "root_path": str(unrelated_root)},
        ).status_code == 200

        spec_resp = client.post(
            "/api/specs",
            json={
                "slug": "e2e-multi-verify",
                "project": "alpha-app",
                "title": "端到端多页签验证演示",
                "no_hooks": True,
            },
        )
        assert spec_resp.status_code == 200
        spec_file = Path(spec_resp.json()["file_path"])
        spec_file.write_text(
            "# 端到端多页签验证演示\n\n"
            "> 状态：开发中（in_progress） · 更新于 2026-12-15\n"
            f"> 项目：alpha-app (`{alpha_root}`)\n\n"
            "## 背景\n用于 Playwright 与 ConPTY 全链路 E2E 回归。\n\n"
            "## 落地路径与阶段 TODO\n\n"
            "### P1：多页签与状态灯\n"
            "- 可执行 TODO：\n"
            "  - [ ] 验证多页签零清屏切换\n"
            "  - [ ] 验证后台 Verify 状态灯聚合\n\n"
            "### P2：Workflow 收口与持久回放\n"
            "- 可执行 TODO：\n"
            "  - [ ] 验证全 TODO 勾选后仍触发本阶段 Review\n",
            encoding="utf-8",
        )
        assert client.post(
            "/api/specs/e2e-multi-verify/status",
            json={"status": "in_progress", "no_hooks": True},
        ).status_code == 200


@contextmanager
def workbench(
    workbench_output_dir: Path, *, restart=False, port=None, agent_bin=None, app_root=REPO_ROOT,
) -> Iterator[LiveWorkbench]:
    data_dir = workbench_output_dir / "data"
    screenshots_dir = workbench_output_dir / "screenshots"
    repos_dir = workbench_output_dir / "repos"
    alpha_root = repos_dir / "alpha-app"
    # Nested xbd subproject under alpha-app/.xbd/repos/beta-lib
    beta_root = alpha_root / ".xbd" / "repos" / "beta-lib"
    # Separate unrelated registered project (must NOT appear in alpha-app's Verify modal)
    unrelated_root = repos_dir / "unrelated-proj"

    data_dir.mkdir(parents=True, exist_ok=True)
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    if not restart:
        _seed_repos(alpha_root, beta_root, unrelated_root)

    port = port or _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    server_log_path = workbench_output_dir / "server.log"
    env = isolated_env(workbench_output_dir)
    env["SPECHUB_PTY_CMD"] = "cmd.exe" if sys.platform == "win32" else "/bin/sh"
    # Keep cmd's prompt width independent of the output path and terminal wrapping.
    env["PROMPT"] = "$G"
    # Shell cases must not discover native model providers installed on the host.
    env["PATH"] = os.pathsep.join(
        folder for folder in env["PATH"].split(os.pathsep)
        if folder and not any(shutil.which(cli, path=folder) for cli in ("claude", "codex"))
    )
    if agent_bin is not None:
        env.pop("SPECHUB_PTY_CMD")
        env["PATH"] = str(agent_bin) + os.pathsep + env["PATH"]
        assert Path(shutil.which("claude", path=env["PATH"])).resolve() == agent_bin / "claude.exe"
    with serve(app_root, workbench_output_dir, port, env) as pid:
        if not restart:
            _seed_data(base_url, alpha_root, unrelated_root)
        yield LiveWorkbench(
            base_url=base_url,
            port=port,
            pid=pid,
            output_dir=workbench_output_dir,
            data_dir=data_dir,
            screenshots_dir=screenshots_dir,
            alpha_root=alpha_root,
            beta_root=beta_root,
            unrelated_root=unrelated_root,
            spec_slug="e2e-multi-verify",
            server_log_path=server_log_path,
        )
    log = server_log_path.read_text(encoding="utf-8", errors="replace")
    assert "Traceback (most recent call last)" not in log, log[-2000:]


@pytest.fixture
def agent_bin(workbench_output_dir):
    """Build a local recorder, never invoke a host Agent for offline tests."""
    directory = workbench_output_dir / "bin"
    directory.mkdir()
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; Add-Type -Path $env:PROBE_SOURCE "
         "-ReferencedAssemblies System.Web.Extensions -OutputAssembly ./claude.exe "
         "-OutputType ConsoleApplication"],
        cwd=directory, env={**os.environ, "PROBE_SOURCE": str(Path(__file__).with_name("AgentProbe.cs"))},
        check=True, timeout=30,
    )
    return directory


@pytest.fixture
def isolated_distill_env(monkeypatch, workbench_output_dir, isolate_environment):
    """Prevent headless Claude from reloading Windows user credentials from HKCU."""
    from spec_hub.workbench import distiller

    build_env = partial(
        distiller._build_headless_claude_env,
        base_env=os.environ,
        home_dir=workbench_output_dir / "profile",
    )
    monkeypatch.setattr(distiller, "_build_headless_claude_env", build_env)


@pytest.fixture
def native_project(tmp_path):
    """Native trust applies to the enclosing Git root, including for nested paths."""
    project = tmp_path.resolve() / "native-project"
    if any((parent / ".git").exists() for parent in project.parents):
        pytest.fail("Native Agent test requires a temporary directory outside a Git workspace")
    project.mkdir()
    return project


@pytest.fixture
def start_workbench(workbench_output_dir):
    def start(name, **options):
        directory = (workbench_output_dir / name).resolve()
        if directory.parent != workbench_output_dir:
            raise ValueError("Instance must be a direct child of the test output directory")
        return workbench(directory, **options)

    return start


@pytest.fixture
def reviewer_workbench(workbench_output_dir, agent_bin):
    # Reviewer derives its cwd from the imported package, independently of --data-dir.
    root = workbench_output_dir / "reviewer-repo"
    _init_git_repo(root, {"README.md": "# Isolated Reviewer workspace\n"})
    shutil.copytree(REPO_ROOT / "spec_hub", root / "spec_hub", ignore=shutil.ignore_patterns("__pycache__"))
    with workbench(workbench_output_dir, agent_bin=agent_bin, app_root=root) as hub:
        profile = httpx.get(hub.base_url + "/api/reviewer/profile").raise_for_status().json()
        assert Path(profile["repo_root"]).resolve() == root
        assert Path(profile["prompts_dir"]).resolve().is_relative_to(root)
        assert Path(profile["preferences_dir"]).resolve() == hub.data_dir / "preferences"
        yield hub

    config = workbench_output_dir / "profile/.claude.json"
    trusted = {Path(key).resolve() for key in json.loads(config.read_text(encoding="utf-8"))["projects"]}
    assert root in trusted
    assert all(path.is_relative_to(workbench_output_dir) for path in trusted)


@pytest.fixture
def probe_workbench(workbench_output_dir, agent_bin):
    with workbench(workbench_output_dir, agent_bin=agent_bin) as instance:
        yield instance


@pytest.fixture
def live_workbench(workbench_output_dir):
    with workbench(workbench_output_dir) as instance:
        yield instance


@pytest.fixture(scope="session")
def playwright_driver(output_root):
    """Resolve installed browsers without passing the caller's credentials to Node."""
    from playwright.sync_api import sync_playwright

    env = isolated_env(output_root)
    if "LOCALAPPDATA" in os.environ:
        env["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
    with pytest.MonkeyPatch.context() as patch:
        _apply_environment(patch, env)
        driver = sync_playwright().start()
    try:
        yield driver
    finally:
        driver.stop()


@pytest.fixture
def browser(playwright_driver):
    """Launch headless Chromium, falling back to system Edge/Chrome if needed."""
    launched = None
    last_err: Exception | None = None
    for kwargs in (
        {"headless": True},
        {"channel": "msedge", "headless": True},
        {"channel": "chrome", "headless": True},
    ):
        try:
            launched = playwright_driver.chromium.launch(env=dict(os.environ), **kwargs)
            break
        except Exception as exc:
            last_err = exc
    if launched is None:
        raise RuntimeError(f"Unable to launch Playwright browser: {last_err}")

    try:
        yield launched
    finally:
        launched.close()
