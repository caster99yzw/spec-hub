"""Data directory layout resolution for Spec Hub."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HubPaths:
    data_dir: Path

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
        self.plugins_dir.mkdir(parents=True, exist_ok=True)


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def resolve_paths(data_dir: str | Path | None = None) -> HubPaths:
    if data_dir is not None:
        resolved = Path(data_dir).expanduser().resolve()
    else:
        env_dir = os.environ.get("SPECHUB_DATA_DIR")
        resolved = (
            Path(env_dir).expanduser().resolve()
            if env_dir
            else get_repo_root() / "data"
        )
    paths = HubPaths(data_dir=resolved)
    paths.ensure_dirs()
    return paths
