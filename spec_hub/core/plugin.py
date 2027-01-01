"""Plugin installation, uninstallation, enable/disable, project scope, and mtime hot-read."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from spec_hub.config import HubPaths, resolve_paths
from spec_hub.core.plugin_manifest import expand_command, load_manifest, validate_command_entry
from spec_hub.database import utc_now_iso


class PluginRollbackError(RuntimeError):
    """The registered plugin could not be restored to its original directory."""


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


def _retry_locked(operation, *args) -> None:
    # Retry only temporary Windows locks. Never fall back to copying a checkout.
    for delay in (0.05, 0.1, 0.2, 0.4, None):
        try:
            operation(*args)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def _rmtree_force(path: Path) -> None:
    def retry(func, filename, error):
        if func not in (os.unlink, os.remove, os.rmdir) or not isinstance(error[1], PermissionError):
            raise error[1]
        _retry_locked(os.chmod, filename, stat.S_IWRITE)
        _retry_locked(func, filename)

    shutil.rmtree(path, onerror=retry)


def _validated_manifest(directory: Path) -> dict[str, Any]:
    manifest = load_manifest(directory)
    for hook in manifest["hooks"]:
        validate_command_entry(expand_command(hook["command"], directory), directory)
    return manifest


@contextmanager
def _git_plugin(root: Path, source: str, ref: str | None, installed: list[dict[str, Any]]):
    work = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    checkout, previous = work / "checkout", work / "previous"
    committed = False
    backup_pending = False
    try:
        # Local clones must not share read-only objects with the source repository.
        cmd = ["git", "clone", "--no-hardlinks", "--depth", "1"]
        if ref:
            cmd.extend(["--branch", ref])
        proc = _run_git([*cmd, "--", source, str(checkout)])
        if proc.returncode:
            raise RuntimeError(f"git clone failed ({proc.returncode}): {proc.stderr.strip()}")
        manifest = _validated_manifest(checkout)
        name = manifest["name"]
        dest = root / name
        if (name in (".", "..") or Path(name).name != name or name.casefold().startswith(".staging-")
                or dest.resolve() != dest or name.endswith(".") or ":" in name):
            raise ValueError("Invalid Git plugin directory name")
        if dest.exists():
            if not any(item["name"] == name and item["source_type"] == "git"
                       and Path(item["path"]) == dest for item in installed):
                raise FileExistsError(f"Unmanaged plugin directory: {name}")
            _retry_locked(dest.rename, previous)
            backup_pending = True
        try:
            _retry_locked(checkout.rename, dest)
            try:
                yield dest, manifest
                committed = True
            except BaseException:
                _retry_locked(dest.rename, checkout)
                raise
        finally:
            if not committed and backup_pending:
                try:
                    _retry_locked(previous.rename, dest)
                except OSError as exc:
                    raise PluginRollbackError(
                        f"插件更新失败且未能回滚，请核对注册表和插件目录。"
                        f"旧副本位于数据目录下的 plugins/{work.name}/previous"
                    ) from exc
                backup_pending = False
    finally:
        # Keep the backup for recovery if the rollback itself was blocked.
        if committed or not backup_pending:
            try:
                _retry_locked(_rmtree_force, work)
            except OSError as exc:
                if committed:
                    raise RuntimeError(f"插件已安装，但暂存目录清理失败：{work.name}") from exc
                raise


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
        with tempfile.NamedTemporaryFile(dir=self.plugins_file.parent, delete=False) as tmp:
            pending = Path(tmp.name)
        try:
            pending.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            mtime_ns = pending.stat().st_mtime_ns
            _retry_locked(pending.replace, self.plugins_file)
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
        self._cached_mtime_ns = mtime_ns
        self._cached = registry

    def install(
        self,
        source: str,
        *,
        ref: str | None = None,
        projects: list[str] | None = None,
    ) -> dict[str, Any]:
        if _is_git_url(source):
            with _git_plugin(self.paths.plugins_dir, source, ref, self.read()["plugins"]) as (directory, manifest):
                return self._register(directory, manifest, "git", source, ref, projects)

        directory = Path(source).expanduser().resolve()
        if not directory.is_dir():
            raise FileNotFoundError(f"Plugin directory not found: {directory}")
        return self._register(directory, _validated_manifest(directory), "local", str(directory), ref, projects)

    def _register(self, plugin_dir: Path, manifest: dict[str, Any], source_type: str,
                  source: str, ref: str | None, projects: list[str] | None) -> dict[str, Any]:
        missing_env = [e for e in manifest["required_env"] if not os.environ.get(e)]
        entry = {
            "name": manifest["name"],
            "version": manifest["version"],
            "description": manifest["description"],
            "source_type": source_type,
            "source": source,
            "ref": ref,
            "path": str(plugin_dir),
            "enabled": True,
            "projects": sorted({p.strip() for p in (projects or []) if p.strip()}),
            "installed_at": utc_now_iso(),
        }

        reg = self.read().copy()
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
