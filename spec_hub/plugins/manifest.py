"""Declarative plugin.json manifest validation and command expansion."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

VALID_EVENTS = (
    "before_save",
    "after_save",
    "before_status_change",
    "after_status_change",
    "after_phase_done",
    "before_archive",
    "after_archive",
    "before_session_start",
    "intake_pull",
    "after_intake_claimed",
)
VALID_ON_ERROR = ("block", "warn")


def load_manifest(plugin_dir: Path) -> dict[str, Any]:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"plugin.json not found in {plugin_dir}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {manifest_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")

    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("plugin.json missing required field 'name'")

    hooks = data.get("hooks")
    if not isinstance(hooks, list):
        raise ValueError("plugin.json 'hooks' must be a list")

    validated_hooks: list[dict[str, Any]] = []
    for idx, h in enumerate(hooks):
        if not isinstance(h, dict):
            raise ValueError(f"hooks[{idx}] must be an object")
        event = str(h.get("event") or "").strip()
        if event not in VALID_EVENTS:
            raise ValueError(
                f"hooks[{idx}].event '{event}' invalid; must be one of {VALID_EVENTS}"
            )
        command = h.get("command")
        if not command or not isinstance(command, (str, list)):
            raise ValueError(f"hooks[{idx}].command must be a non-empty string or list")
        timeout = float(h.get("timeout_seconds", 30))
        if timeout <= 0:
            raise ValueError(f"hooks[{idx}].timeout_seconds must be > 0")
        on_error = str(h.get("on_error", "warn")).strip().lower()
        if on_error not in VALID_ON_ERROR:
            raise ValueError(f"hooks[{idx}].on_error must be 'block' or 'warn'")
        validated_hooks.append(
            {
                "event": event,
                "command": command,
                "timeout_seconds": timeout,
                "on_error": on_error,
            }
        )

    req_env = data.get("required_env") or []
    if not isinstance(req_env, list) or not all(isinstance(x, str) for x in req_env):
        raise ValueError("plugin.json 'required_env' must be a list of strings")

    return {
        "name": name,
        "version": str(data.get("version") or "0.0.0").strip(),
        "description": str(data.get("description") or "").strip(),
        "hooks": validated_hooks,
        "required_env": req_env,
    }


def expand_command(command: str | list[str], plugin_dir: Path) -> list[str]:
    pdir = str(plugin_dir.resolve())
    py_exe = sys.executable
    if isinstance(command, list):
        return [
            str(part).replace("{plugin_dir}", pdir).replace("{python}", py_exe)
            for part in command
        ]
    expanded = command.replace("{plugin_dir}", pdir).replace("{python}", py_exe)
    return shlex.split(expanded, posix=(os.name != "nt"))


def validate_command_entry(argv: list[str], plugin_dir: Path) -> None:
    pdir_low = str(plugin_dir.resolve()).lower()
    for token in argv:
        cleaned = token.strip('"').strip("'")
        try:
            p = Path(cleaned)
        except OSError:
            continue
        if pdir_low in cleaned.lower() and not p.exists():
            raise FileNotFoundError(f"Hook script not found: {p}")
