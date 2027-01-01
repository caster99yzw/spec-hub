from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from spec_hub.runtime.settings import Profile

_CLAUDE_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PermissionRequest",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "SessionEnd",
)


_CLAUDE_CONFIG_LOCK = threading.Lock()


def _claude_project_config_key(cwd: str) -> str:
    """Normalize `cwd` to the POSIX-slash absolute path key Claude CLI uses in `~/.claude.json`."""
    norm = os.path.normpath(os.path.abspath(cwd))
    if sys.platform == "win32":
        norm = norm.replace("\\", "/")
        if len(norm) >= 2 and norm[1] == ":":
            norm = norm[0].upper() + norm[1:]
    if len(norm) > 1 and not (len(norm) == 3 and norm[1:3] == ":/"):
        norm = norm.rstrip("/")
    return norm


def _ensure_claude_workspace_trusted(
    cwd: str,
    *,
    claude_json_path: str | Path | None = None,
) -> bool:
    """Ensure `cwd` has `hasTrustDialogAccepted = True` in `~/.claude.json`.

    Prevents newly registered projects, worktrees, or nested repositories from
    blocking on Claude CLI's first-run interactive trust dialog when launched inside
    the Spec Hub workbench.

    Returns True if `~/.claude.json` was created or updated, False otherwise.
    Best-effort: never raises on malformed JSON or I/O errors.
    """
    cfg_path = (
        Path(claude_json_path)
        if claude_json_path is not None
        else Path(os.path.expanduser("~")) / ".claude.json"
    )
    target_key = _claude_project_config_key(cwd)
    if not target_key:
        return False

    with _CLAUDE_CONFIG_LOCK:
        data: dict[str, Any]
        if cfg_path.is_file():
            try:
                raw = cfg_path.read_text(encoding="utf-8")
                parsed = json.loads(raw) if raw.strip() else {}
            except (OSError, ValueError, TypeError):
                return False
            if not isinstance(parsed, dict):
                return False
            data = parsed
        else:
            data = {}

        projects = data.get("projects")
        if not isinstance(projects, dict):
            projects = {}
            data["projects"] = projects

        changed = False
        matched_keys: list[str] = []
        if sys.platform == "win32":
            target_lower = target_key.lower()
            for existing_key in list(projects.keys()):
                if not isinstance(existing_key, str):
                    continue
                if existing_key.replace("\\", "/").rstrip("/").lower() == target_lower:
                    matched_keys.append(existing_key)
        elif target_key in projects:
            matched_keys.append(target_key)

        if target_key not in matched_keys:
            matched_keys.append(target_key)

        for key in matched_keys:
            entry = projects.get(key)
            if not isinstance(entry, dict):
                entry = {}
                projects[key] = entry
                changed = True
            if entry.get("hasTrustDialogAccepted") is not True:
                entry["hasTrustDialogAccepted"] = True
                changed = True

        if not changed:
            return False

        tmp_path: str | None = None
        try:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=".claude.json.spechub-",
                suffix=".tmp",
                dir=str(cfg_path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2, ensure_ascii=False)
            os.replace(tmp_path, str(cfg_path))
            return True
        except OSError:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False


def _build_claude_hook_settings_file() -> str:
    """Write a temporary Claude `--settings` JSON file wiring official hooks to `hook_bridge.py`."""
    bridge_path = str((Path(__file__).resolve().parent / "hook_bridge.py").resolve())
    python_exe = sys.executable or "python"
    cmd = f'"{python_exe}" "{bridge_path}"'

    hooks_cfg: dict[str, list[dict[str, Any]]] = {}
    for ev in _CLAUDE_HOOK_EVENTS:
        entry: dict[str, Any] = {
            "hooks": [{"type": "command", "command": cmd, "timeout": 3}],
        }
        if ev in ("PreToolUse", "PostToolUse", "PermissionRequest", "Notification"):
            entry["matcher"] = "*"
        hooks_cfg[ev] = [entry]

    fd, tmp_path = tempfile.mkstemp(prefix="spechub-claude-hooks-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"hooks": hooks_cfg}, fh, ensure_ascii=False)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


def command(base_cmd: str, cwd: str, profile: Profile, resumable_sid: str | None,
            eff_hook_base: str, append_system_prompt: str | None):
    _ensure_claude_workspace_trusted(cwd)
    hook_settings_file = None
    if resumable_sid:
        eff_claude_sid = resumable_sid
        spawn_cmd = [base_cmd, "--resume", eff_claude_sid]
    else:
        eff_claude_sid = str(uuid.uuid4())
        spawn_cmd = [base_cmd, "--session-id", eff_claude_sid]

    spawn_cmd.extend(profile.cli_args())
    if eff_hook_base:
        try:
            hook_settings_file = _build_claude_hook_settings_file()
            spawn_cmd.extend(["--settings", hook_settings_file])
        except Exception:
            hook_settings_file = None

    if append_system_prompt:
        spawn_cmd.extend(["--append-system-prompt", append_system_prompt])
    return spawn_cmd, eff_claude_sid, hook_settings_file
