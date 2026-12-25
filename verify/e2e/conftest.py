"""Isolated E2E fixtures for Spec Hub Workbench (strictly under `outputs/verify/`)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5.0)
    except Exception:
        pass
    if proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        else:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=5.0)
        except Exception:
            pass


def _init_git_repo(repo_dir: Path, initial_files: dict[str, str]) -> None:
    """Create a real local git repo with an initial commit so `git status --porcelain` works."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in initial_files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "e2e@spec-hub.local"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "SpecHub E2E"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)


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
def workbench_output_dir() -> Path:
    env_dir = os.environ.get("SPECHUB_VERIFY_OUTPUT_DIR", "").strip()
    if env_dir:
        out = Path(env_dir).expanduser().resolve()
    else:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        out = (REPO_ROOT / "outputs" / "verify" / f"{ts}-workbench-e2e").resolve()
    out.mkdir(parents=True, exist_ok=True)
    return out


@pytest.fixture(scope="session")
def live_workbench(workbench_output_dir: Path) -> Iterator[LiveWorkbench]:
    """Launch a real `spechub ui` process backed by an isolated data dir inside `outputs/verify/`."""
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

    # Guardrail: never touch repository's real `data/` directory.
    assert data_dir.resolve() != (REPO_ROOT / "data").resolve()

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

    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    server_log_path = workbench_output_dir / "server.log"

    env = os.environ.copy()
    env["SPECHUB_PTY_CMD"] = "cmd.exe" if sys.platform == "win32" else "/bin/sh"
    env["PYTHONUTF8"] = "1"

    log_fh = open(server_log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "spec_hub.cli",
            "--data-dir",
            str(data_dir),
            "ui",
            "--port",
            str(port),
            "--no-browser",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )

    try:
        # Wait for /api/health to come up
        deadline = time.time() + 20.0
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                r = httpx.get(f"{base_url}/api/health", timeout=1.0)
                if r.status_code == 200 and r.json().get("ok"):
                    healthy = True
                    break
            except Exception:
                pass
            time.sleep(0.2)

        if not healthy:
            log_fh.flush()
            tail = server_log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"spechub ui failed to start on port {port}:\n{tail}")

        # Seed isolated projects and an in_progress spec with phases/TODOs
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

        yield LiveWorkbench(
            base_url=base_url,
            port=port,
            pid=proc.pid,
            output_dir=workbench_output_dir,
            data_dir=data_dir,
            screenshots_dir=screenshots_dir,
            alpha_root=alpha_root,
            beta_root=beta_root,
            unrelated_root=unrelated_root,
            spec_slug="e2e-multi-verify",
            server_log_path=server_log_path,
        )
    finally:
        _terminate_process_tree(proc)
        log_fh.close()
        assert proc.poll() is not None, "spechub ui server process must not linger after teardown"


@pytest.fixture(scope="session")
def browser():
    """Launch headless Chromium, falling back to system Edge/Chrome if needed."""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    launched = None
    last_err: Exception | None = None
    for kwargs in (
        {"headless": True},
        {"channel": "msedge", "headless": True},
        {"channel": "chrome", "headless": True},
    ):
        try:
            launched = pw.chromium.launch(**kwargs)
            break
        except Exception as exc:
            last_err = exc
    if launched is None:
        pw.stop()
        raise RuntimeError(f"Unable to launch Playwright browser: {last_err}")

    try:
        yield launched
    finally:
        launched.close()
        pw.stop()
