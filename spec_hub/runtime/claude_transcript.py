from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from spec_hub.runtime.session import AgentTurn

USER_INTERRUPT_MARKER = "[Request interrupted by user"
_MUTATING_TOOLS = frozenset({"edit", "write", "notebookedit", "multiedit"})


def _claude_project_slug(cwd: str) -> str:
    """Encode a working directory the same way Claude CLI names `~/.claude/projects/<slug>`."""
    norm = os.path.normpath(os.path.abspath(cwd))
    return re.sub(r"[^A-Za-z0-9]", "-", norm)


def _claude_session_transcript_exists(session_uuid: str, cwd: str | None = None) -> bool:
    return locate_claude_transcript(session_uuid, cwd=cwd, strict_cwd=True) is not None


def _read_claude_pid_session_file(pid: int | None) -> dict[str, Any] | None:
    """Read Claude CLI's authoritative per-PID metadata at `~/.claude/sessions/<pid>.json`.

    Claude CLI updates this file immediately whenever the user switches sessions
    interactively (e.g. `/resume`, `/clear`, `/compact`) — even when `SessionStart`
    hooks do not re-fire.
    """
    if not pid:
        return None
    p = os.path.join(os.path.expanduser("~"), ".claude", "sessions", f"{int(pid)}.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _transcript_path(path: Path) -> Path:
    """Include the filename when checking the Windows path limit."""
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")) or len(absolute.encode("utf-16-le")) < 248 * 2:
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def belongs_to_other_project(transcript_path: str, cwd: str) -> bool:
    """Only Claude's project tree encodes an owner. Custom Hook paths remain valid."""
    if not transcript_path or not cwd:
        return False
    for folder in Path(os.path.abspath(transcript_path)).parents:
        if folder.parent.match(".claude/projects"):
            return folder.name.lower() != _claude_project_slug(cwd).lower()
    return False


def locate_claude_transcript(
    claude_session_id: str,
    *,
    transcript_path: str | None = None,
    cwd: str | None = None,
    strict_cwd: bool = False,
) -> Path | None:
    """Resolve the on-disk `.jsonl` transcript file for a Claude session UUID."""
    if transcript_path:
        if cwd and belongs_to_other_project(transcript_path, cwd):
            # Previously persisted foreign paths must not re-enter via the global scan.
            strict_cwd = True
        else:
            p = _transcript_path(Path(transcript_path))
            if p.is_file():
                return p
    if not claude_session_id:
        return None
    projects_dir = _transcript_path(Path.home() / ".claude" / "projects")
    if not projects_dir.is_dir():
        return None
    target_name = f"{claude_session_id}.jsonl"
    if cwd:
        slug = _claude_project_slug(cwd)
        direct = _transcript_path(projects_dir / slug / target_name)
        if direct.is_file():
            return direct
        if strict_cwd and direct.parent.is_dir():
            return None
        slug_lower = slug.lower()
        try:
            for entry in os.scandir(projects_dir):
                if entry.is_dir() and entry.name.lower() == slug_lower:
                    cand = _transcript_path(Path(entry.path) / target_name)
                    if cand.is_file():
                        return cand
        except OSError:
            pass
        if strict_cwd:
            return None
    try:
        for entry in os.scandir(projects_dir):
            if entry.is_dir():
                cand = _transcript_path(Path(entry.path) / target_name)
                if cand.is_file():
                    return cand
    except OSError:
        pass
    return None


def _has_mutating_tool_use(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            name = str(block.get("name") or "").strip().lower()
            if name in _MUTATING_TOOLS:
                return True
    return False


def _is_plain_user_prompt(content: Any) -> bool:
    """True when a user record is a real prompt (not solely `tool_result` blocks)."""
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    return any(
        isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
        for b in content
    )


def _is_user_interrupt_content(content: Any) -> bool:
    """True only when a user message itself contains a Claude Code interrupt sentinel.

    Never inspect normal `tool_result` bodies (e.g. reading source code or a
    transcript that mentions `[Request interrupted by user]`), otherwise any
    session reading source files falsely trips `interrupted`.
    """
    if isinstance(content, str):
        return content.strip().startswith(USER_INTERRUPT_MARKER)
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = str(block.get("text") or "").strip()
            if txt.startswith(USER_INTERRUPT_MARKER):
                return True
        elif btype == "tool_result" and block.get("is_error"):
            raw = block.get("content")
            if isinstance(raw, str) and raw.strip().startswith(USER_INTERRUPT_MARKER):
                return True
            if isinstance(raw, list):
                for sub in raw:
                    if isinstance(sub, dict) and str(sub.get("text") or "").strip().startswith(
                        USER_INTERRUPT_MARKER
                    ):
                        return True
    return False


def _extract_plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            txt = str(block.get("text") or "").strip()
            if txt:
                parts.append(txt)
    return "\n".join(parts).strip()


def inspect_transcript_tail(
    transcript_path: str | Path | None,
    *,
    fallback_assistant_text: str = "",
) -> AgentTurn:
    """Inspect the tail of a Claude `.jsonl` transcript for text, interrupts, mutations & turn id."""
    last_assistant = ""
    last_user = ""
    user_interrupted = False
    mutated_in_turn = False
    turn_id = ""
    prompt_id = ""

    path = Path(transcript_path) if transcript_path else None
    if path and path.is_file():
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > 262_144:
                    fh.seek(size - 262_144)
                    fh.readline()
                raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []

        last_role_seen: str | None = None
        for idx, raw_line in enumerate(raw_lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("isMeta"):
                continue

            rec_type = str(obj.get("type") or "").lower()
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            role = str(msg.get("role") or rec_type).lower()
            if role not in ("user", "assistant"):
                continue

            raw_content = msg.get("content") if msg else obj.get("content")
            if role == "assistant" and _has_mutating_tool_use(raw_content):
                mutated_in_turn = True

            text = _extract_plain_text(raw_content)
            rec_uuid = str(obj.get("uuid") or obj.get("id") or msg.get("id") or "").strip()

            if role == "user":
                if _is_user_interrupt_content(raw_content):
                    user_interrupted = True
                    last_assistant = ""
                    prompt_id = ""
                    last_user = text or USER_INTERRUPT_MARKER
                    last_role_seen = "user"
                    turn_id = (
                        rec_uuid
                        or f"u:{idx}:{hashlib.sha1(last_user.encode('utf-8')).hexdigest()[:10]}"
                    )
                    continue
                # Tool results end the preceding progress message, not the user turn.
                if not text and isinstance(raw_content, list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_result"
                    for block in raw_content
                ):
                    last_assistant = ""
                    turn_id = ""
                    last_role_seen = "user"
                    continue
                if not text:
                    continue
                last_user = text
                last_role_seen = "user"
                if _is_plain_user_prompt(raw_content):
                    # Stop may arrive before the current assistant record is flushed.
                    last_assistant = ""
                    prompt_id = f"prompt:{rec_uuid}" if rec_uuid else ""
                    turn_id = ""
                    user_interrupted = False
                    mutated_in_turn = False
            elif role == "assistant" and text:
                last_assistant = text
                last_role_seen = "assistant"
                turn_id = (
                    rec_uuid
                    or f"a:{idx}:{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}"
                )

        if last_role_seen == "assistant" and last_assistant.strip().startswith(
            USER_INTERRUPT_MARKER
        ):
            user_interrupted = True

    if not last_assistant and fallback_assistant_text:
        last_assistant = fallback_assistant_text.strip()
        if last_assistant.startswith(USER_INTERRUPT_MARKER):
            user_interrupted = True
        if not turn_id:
            turn_id = prompt_id or f"fb:{hashlib.sha1(last_assistant.encode('utf-8')).hexdigest()[:12]}"

    return AgentTurn(
        last_assistant_text=last_assistant,
        last_user_text=last_user,
        user_interrupted=user_interrupted,
        mutated_in_turn=mutated_in_turn,
        turn_id=turn_id,
        prompt_id=prompt_id,
    )


def read_turn(session, payload: dict[str, Any]) -> AgentTurn:
    raw = str(payload.get("transcript_path") or session.transcript_path or "")
    path = locate_claude_transcript(
        session.claude_session_id or "", transcript_path=raw or None, cwd=session.cwd, strict_cwd=True,
    )
    return inspect_transcript_tail(path, fallback_assistant_text=str(payload.get("last_assistant_message") or ""))
