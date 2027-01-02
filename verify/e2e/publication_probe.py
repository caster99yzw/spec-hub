"""Local Git fixture checks, also run in the controlled archive terminal."""
import os
from pathlib import Path
import subprocess
import sys


def run(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, timeout=20,
        capture_output=True, encoding="utf-8", env={**os.environ, "GIT_ALLOW_PROTOCOL": "file"},
    ).stdout.strip()


def check_targets(case, root, *, unique=True, worktree="release"):
    case = case.resolve(strict=True)
    if root.resolve(strict=True) != case / worktree or Path(run(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("unexpected worktree")
    if Path(run(root, "rev-parse", "--absolute-git-dir")).resolve() != root / ".git":
        raise ValueError("unexpected git directory")
    for mode in ([], ["--push"]):
        urls = run(root, "remote", "get-url", *mode, "--all", "origin").splitlines()
        if not urls or (unique and len(urls) != 1):
            raise ValueError("ambiguous origin")
        for url in urls:
            remote = Path(url)
            # Reject network or out-of-case paths before any filesystem lookup.
            if not remote.is_absolute() or remote.parent != case or remote.resolve(strict=True) != remote:
                raise ValueError("non-local origin")
            if (Path(run(remote, "rev-parse", "--absolute-git-dir")).resolve() != remote
                    or run(remote, "rev-parse", "--is-bare-repository") != "true"):
                raise ValueError("origin is not bare")
            if unique and remote.resolve() != case / "offline.git":
                raise ValueError("unexpected origin")


if __name__ == "__main__":
    root = Path.cwd()
    data = Path(os.environ["SPECHUB_DATA_DIR"])
    check_targets(data.parent, root)
    run(root, "add", "--", "VERSION" if (root / "VERSION").exists() else "feature.txt")
    run(root, "commit", "-m", "synthetic release")
    if (data / "fail-build").exists():
        (data / "build-error").write_text("synthetic build failure", encoding="ascii")
        sys.exit(1)
    head = run(root, "rev-parse", "HEAD")
    (data / "build.txt").write_text(head, encoding="ascii")
    (data / "ready.txt").write_text(f"[ARCHIVE_READY {sys.argv[1]} {head} {sys.argv[2]}]", encoding="ascii")
