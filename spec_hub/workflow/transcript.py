"""Claude `.jsonl` transcript locator and tail parser for Workflow automation.

Single source of truth for:
- Locating on-disk Claude transcripts by session UUID & cwd.
- Parsing terminal protocol markers (`[TASK:passed|review|escalated]`, `[NEXT_CMD]`).
- Detecting mutating tool usage (`Edit`/`Write`/`MultiEdit`/`NotebookEdit`) within the current turn.
- Detecting genuine user interrupts without false positives on normal `tool_result` bodies.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TASK_PASSED_MARKER = "[TASK:passed]"
TASK_REVIEW_MARKER = "[TASK:review]"
TASK_ESCALATED_MARKER = "[TASK:escalated]"
NEXT_CMD_PREFIX = "[NEXT_CMD]"
USER_INTERRUPT_MARKER = "[Request interrupted by user"

# Strict whole-line match on the terminal protocol lines only (never match inline mentions in prose).
_TASK_LINE_RE = re.compile(r"^`?\[TASK:(passed|review|escalated)\]`?$", re.IGNORECASE)
_NEXT_CMD_LINE_RE = re.compile(r"^`?\[NEXT_CMD\](?:\s*:\s*|\s+)(.+?)`?$", re.IGNORECASE)
_MUTATING_TOOLS = frozenset({"edit", "write", "notebookedit", "multiedit"})


@dataclass(frozen=True)
class TranscriptTail:
    last_assistant_text: str = ""
    last_user_text: str = ""
    user_interrupted: bool = False
    verdict: str | None = None  # "passed" | "review" | "escalated" | None
    next_cmd: str = ""
    mutated_in_turn: bool = False
    turn_id: str = ""


def locate_claude_transcript(
    claude_session_id: str,
    *,
    transcript_path: str | None = None,
    cwd: str | None = None,
) -> Path | None:
    """Resolve the on-disk `.jsonl` transcript file for a Claude session UUID."""
    if transcript_path:
        p = Path(transcript_path)
        if p.is_file():
            return p
    if not claude_session_id:
        return None
    projects_dir = Path(os.path.expanduser("~")) / ".claude" / "projects"
    if not projects_dir.is_dir():
        return None
    target_name = f"{claude_session_id}.jsonl"
    if cwd:
        norm = os.path.normpath(os.path.abspath(cwd))
        slug = re.sub(r"[^A-Za-z0-9]", "-", norm)
        direct = projects_dir / slug / target_name
        if direct.is_file():
            return direct
        slug_lower = slug.lower()
        try:
            for entry in os.scandir(projects_dir):
                if entry.is_dir() and entry.name.lower() == slug_lower:
                    cand = Path(entry.path) / target_name
                    if cand.is_file():
                        return cand
        except OSError:
            pass
    try:
        for entry in os.scandir(projects_dir):
            if entry.is_dir():
                cand = Path(entry.path) / target_name
                if cand.is_file():
                    return cand
    except OSError:
        pass
    return None


def parse_terminal_task_outcome(text: str) -> tuple[str | None, str]:
    """Extract `(verdict, next_cmd)` strictly from the trailing non-empty lines.

    Accepted terminal formats:
    1) Single last non-empty line: `[TASK:passed|review|escalated]`
    2) Two trailing non-empty lines:
         `[TASK:review]`
         `[NEXT_CMD] <next step instruction>`
    """
    if not text:
        return None, ""
    non_empty = [line.strip() for line in text.splitlines() if line.strip()]
    if not non_empty:
        return None, ""

    last_line = non_empty[-1]
    m_task = _TASK_LINE_RE.match(last_line)
    if m_task:
        return m_task.group(1).lower(), ""

    m_cmd = _NEXT_CMD_LINE_RE.match(last_line)
    if m_cmd and len(non_empty) >= 2:
        prev_task = _TASK_LINE_RE.match(non_empty[-2])
        if prev_task:
            return prev_task.group(1).lower(), m_cmd.group(1).strip()

    return None, ""


def parse_terminal_task_verdict(text: str) -> str | None:
    """Extract verdict strictly from the trailing protocol line(s)."""
    verdict, _ = parse_terminal_task_outcome(text)
    return verdict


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
) -> TranscriptTail:
    """Inspect the tail of a Claude `.jsonl` transcript for markers, interrupts, mutations & turn id."""
    last_assistant = ""
    last_user = ""
    user_interrupted = False
    mutated_in_turn = False
    turn_id = ""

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
                    last_user = text or USER_INTERRUPT_MARKER
                    last_role_seen = "user"
                    turn_id = (
                        rec_uuid
                        or f"u:{idx}:{hashlib.sha1(last_user.encode('utf-8')).hexdigest()[:10]}"
                    )
                    continue
                if not text:
                    continue
                last_user = text
                last_role_seen = "user"
                if _is_plain_user_prompt(raw_content):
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
            turn_id = f"fb:{hashlib.sha1(last_assistant.encode('utf-8')).hexdigest()[:12]}"

    verdict, next_cmd = (
        parse_terminal_task_outcome(last_assistant) if last_assistant else (None, "")
    )

    return TranscriptTail(
        last_assistant_text=last_assistant,
        last_user_text=last_user,
        user_interrupted=user_interrupted,
        verdict=verdict,
        next_cmd=next_cmd,
        mutated_in_turn=mutated_in_turn,
        turn_id=turn_id,
    )
