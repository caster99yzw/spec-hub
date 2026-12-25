"""Read-only Preference asset loader with global + project overlay and scope filtering.

Preferences live under `<data_dir>/preferences/*.md` (global defaults) and
`<data_dir>/preferences/<project>/*.md` (project overlay: same `id` replaces
the global entry in place, new `id` is appended).

Frontmatter contract:
```markdown
---
id: pref-architecture
title: 架构第一性原理与反硬编码
scope: spec, coding, lesson
default_severity: important
---
```
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VALID_SCOPES: tuple[str, ...] = ("spec", "coding", "lesson")
VALID_SEVERITIES: tuple[str, ...] = ("important", "nit", "pre_existing")
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass(frozen=True)
class Preference:
    """Immutable engineering preference rule loaded from a markdown file."""

    id: str
    title: str
    scopes: tuple[str, ...]
    default_severity: str
    body: str
    source_path: str
    origin: str = "global"
    highlights: tuple[str, ...] = ()

    def matches_scope(self, scope: str | None) -> bool:
        if not scope or scope.strip().lower() == "all":
            return True
        target = scope.strip().lower()
        if target not in VALID_SCOPES:
            raise ValueError(
                f"Invalid preference scope: {scope!r} (expected one of {', '.join(VALID_SCOPES)}, all)"
            )
        return target in self.scopes

    def to_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "scope": list(self.scopes),
            "default_severity": self.default_severity,
            "origin": self.origin,
            "source_path": self.source_path,
            "highlights": list(self.highlights),
        }
        if include_body:
            payload["body"] = self.body
        return payload


def _parse_scopes(raw: str, *, resolved: Path) -> tuple[str, ...]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    tokens = [tok.strip().strip('"').strip("'").lower() for tok in text.split(",") if tok.strip()]
    if not tokens:
        raise ValueError(f"Preference file {resolved} has empty 'scope' frontmatter")
    if "all" in tokens:
        return VALID_SCOPES
    deduped: list[str] = []
    for tok in tokens:
        if tok not in VALID_SCOPES:
            raise ValueError(
                f"Preference file {resolved} has invalid scope {tok!r} "
                f"(expected subset of {list(VALID_SCOPES)} or 'all')"
            )
        if tok not in deduped:
            deduped.append(tok)
    return tuple(deduped)


def _extract_highlights(body: str, *, max_items: int = 4) -> tuple[str, ...]:
    """Extract concise rule highlights from `## 规范` (or body fallback) without dumping full text."""
    norm_lines: list[str] = []
    in_norm = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            if stripped.startswith("## 规范") or stripped.startswith("## 红线"):
                in_norm = True
                continue
            if in_norm:
                break
        if in_norm and stripped:
            norm_lines.append(stripped)

    highlights: list[str] = []
    for line in norm_lines:
        if line.startswith("- **") and "**" in line[4:]:
            highlights.append(line[2:].strip())
        elif re.match(r"^\d+\.\s+\*\*.*\*\*", line):
            highlights.append(re.sub(r"^\d+\.\s+", "", line).strip())
    if not highlights:
        fallback = norm_lines or [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        highlights = fallback[:2]

    cleaned: list[str] = []
    for item in highlights[:max_items]:
        cleaned.append(item if len(item) <= 140 else item[:137].rstrip() + "...")
    return tuple(cleaned)


def parse_preference_file(path: str | Path, *, origin: str = "global") -> Preference:
    """Parse a single preference markdown file with YAML-style frontmatter."""
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise ValueError(f"Preference file must be an existing regular file: {path}")
    resolved = file_path.resolve()
    raw = resolved.read_text(encoding="utf-8")
    lines = raw.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        raise ValueError(f"Preference file missing opening frontmatter ---: {resolved}")

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"Preference file missing closing frontmatter ---: {resolved}")

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            raise ValueError(f"Invalid frontmatter line in {resolved}: {line!r}")
        key, val = stripped.split(":", 1)
        meta[key.strip()] = val.strip().strip('"').strip("'")

    required = {"id", "title", "scope"}
    missing = required - set(meta)
    if missing:
        raise ValueError(
            f"Preference file {resolved} missing required frontmatter keys: {sorted(missing)}"
        )

    pref_id = meta["id"].strip()
    if not _ID_PATTERN.match(pref_id):
        raise ValueError(f"Invalid preference id in {resolved}: {pref_id!r}")

    title = meta["title"].strip()
    if not title:
        raise ValueError(f"Preference title must be non-empty: {resolved}")

    scopes = _parse_scopes(meta["scope"], resolved=resolved)

    severity = meta.get("default_severity", "important").strip() or "important"
    if severity not in VALID_SEVERITIES:
        raise ValueError(
            f"Preference default_severity invalid in {resolved}: {severity!r} "
            f"(expected one of {list(VALID_SEVERITIES)})"
        )

    body = "\n".join(lines[end_idx + 1 :]).strip()
    if not body:
        raise ValueError(f"Preference body must be non-empty: {resolved}")

    return Preference(
        id=pref_id,
        title=title,
        scopes=scopes,
        default_severity=severity,
        body=body,
        source_path=str(resolved),
        origin=origin,
        highlights=_extract_highlights(body),
    )


def _iter_md_files(directory: Path) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".md"
    )


def _resolve_project_overlay_dir(preferences_dir: Path, project: str) -> Path | None:
    """Resolve `<preferences_dir>/<project>` case-insensitively and return canonical directory name."""
    cleaned = project.strip()
    if not cleaned:
        return None
    if "/" in cleaned or "\\" in cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid project name for preference overlay: {project!r}")
    if not preferences_dir.is_dir() or preferences_dir.is_symlink():
        return None
    needle = cleaned.lower()
    fallback: Path | None = None
    for child in sorted(preferences_dir.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        if child.name == cleaned:
            return child
        if fallback is None and child.name.lower() == needle:
            fallback = child
    return fallback


def load_preferences(
    preferences_dir: str | Path,
    *,
    project: str | None = None,
    scope: str | None = None,
) -> list[Preference]:
    """Load global preferences and apply optional project overlay + scope filter.

    Overlay rules:
    - Same `id` in `<preferences_dir>/<project>/*.md` replaces the global entry in place.
    - New `id` in the project directory is appended in sorted filename order.
    """
    root = Path(preferences_dir).expanduser().resolve()
    ordered: dict[str, Preference] = {}

    if root.is_dir() and not root.is_symlink():
        for fp in _iter_md_files(root):
            pref = parse_preference_file(fp, origin="global")
            if pref.id in ordered:
                raise ValueError(f"Duplicate preference id in global directory: {pref.id}")
            ordered[pref.id] = pref

    if project:
        overlay_dir = _resolve_project_overlay_dir(root, project)
        if overlay_dir is not None:
            seen_in_overlay: set[str] = set()
            origin_label = f"project:{overlay_dir.name}"
            for fp in _iter_md_files(overlay_dir):
                pref = parse_preference_file(fp, origin=origin_label)
                if pref.id in seen_in_overlay:
                    raise ValueError(
                        f"Duplicate preference id in project overlay '{overlay_dir.name}': {pref.id}"
                    )
                seen_in_overlay.add(pref.id)
                ordered[pref.id] = pref

    prefs = list(ordered.values())
    if scope is not None:
        # Validate scope even when prefs is empty.
        target = scope.strip().lower()
        if target and target != "all" and target not in VALID_SCOPES:
            raise ValueError(
                f"Invalid preference scope: {scope!r} (expected one of {', '.join(VALID_SCOPES)}, all)"
            )
        prefs = [p for p in prefs if p.matches_scope(scope)]
    return prefs


def format_preference_index(preferences: list[Preference]) -> str:
    """Render a compact index (paths + one-line highlights) for visible terminal injection.

    Keeping the injected prompt compact avoids flooding PTY stdin; the Claude
    session can `Read` full preference files on demand when a redline triggers.
    """
    if not preferences:
        return "（当前作用域未配置偏好文件）"
    lines: list[str] = []
    for pref in preferences:
        tag = f" [{pref.origin}]" if pref.origin != "global" else ""
        lines.append(f"- **`{pref.id}`** — {pref.title}{tag} (`{pref.source_path}`)")
        for hl in pref.highlights[:3]:
            lines.append(f"  - {hl}")
    return "\n".join(lines)
