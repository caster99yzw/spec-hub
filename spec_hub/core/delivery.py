"""Phase results reported by the main session and explicit scope decisions."""
from __future__ import annotations

import hashlib
import re

from spec_hub.core.workflow import gaps

_CHECK = re.compile(r"\[(必验|可选)(通过|失败|未验证|不适用)\]\s+([^|]+)\|\s*(.+)")


def document_key(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def reported_checks(message, phase):
    checks = []
    for line in message.splitlines():
        match = _CHECK.fullmatch("".join(c for c in line if c.isprintable()).strip())
        if not match:
            continue
        category, status, name, evidence = (part.strip() for part in match.groups())
        if name and evidence:
            checks.append(dict(phase=phase, name=name, status=status,
                               required=category == "必验", evidence=evidence))
    return checks


def archive_blocker(state):
    missing = gaps(state.checks)
    if missing:
        return "必验尚未通过：" + "、".join(c["name"] for c in missing)
    if state.wf.startswith("P") and state.task != "passed":
        return f"{state.wf} 尚未通过阶段审查"
    return ""
