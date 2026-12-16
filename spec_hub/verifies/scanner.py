"""Repository-level permanent verify (`<project-root>/verify/*.md`) discovery and parsing."""

from __future__ import annotations

import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from spec_hub.projects import ProjectRegistry

H1_RE = re.compile(r"^#\s+(.+?)\s*$")
CODE_FENCE_RE = re.compile(r"^\s*```")
SAFE_DIR_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
GITMODULES_PATH_RE = re.compile(r"^\s*path\s*=\s*(.+?)\s*$")
VERIFY_OUTPUT_DIR_ENV = "SPECHUB_VERIFY_OUTPUT_DIR"


@dataclass(frozen=True)
class VerifyCase:
    """Single discovered `<project-root>/verify/<name>.md` case."""

    project: str
    name: str
    title: str
    file_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_verify_title(path: Path) -> str:
    """Extract the first `# <title>` heading outside code fences, else fallback to filename stem."""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return path.stem

    in_code_fence = False
    for line in text.splitlines():
        if CODE_FENCE_RE.match(line):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        match = H1_RE.match(line)
        if match:
            title = match.group(1).strip()
            if title:
                return title
    return path.stem


def normalize_verify_name(name: str) -> str:
    """Normalize a verify case name by trimming whitespace and optional `.md` suffix."""
    cleaned = name.strip()
    if cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3]
    return cleaned.strip()


def prepare_verify_output_dir(
    project_root: str | Path,
    verify_name: str,
    *,
    timestamp: datetime | None = None,
    create: bool = True,
) -> Path:
    """Compute (and optionally pre-create) `<project_root>/outputs/verify/<YYYYMMDD-HHMMSS>-<name>`."""
    ts = (timestamp or datetime.now()).strftime("%Y%m%d-%H%M%S")
    safe_name = SAFE_DIR_SEGMENT_RE.sub("-", normalize_verify_name(verify_name)).strip("-.")
    if not safe_name:
        safe_name = "verify"

    base_dir = Path(project_root).expanduser().resolve() / "outputs" / "verify"
    candidate = base_dir / f"{ts}-{safe_name}"
    if create:
        suffix = 2
        while candidate.exists():
            candidate = base_dir / f"{ts}-{safe_name}-{suffix}"
            suffix += 1
        candidate.mkdir(parents=True, exist_ok=True)
    return candidate.resolve()


def parse_verify_ref(ref: str) -> tuple[str, str]:
    """Parse `<project>:<name>` into `(project, normalized_name)`."""
    raw = ref.strip()
    project, sep, name = raw.partition(":")
    project = project.strip()
    norm_name = normalize_verify_name(name)
    if not sep or not project or not norm_name:
        raise ValueError(
            f"Invalid verify reference '{ref}': expected '<project>:<name>'"
        )
    return project, norm_name


def parse_csv_names(values: list[str] | str | None) -> list[str]:
    """Split comma-separated and/or repeated CLI/API project filters, preserving order."""
    if not values:
        return []
    raw_items = [values] if isinstance(values, str) else list(values)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        for part in item.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def _is_path_within(path: Path, parent: Path) -> bool:
    """Return True when resolved `path` is equal to or nested inside resolved `parent`."""
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def list_project_verifies(
    project_name: str,
    root_path: str | Path,
    *,
    allow_external_symlinks: bool = False,
) -> list[dict[str, Any]]:
    """Scan `<root_path>/verify/*.md` (top-level `.md` files only, sorted by filename).

    By default (`allow_external_symlinks=False`), symlinks/junctions whose resolved target
    escapes `<root_path>` are excluded so mirrored `verify/` directories (e.g. a symlink
    pointing into another repository) stay owned exclusively by their canonical repo.
    """
    resolved_root = Path(root_path).expanduser().resolve()
    verify_dir = resolved_root / "verify"
    if not verify_dir.exists() or not verify_dir.is_dir():
        return []
    if not allow_external_symlinks and not _is_path_within(verify_dir, resolved_root):
        return []

    try:
        entries = [
            entry
            for entry in verify_dir.iterdir()
            if entry.is_file()
            and entry.suffix.lower() == ".md"
            and (allow_external_symlinks or _is_path_within(entry, resolved_root))
        ]
    except OSError:
        return []

    entries.sort(key=lambda p: p.name)
    return [
        VerifyCase(
            project=project_name,
            name=entry.stem,
            title=extract_verify_title(entry),
            file_path=str(entry.resolve()),
        ).to_dict()
        for entry in entries
    ]


def find_project_verify(
    project_name: str, root_path: str | Path, verify_name: str
) -> dict[str, Any]:
    """Find a single verify case under `<root_path>/verify/` by name (`.md` suffix optional)."""
    target = normalize_verify_name(verify_name)
    for case in list_project_verifies(project_name, root_path):
        if case["name"] == target:
            return case
    raise FileNotFoundError(
        f"Verify case '{project_name}:{target}' not found under "
        f"{Path(root_path) / 'verify'}"
    )


def _parse_gitmodules_paths(repo_root: Path) -> list[Path]:
    """Extract submodule directories declared in `<repo_root>/.gitmodules`."""
    gm = repo_root / ".gitmodules"
    if not gm.is_file():
        return []
    try:
        text = gm.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[Path] = []
    for line in text.splitlines():
        m = GITMODULES_PATH_RE.match(line)
        if not m:
            continue
        rel = m.group(1).strip().strip('"').strip("'")
        if not rel:
            continue
        candidate = (repo_root / rel).resolve()
        if candidate.is_dir():
            out.append(candidate)
    return out


def _iter_direct_subproject_dirs(repo_root: Path) -> list[Path]:
    """Discover direct child repos via `.xbd/repos/*` and `.gitmodules` (fast, no full tree walk)."""
    found: list[Path] = []
    seen: set[Path] = set()

    xbd_repos = repo_root / ".xbd" / "repos"
    if xbd_repos.is_dir():
        try:
            children = sorted(
                (p.resolve() for p in xbd_repos.iterdir() if p.is_dir()),
                key=lambda p: p.name.lower(),
            )
            for child in children:
                if child not in seen:
                    seen.add(child)
                    found.append(child)
        except OSError:
            pass

    for sub in _parse_gitmodules_paths(repo_root):
        if sub not in seen:
            seen.add(sub)
            found.append(sub)

    return found


def _run_git(
    args: list[str], *, cwd: Path, timeout: float = 3.0
) -> subprocess.CompletedProcess[str]:
    """Thin seam around `git` invocation (easy to replace with `FakeGit` in unit tests)."""
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def inspect_git_changes(repo_root: str | Path, *, timeout: float = 3.0) -> dict[str, Any]:
    """Inspect uncommitted working-tree/index changes via `git status --porcelain`."""
    resolved = Path(repo_root).expanduser().resolve()
    if not resolved.is_dir():
        return {"is_git": False, "dirty": False, "changed_files": 0, "sample_files": []}
    try:
        proc = _run_git(
            ["status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=dirty"],
            cwd=resolved,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False, "dirty": False, "changed_files": 0, "sample_files": []}

    if proc.returncode != 0:
        return {"is_git": False, "dirty": False, "changed_files": 0, "sample_files": []}

    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    samples = [ln[3:].strip() if len(ln) > 3 else ln.strip() for ln in lines[:8]]
    return {
        "is_git": True,
        "dirty": len(lines) > 0,
        "changed_files": len(lines),
        "sample_files": samples,
    }


def discover_workspace_repos(
    project_name: str,
    root_path: str | Path,
    *,
    max_depth: int = 4,
    include_verifies: bool = True,
) -> list[dict[str, Any]]:
    """Recursively discover the current project + its subprojects (`.xbd/repos/*`, `.gitmodules`) with git diff status."""
    root = Path(root_path).expanduser().resolve()
    if not root.is_dir():
        return []

    repos: list[dict[str, Any]] = []
    visited: set[Path] = set()

    def _visit(repo_dir: Path, *, name: str, is_root: bool, depth: int) -> None:
        resolved = repo_dir.resolve()
        if resolved in visited:
            return
        visited.add(resolved)

        try:
            rel_path = "." if is_root else resolved.relative_to(root).as_posix()
        except ValueError:
            rel_path = str(resolved)

        git_info = inspect_git_changes(resolved)
        item: dict[str, Any] = {
            "name": name,
            "root_path": str(resolved),
            "rel_path": rel_path,
            "is_root": is_root,
            "is_git": git_info["is_git"],
            "dirty": git_info["dirty"],
            "changed_files": git_info["changed_files"],
            "sample_files": git_info["sample_files"],
        }
        if include_verifies:
            item["verifies"] = list_project_verifies(name, resolved)
        repos.append(item)

        if depth >= max_depth:
            return
        for child in _iter_direct_subproject_dirs(resolved):
            _visit(child, name=child.name, is_root=False, depth=depth + 1)

    _visit(root, name=project_name, is_root=True, depth=0)
    return repos


class VerifyScanner:
    """Scan permanent `verify/*.md` cases across registered Spec Hub projects."""

    def __init__(self, projects: ProjectRegistry) -> None:
        self.projects = projects

    def _resolve_projects(self, project_names: list[str] | None = None) -> list[dict[str, Any]]:
        names = parse_csv_names(project_names)
        if names:
            return [self.projects.require(name) for name in names]
        return self.projects.list_all()

    def list_verifies(self, project_names: list[str] | None = None) -> list[dict[str, Any]]:
        """Return flat list of verify cases across the selected (or all) registered projects.

        Deduplicates by canonical resolved `file_path` so even overlapping project roots
        never report the same physical verify file twice.
        """
        return [
            case
            for group in self.list_grouped_by_project(project_names)
            for case in group["verifies"]
        ]

    def list_grouped_by_project(
        self, project_names: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return verify cases grouped by project (including projects with zero cases)."""
        grouped: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for proj in self._resolve_projects(project_names):
            unique_cases: list[dict[str, Any]] = []
            for case in list_project_verifies(proj["name"], proj["root_path"]):
                norm_path = str(Path(case["file_path"]).resolve()).lower()
                if norm_path in seen_paths:
                    continue
                seen_paths.add(norm_path)
                unique_cases.append(case)
            grouped.append(
                {
                    "project": proj["name"],
                    "root_path": proj["root_path"],
                    "verifies": unique_cases,
                }
            )
        return grouped

    def get_verify(self, project_name: str, verify_name: str) -> dict[str, Any]:
        """Find a single verify case by project and case name (`.md` suffix optional)."""
        proj = self.projects.require(project_name)
        return find_project_verify(proj["name"], proj["root_path"], verify_name)
