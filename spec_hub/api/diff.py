import difflib
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run_git_silent(args: list[str], *, cwd: str | Path, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(["git", *args], **kwargs)


def _compute_file_git_diff(file_path: str | Path | None, content: str) -> str:
    """Return unified diff vs HEAD for a tracked/untracked file inside a git repo, or '' if clean/outside git."""
    if not file_path:
        return ""
    p = Path(file_path)
    if not p.is_file():
        return ""
    try:
        resolved = p.resolve()
        top = _run_git_silent(["rev-parse", "--show-toplevel"], cwd=resolved.parent, timeout=2.0)
        if top.returncode != 0 or not top.stdout.strip():
            return ""
        repo_root = Path(top.stdout.strip()).resolve()
        rel = resolved.relative_to(repo_root).as_posix()

        res = _run_git_silent(["diff", "--no-color", "HEAD", "--", rel], cwd=repo_root, timeout=3.0)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout

        st = _run_git_silent(["status", "--porcelain", "--", rel], cwd=repo_root, timeout=2.0)
        if st.returncode == 0 and st.stdout.startswith("??"):
            lines = content.splitlines(keepends=True)
            return "".join(
                difflib.unified_diff(
                    [],
                    lines,
                    fromfile="/dev/null",
                    tofile=f"b/{rel}",
                )
            )
    except Exception:
        return ""
    return ""


def _compute_repo_files_git_diffs(
    repo_root: Path,
    file_paths: list[Path],
) -> dict[Path, str]:
    """Batch-compute unified diffs for multiple files in the same git repo using at most 2 silent git calls."""
    if not file_paths:
        return {}
    resolved_root = repo_root.resolve()
    rel_map: dict[str, Path] = {}
    for fp in file_paths:
        try:
            r = fp.resolve()
            rel = r.relative_to(resolved_root).as_posix()
            rel_map[rel] = r
        except Exception:
            continue
    if not rel_map:
        return {}

    diffs: dict[Path, str] = {}
    rels = list(rel_map.keys())
    try:
        res = _run_git_silent(["diff", "--no-color", "HEAD", "--", *rels], cwd=resolved_root, timeout=3.0)
        if res.returncode == 0 and res.stdout.strip():
            cur_rel: str | None = None
            buf: list[str] = []
            for line in res.stdout.splitlines(keepends=True):
                if line.startswith("diff --git "):
                    if cur_rel and cur_rel in rel_map and buf:
                        diffs[rel_map[cur_rel]] = "".join(buf)
                    buf = [line]
                    # Parse `diff --git a/<path> b/<path>`
                    parts = line.strip().split(" b/", 1)
                    cur_rel = parts[1].strip('"') if len(parts) == 2 else None
                else:
                    buf.append(line)
            if cur_rel and cur_rel in rel_map and buf:
                diffs[rel_map[cur_rel]] = "".join(buf)

        # Check untracked files in one shot
        st = _run_git_silent(["status", "--porcelain", "--", *rels], cwd=resolved_root, timeout=2.0)
        if st.returncode == 0 and st.stdout.strip():
            for line in st.stdout.splitlines():
                if not line.startswith("?? "):
                    continue
                rel = line[3:].strip().strip('"')
                if rel in rel_map and rel_map[rel] not in diffs:
                    target = rel_map[rel]
                    if target.is_file():
                        flines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                        diffs[target] = "".join(
                            difflib.unified_diff([], flines, fromfile="/dev/null", tofile=f"b/{rel}")
                        )
    except Exception:
        return diffs
    return diffs
