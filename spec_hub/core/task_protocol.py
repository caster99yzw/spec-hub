"""Strict trailing task markers shared by all providers."""

import re

TASK_PASSED_MARKER = "[TASK:passed]"
TASK_REVIEW_MARKER = "[TASK:review]"
TASK_ESCALATED_MARKER = "[TASK:escalated]"
NEXT_CMD_PREFIX = "[NEXT_CMD]"

# Strict whole-line match on the terminal protocol lines only (never match inline mentions in prose).
_TASK_LINE_RE = re.compile(r"^`?\[TASK:(passed|review|escalated|pending)\]`?$", re.IGNORECASE)
_NEXT_CMD_LINE_RE = re.compile(r"^`?\[NEXT_CMD\](?:\s*:\s*|\s+)(.+?)`?$", re.IGNORECASE)


def parse_terminal_task_outcome(text: str) -> tuple[str | None, str]:
    """Extract `(verdict, next_cmd)` strictly from the trailing non-empty lines.

    Accepted terminal formats:
    1) Single last non-empty line: `[TASK:passed|review|escalated|pending]`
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
