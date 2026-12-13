"""Short-lived subprocess lifecycle hook dispatcher (JSON stdin/stdout, block/warn)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from spec_hub.plugins.manifest import VALID_EVENTS, expand_command, load_manifest
from spec_hub.plugins.registry import PluginRegistry
from spec_hub.storage import HubPaths, resolve_paths


class HookBlockedError(RuntimeError):
    """Raised when a hook with on_error='block' rejects or fails a lifecycle event."""

    def __init__(
        self,
        plugin_name: str,
        event: str,
        message: str,
        results: list[dict[str, Any]],
    ) -> None:
        super().__init__(f"Hook '{plugin_name}' blocked event '{event}': {message}")
        self.plugin_name = plugin_name
        self.event = event
        self.reason = message
        self.results = results


class HookDispatcher:
    def __init__(
        self,
        paths: HubPaths | None = None,
        registry: PluginRegistry | None = None,
    ) -> None:
        self.paths = paths or resolve_paths()
        self.registry = registry or PluginRegistry(self.paths)

    def _run_hook(
        self,
        *,
        plugin_name: str,
        plugin_dir: Path,
        hook: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        argv = expand_command(hook["command"], plugin_dir)
        timeout = float(hook.get("timeout_seconds", 30))
        on_error = hook.get("on_error", "warn")
        event = hook["event"]

        try:
            proc = subprocess.run(
                argv,
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(plugin_dir),
            )
        except subprocess.TimeoutExpired:
            return {
                "plugin": plugin_name,
                "event": event,
                "ok": False,
                "on_error": on_error,
                "message": f"Hook timed out after {timeout}s",
                "ext_links": [],
                "ext_data": {},
                "exit_code": None,
            }
        except OSError as exc:
            return {
                "plugin": plugin_name,
                "event": event,
                "ok": False,
                "on_error": on_error,
                "message": f"Failed to launch hook: {exc}",
                "ext_links": [],
                "ext_data": {},
                "exit_code": None,
            }

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parsed_out: dict[str, Any] | None = None
        if stdout:
            try:
                obj = json.loads(stdout)
                if isinstance(obj, dict):
                    parsed_out = obj
            except json.JSONDecodeError:
                parsed_out = None

        if proc.returncode != 0:
            msg = (
                str(parsed_out.get("message"))
                if parsed_out and parsed_out.get("message")
                else (stderr or stdout or f"Exited with code {proc.returncode}")
            )
            return {
                "plugin": plugin_name,
                "event": event,
                "ok": False,
                "on_error": on_error,
                "message": msg,
                "ext_links": [],
                "ext_data": {},
                "exit_code": proc.returncode,
            }

        if parsed_out is None:
            if not stdout:
                return {
                    "plugin": plugin_name,
                    "event": event,
                    "ok": True,
                    "on_error": on_error,
                    "message": "",
                    "ext_links": [],
                    "ext_data": {},
                    "exit_code": 0,
                }
            return {
                "plugin": plugin_name,
                "event": event,
                "ok": False,
                "on_error": on_error,
                "message": f"Hook returned non-JSON stdout: {stdout[:200]}",
                "ext_links": [],
                "ext_data": {},
                "exit_code": 0,
            }

        ext_links = parsed_out.get("ext_links") or []
        ext_data = parsed_out.get("ext_data") or {}
        hook_env = parsed_out.get("env") or {}
        clean_env = (
            {str(k): str(v) for k, v in hook_env.items() if isinstance(k, str) and v is not None}
            if isinstance(hook_env, dict)
            else {}
        )
        return {
            "plugin": plugin_name,
            "event": event,
            "ok": bool(parsed_out.get("ok", True)),
            "on_error": on_error,
            "message": str(parsed_out.get("message") or ""),
            "ext_links": ext_links if isinstance(ext_links, list) else [],
            "ext_data": ext_data if isinstance(ext_data, dict) else {},
            "env": clean_env,
            "exit_code": 0,
        }

    def dispatch(
        self,
        *,
        event: str,
        spec: dict[str, Any],
        project: dict[str, Any],
        changes: dict[str, Any] | None = None,
        specs_repo: Any | None = None,
    ) -> list[dict[str, Any]]:
        plugins = self.registry.read().get("plugins") or []
        if not plugins:
            return []

        results: list[dict[str, Any]] = []
        project_name = project.get("name") or spec.get("project")
        current_ext = dict(spec.get("ext_data") or {})

        for entry in plugins:
            if not entry.get("enabled", True):
                continue
            scope = entry.get("projects") or []
            if scope and project_name not in scope:
                continue

            plugin_name = entry["name"]
            plugin_dir = Path(entry["path"])
            try:
                manifest = load_manifest(plugin_dir)
            except Exception as exc:
                results.append(
                    {
                        "plugin": plugin_name,
                        "event": event,
                        "ok": False,
                        "on_error": "warn",
                        "message": f"Failed to load manifest: {exc}",
                        "ext_links": [],
                        "ext_data": {},
                        "exit_code": None,
                    }
                )
                continue

            for hook in manifest["hooks"]:
                if hook["event"] != event:
                    continue
                payload = {
                    "event": event,
                    "spec": spec,
                    "project": project,
                    "changes": changes or {},
                    "ext_data": current_ext,
                }
                res = self._run_hook(
                    plugin_name=plugin_name,
                    plugin_dir=plugin_dir,
                    hook=hook,
                    payload=payload,
                )
                results.append(res)

                if res["ok"]:
                    if (res["ext_links"] or res["ext_data"]) and specs_repo is not None:
                        slug = spec.get("slug")
                        if slug and specs_repo.get(slug):
                            updated = specs_repo.merge_ext_data(
                                slug,
                                ext_links=res["ext_links"],
                                ext_data=res["ext_data"],
                            )
                            current_ext = dict(updated.get("ext_data") or {})
                    elif res["ext_data"]:
                        current_ext.update(res["ext_data"])
                elif res["on_error"] == "block":
                    raise HookBlockedError(plugin_name, event, res["message"], results)

        return results

    def test_plugin(
        self,
        *,
        name: str,
        event: str,
        spec: dict[str, Any],
        project: dict[str, Any],
        specs_repo: Any | None = None,
    ) -> dict[str, Any]:
        if event not in VALID_EVENTS:
            raise ValueError(f"Invalid event '{event}'; must be one of {VALID_EVENTS}")
        entry = next(
            (p for p in self.registry.read()["plugins"] if p.get("name") == name), None
        )
        if entry is None:
            raise KeyError(f"Plugin '{name}' is not installed")
        plugin_dir = Path(entry["path"])
        manifest = load_manifest(plugin_dir)
        missing_env = [e for e in manifest["required_env"] if not os.environ.get(e)]
        matching = [h for h in manifest["hooks"] if h["event"] == event]

        results = []
        for hook in matching:
            res = self._run_hook(
                plugin_name=name,
                plugin_dir=plugin_dir,
                hook=hook,
                payload={
                    "event": event,
                    "spec": spec,
                    "project": project,
                    "changes": {"test": True},
                    "ext_data": dict(spec.get("ext_data") or {}),
                },
            )
            results.append(res)
            if res["ok"] and (res["ext_links"] or res["ext_data"]) and specs_repo is not None:
                slug = spec.get("slug")
                if slug and specs_repo.get(slug):
                    specs_repo.merge_ext_data(
                        slug, ext_links=res["ext_links"], ext_data=res["ext_data"]
                    )

        return {
            "plugin": name,
            "event": event,
            "matched_hooks": len(matching),
            "missing_env": missing_env,
            "results": results,
        }
