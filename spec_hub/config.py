"""Data paths, environment overrides and bundled assets."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PROMPTS_DIR = ASSETS_DIR / "prompts"


@dataclass(frozen=True)
class HubPaths:
    data_dir: Path
    preferences_dir_override: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "spec_hub.db"

    @property
    def specs_dir(self) -> Path:
        return self.data_dir / "specs"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def lessons_dir(self) -> Path:
        return self.data_dir / "lessons"

    @property
    def preferences_dir(self) -> Path:
        if self.preferences_dir_override is not None:
            return self.preferences_dir_override
        return get_builtin_preferences_dir()

    @property
    def agent_env(self) -> dict[str, str]:
        # A data-dir override alone would redirect preferences to data/preferences.
        return {
            "SPECHUB_DATA_DIR": str(self.data_dir),
            "SPECHUB_PREFERENCES_DIR": str(self.preferences_dir),
        }

    @property
    def plugins_file(self) -> Path:
        return self.data_dir / "plugins.json"

    @property
    def plugins_dir(self) -> Path:
        return self.data_dir / "plugins"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.specs_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.lessons_dir.mkdir(parents=True, exist_ok=True)
        self.preferences_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_builtin_preferences_dir() -> Path:
    return ASSETS_DIR / "preferences"


def preference_files(directory: Path) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() == ".md"
    )


def _has_preferences(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    if preference_files(directory):
        return True
    return any(preference_files(child) for child in directory.iterdir() if child.is_dir())


def resolve_paths(
    data_dir: str | Path | None = None,
    *,
    preferences_dir: str | Path | None = None,
) -> HubPaths:
    if data_dir is not None:
        resolved = Path(data_dir).expanduser().resolve()
    else:
        env_dir = os.environ.get("SPECHUB_DATA_DIR")
        resolved = (
            Path(env_dir).expanduser().resolve()
            if env_dir
            else get_repo_root() / "data"
        )

    if preferences_dir is not None:
        resolved_prefs: Path | None = Path(preferences_dir).expanduser().resolve()
    else:
        env_prefs = os.environ.get("SPECHUB_PREFERENCES_DIR")
        if env_prefs:
            resolved_prefs = Path(env_prefs).expanduser().resolve()
            # A running parent may still export a removed package directory.
            # Never recreate it or silently substitute an empty ruleset.
            if (
                resolved_prefs.is_relative_to(ASSETS_DIR.parent)
                and resolved_prefs != get_builtin_preferences_dir()
                and not _has_preferences(resolved_prefs)
            ):
                resolved_prefs = get_builtin_preferences_dir()
        elif data_dir is not None or os.environ.get("SPECHUB_DATA_DIR"):
            resolved_prefs = resolved / "preferences"
        else:
            resolved_prefs = None

    paths = HubPaths(data_dir=resolved, preferences_dir_override=resolved_prefs)
    paths.ensure_dirs()
    return paths
