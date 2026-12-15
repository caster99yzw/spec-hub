"""Plugin installation, uninstallation, enable/disable, project scope, and mtime hot-read."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

from spec_hub.plugins.manifest import (
    expand_command,
    load_manifest,
    validate_command_entry,
)
from spec_hub.storage import HubPaths, resolve_paths, utc_now_iso


def _run_git(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Thin seam around `git` CLI (easy to replace with `FakeGit` in unit tests)."""
    return subprocess.run(cmd, capture_output=True, text=True)


def _is_git_url(source: str) -> bool:
    s = source.strip()
    return (
        s.startswith("http://")
        or s.startswith("https://")
        or s.startswith("ssh://")
        or s.startswith("git@")
        or s.endswith(".git")
    )


def _rmtree_force(path: Path) -> None:
    def _on_exc(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_on_exc)


class PluginRegistry:
    """Manages data/plugins.json with mtime-based hot reload."""

    def __init__(self, paths: HubPaths | None = None) -> None:
        self.paths = paths or resolve_paths()
        self.plugins_file = self.paths.plugins_file
        self._cached_mtime_ns: int | None = None
        self._cached: dict[str, Any] = {"plugins": []}

    def read(self) -> dict[str, Any]:
        if not self.plugins_file.exists():
            self._cached_mtime_ns = None
            self._cached = {"plugins": []}
            return self._cached
        mtime_ns = self.plugins_file.stat().st_mtime_ns
        if self._cached_mtime_ns == mtime_ns:
            return self._cached
        raw = json.loads(self.plugins_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("plugins"), list):
            raw = {"plugins": []}
        self._cached_mtime_ns = mtime_ns
        self._cached = raw
        return raw

    def _write(self, registry: dict[str, Any]) -> None:
        self.plugins_file.parent.mkdir(parents=True, exist_ok=True)
        self.plugins_file.write_text(
            json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self._cached_mtime_ns = self.plugins_file.stat().st_mtime_ns
        self._cached = registry

    def install(
        self,
        source: str,
        *,
        ref: str | None = None,
        projects: list[str] | None = None,
    ) -> dict[str, Any]:
        is_git = _is_git_url(source)
        if is_git:
            staging = self.paths.plugins_dir / f".staging-{os.getpid()}"
            if staging.exists():
                _rmtree_force(staging)
            cmd = ["git", "clone", "--depth", "1"]
            if ref:
                cmd.extend(["--branch", ref])
            cmd.extend([source, str(staging)])
            proc = _run_git(cmd)
            if proc.returncode != 0:
                if staging.exists():
                    _rmtree_force(staging)
                raise RuntimeError(
                    f"git clone failed ({proc.returncode}): {proc.stderr.strip()}"
                )
            try:
                manifest = load_manifest(staging)
            except Exception:
                if staging.exists():
                    _rmtree_force(staging)
                raise
            dest = self.paths.plugins_dir / manifest["name"]
            if dest.exists():
                _rmtree_force(dest)
            shutil.move(str(staging), str(dest))
            plugin_dir = dest.resolve()
            source_type = "git"
        else:
            plugin_dir = Path(source).expanduser().resolve()
            if not plugin_dir.is_dir():
                raise FileNotFoundError(f"Plugin directory not found: {plugin_dir}")
            manifest = load_manifest(plugin_dir)
            source_type = "local"

        for h in manifest["hooks"]:
            validate_command_entry(expand_command(h["command"], plugin_dir), plugin_dir)

        missing_env = [e for e in manifest["required_env"] if not os.environ.get(e)]
        entry = {
            "name": manifest["name"],
            "version": manifest["version"],
            "description": manifest["description"],
            "source_type": source_type,
            "source": source if is_git else str(plugin_dir),
            "ref": ref,
            "path": str(plugin_dir),
            "enabled": True,
            "projects": sorted({p.strip() for p in (projects or []) if p.strip()}),
            "installed_at": utc_now_iso(),
        }

        reg = self.read()
        reg["plugins"] = [p for p in reg["plugins"] if p.get("name") != entry["name"]]
        reg["plugins"].append(entry)
        self._write(reg)
        return {"plugin": entry, "manifest": manifest, "missing_env": missing_env}

    def uninstall(self, name: str) -> dict[str, Any]:
        reg = self.read()
        target = next((p for p in reg["plugins"] if p.get("name") == name), None)
        if target is None:
            raise KeyError(f"Plugin '{name}' is not installed")
        reg["plugins"] = [p for p in reg["plugins"] if p.get("name") != name]
        self._write(reg)

        removed_dir = False
        if target.get("source_type") == "git":
            pdir = Path(target["path"]).resolve()
            try:
                pdir.relative_to(self.paths.plugins_dir.resolve())
                if pdir.exists():
                    _rmtree_force(pdir)
                    removed_dir = True
            except ValueError:
                pass
        return {
            "name": name,
            "source_type": target.get("source_type"),
            "removed_dir": removed_dir,
        }

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        reg = self.read()
        target = next((p for p in reg["plugins"] if p.get("name") == name), None)
        if target is None:
            raise KeyError(f"Plugin '{name}' is not installed")
        target["enabled"] = enabled
        self._write(reg)
        return dict(target)

    def set_scope(
        self, name: str, *, projects: list[str] | None = None, all_projects: bool = False
    ) -> dict[str, Any]:
        reg = self.read()
        target = next((p for p in reg["plugins"] if p.get("name") == name), None)
        if target is None:
            raise KeyError(f"Plugin '{name}' is not installed")
        target["projects"] = (
            [] if all_projects else sorted({p.strip() for p in (projects or []) if p.strip()})
        )
        self._write(reg)
        return dict(target)

    def list_all(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for entry in self.read()["plugins"]:
            item = dict(entry)
            try:
                manifest = load_manifest(Path(entry["path"]))
                item["hooks"] = manifest["hooks"]
                item["required_env"] = manifest["required_env"]
                item["missing_env"] = [
                    e for e in manifest["required_env"] if not os.environ.get(e)
                ]
                item["valid"] = True
            except Exception as exc:
                item["hooks"] = []
                item["required_env"] = []
                item["missing_env"] = []
                item["valid"] = False
                item["error"] = str(exc)
            out.append(item)
        return out
