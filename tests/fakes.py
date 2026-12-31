"""In-process test doubles (`FakeGit` and `FakePtyProcess`) for fast unit tests.

Real `git.exe`, real Windows ConPTY (`cmd.exe`), and real Playwright browser
integrations are verified in `verify/e2e/`.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
from pathlib import Path
from typing import Any


class FakeGit:
    """In-process fake git supporting `status --porcelain` and `clone` without spawning git.exe."""

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []

    @staticmethod
    def _norm(path: str | Path) -> str:
        return os.path.normcase(os.path.normpath(str(Path(path).resolve())))

    def init_repo(self, directory: str | Path, files: dict[str, str]) -> Path:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        (root / ".git").mkdir(exist_ok=True)
        for rel, content in files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        ignore_prefixes: list[str] = []
        gi = files.get(".gitignore", "")
        for line in gi.splitlines():
            cleaned = line.strip()
            if not cleaned or cleaned.startswith("#"):
                continue
            ignore_prefixes.append(cleaned.rstrip("/") + "/")

        self.repos[self._norm(root)] = {
            "tracked": {k.replace("\\", "/"): v for k, v in files.items()},
            "ignore_prefixes": tuple(ignore_prefixes),
        }
        return root

    def _status_porcelain(self, repo_dir: Path) -> subprocess.CompletedProcess[str]:
        state = self.repos.get(self._norm(repo_dir))
        if state is None:
            return subprocess.CompletedProcess(
                args=["git", "status"], returncode=128, stdout="", stderr="not a git repository"
            )
        tracked: dict[str, str] = state["tracked"]
        ignore_prefixes: tuple[str, ...] = state["ignore_prefixes"]
        lines: list[str] = []
        seen: set[str] = set()

        for walk_root, dirs, filenames in os.walk(repo_dir):
            if ".git" in dirs:
                dirs.remove(".git")
            rel_root = os.path.relpath(walk_root, repo_dir)
            for fname in sorted(filenames):
                rel = fname if rel_root == "." else os.path.join(rel_root, fname)
                rel_posix = rel.replace("\\", "/")
                if any(rel_posix.startswith(pref) for pref in ignore_prefixes):
                    continue
                seen.add(rel_posix)
                full = Path(walk_root) / fname
                if rel_posix not in tracked:
                    lines.append(f"?? {rel_posix}")
                else:
                    cur = full.read_text(encoding="utf-8", errors="replace")
                    if cur != tracked[rel_posix]:
                        lines.append(f" M {rel_posix}")

        for rel_posix in sorted(tracked):
            if rel_posix not in seen:
                lines.append(f" D {rel_posix}")

        stdout = ("\n".join(lines) + "\n") if lines else ""
        return subprocess.CompletedProcess(
            args=["git", "status", "--porcelain"], returncode=0, stdout=stdout, stderr=""
        )

    def run_scanner_git(
        self, args: list[str], *, cwd: Path, timeout: float = 3.0
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["-C", str(cwd), *args])
        if args and args[0] == "status":
            return self._status_porcelain(cwd)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    def run_registry_git(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        if len(cmd) >= 4 and cmd[0] == "git" and cmd[1] == "clone":
            source = Path(cmd[-2])
            dest = Path(cmd[-1])
            if not source.is_dir():
                return subprocess.CompletedProcess(
                    args=cmd, returncode=128, stdout="", stderr=f"repository '{source}' not found"
                )
            shutil.copytree(source, dest)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="unsupported fake git command")


class FakePtyProcess:
    """In-process PTY test double replacing Windows ConPTY `PtyProcess` in unit tests."""

    _pid_seq = 90_000

    def __init__(
        self,
        spawn_cmd: str | list[str],
        *,
        cwd: str,
        dimensions: tuple[int, int],
        env: dict[str, str],
    ) -> None:
        FakePtyProcess._pid_seq += 1
        self.pid = FakePtyProcess._pid_seq
        self.spawn_cmd = spawn_cmd
        self.cwd = cwd
        self.rows, self.cols = dimensions
        self.env = dict(env)
        self._alive = True
        self.writes: list[str] = []
        self._q: queue.Queue[str | None] = queue.Queue()
        self._q.put(f"{cwd}>\r\n")

    @classmethod
    def spawn(
        cls,
        spawn_cmd: str | list[str],
        *,
        cwd: str,
        dimensions: tuple[int, int],
        env: dict[str, str],
    ) -> FakePtyProcess:
        return cls(spawn_cmd, cwd=cwd, dimensions=dimensions, env=env)

    def read(self, _size: int = 4096) -> str:
        item = self._q.get()
        if item is None:
            raise EOFError("FakePtyProcess closed")
        return item

    def write(self, data: str) -> None:
        if not self._alive:
            raise OSError("FakePtyProcess is not alive")
        self.writes.append(data)
        self._q.put(data)

    def isalive(self) -> bool:
        return self._alive

    def setwinsize(self, rows: int, cols: int) -> None:
        self.rows = rows
        self.cols = cols

    def terminate(self, force: bool = True) -> None:
        if self._alive:
            self._alive = False
            self._q.put(None)

    def close(self, force: bool = True) -> None:
        self.terminate(force=force)


class FakeRpc:
    def call(self, method, params):
        if method == "model/list":
            return {"data": [
                {
                    "model": "test" if i == 1 else f"test-{i}",
                    "displayName": f"Test {i}",
                    "defaultReasoningEffort": "ultra" if i == 1 else "low",
                    "supportedReasoningEfforts": [{"reasoningEffort": "ultra" if i == 1 else "low"}],
                }
                for i in range(1, 10)
            ]}
        raise AssertionError(method)

    def close(self):
        pass
