"""Persist the start of each review separately from its verification report."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from spec_hub.config import PROMPTS_DIR
from spec_hub.core.preferences import load_preferences
from spec_hub.core.standards import active as accepted_preferences
from spec_hub.core.verify_scan import _iter_direct_subproject_dirs
from spec_hub.core.workflow_prompts import DEFAULT_MAX_ROUNDS
from spec_hub.core.workflow_store import WorkflowStore


def _digest(path: Path) -> str:
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if not path.is_file():
        raise ValueError("unreadable file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _git(repo: Path, *args: str) -> list[str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "ls-files", "-z", *args],
        env=env, capture_output=True, check=True, timeout=15,
    )
    return result.stdout.decode("utf-8").split("\0")[:-1]


def snapshot(doc: dict, db: Path) -> dict | None:
    """Use index object IDs for clean files. Read only dirty/untracked content."""
    if not doc.get("project_root_path"):
        return None
    try:
        root = Path(doc["project_root_path"]).resolve()
        files = {"/@spec": _digest(Path(doc["file_path"]))}
        pending = [root]
        seen = set()
        while pending:
            repo = pending.pop()
            if repo in seen:
                continue
            seen.add(repo)
            children = _iter_direct_subproject_dirs(repo)
            if any(not child.is_relative_to(root) for child in children):
                return None
            pending.extend(children)
            for entry in _git(repo, "--stage"):
                metadata, name = entry.split("\t", 1)
                if not metadata.endswith(" 0"):
                    return None
                files[(repo / name).relative_to(root).as_posix()] = metadata
            for name in set(_git(repo, "--modified", "--others", "--exclude-standard")):
                path = repo / name
                if path.parent == db.parent and path.name in (db.name, db.name + "-wal", db.name + "-shm"):
                    continue
                if path in children:
                    continue
                if not path.parent.resolve().is_relative_to(root):
                    return None
                key = path.relative_to(root).as_posix()
                digest = _digest(path) if path.is_symlink() or path.exists() else "deleted"
                files[key] = files.get(key, "") + ":" + digest
        return files
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _fingerprint(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() if files else None


def _review_inputs(store, doc, domain, active):
    files = snapshot(doc, store.db_path)
    if files is None:
        return None
    try:
        # Preferences and central documents may live outside the repository.
        for pref in load_preferences(store.paths.preferences_dir, project=doc["project"], scope=domain):
            files["/@preference/" + pref.id] = _digest(Path(pref.source_path))
        for item in accepted_preferences(store, doc["project"], domain):
            files["/@preference/decision/" + str(item["id"])] = _fingerprint(item)
        files["/@template"] = _digest(PROMPTS_DIR / f"review_{domain}.md")
        readme = Path(doc["project_root_path"]) / "README.md"
        if readme.exists() and "README.md" not in files:
            files["README.md"] = _digest(readme)
        with store.connect() as conn:
            history = conn.execute(
                "SELECT slug, file_path FROM specs WHERE project_id=? AND id<>?",
                (doc["project_id"], doc["id"]),
            ).fetchall()
            if active:
                row = conn.execute(
                    """SELECT s.id, s.claude_session_id, s.status, b.thread_id
                       FROM sessions s LEFT JOIN agent_bindings b ON b.session_id=s.id
                       WHERE s.spec_id=? AND s.mode IN ('create', 'implement')
                       ORDER BY s.rowid DESC LIMIT 1""",
                    (doc["id"],),
                ).fetchone()
                if row and row["status"] != "exited":
                    if row["thread_id"]:
                        files["/@session"] = [row["id"], "codex", row["thread_id"]]
                    elif row["claude_session_id"]:
                        files["/@session"] = [row["id"], row["claude_session_id"]]
        for item in history:
            path = Path(item["file_path"])
            files["/@history/" + item["slug"]] = _digest(path) if path.exists() else "missing"
        return files
    except (OSError, ValueError):
        return None


def review_cycle(state):
    start = state.review_cycle if state.review_cycle is not None else state.version - state.review_round
    return f"workflow-{start}"


def review_inputs_changed(store, doc, state):
    """Catch edits outside provider tools, including a shell edit after review record."""
    key = json.dumps([doc["project_root_path"], review_cycle(state)])
    with store.connect() as conn:
        row = conn.execute(
            "SELECT baseline FROM coding_review_rounds WHERE slug=? AND phase=? AND cycle=? AND round_no=?",
            (doc["slug"], state.wf, key, state.review_round),
        ).fetchone()
    if not row:
        return False
    before = json.loads(row["baseline"])
    if not before:
        return True
    current = snapshot(doc, store.db_path)
    return current is None or current != {
        k: v for k, v in before.items() if not k.startswith("/@") or k == "/@spec"
    }


def review_round(store, doc, phase, number, series, *, domain="coding", report=None):
    state = WorkflowStore(store).get_state(doc["slug"], status=doc["status"])
    phase = (phase or "").strip().upper()
    unit = {"spec": "S1", "lesson": "L1"}.get(domain)
    active = state.task == "review" and (state.wf == unit if unit else state.wf.startswith("P"))
    if unit and not active:
        return None
    if active and (not phase or phase == state.wf):
        if series or number not in (None, state.review_round):
            raise ValueError("请使用当前工作流的审查轮次")
        phase, number = state.wf, state.review_round
        cycle = review_cycle(state)
    elif number is None and not series:
        return None
    else:
        if not series or not re.fullmatch(r"[a-zA-Z0-9_-]+", series):
            raise ValueError("手动审查请指定独立的 --series 标识")
        cycle = "manual-" + series
    if not number or number < 1 or (not unit and phase not in {p["id"] for p in doc["phases"]}):
        raise ValueError("请指定有效的阶段和正整数轮次")
    key = (doc["slug"], phase, json.dumps([doc.get("project_root_path"), cycle]))
    files = _review_inputs(store, doc, domain, active)
    with store.connect() as conn:
        if report is not None:
            if not all(v.strip() for v in report.values()):
                raise ValueError("问题与验证证据不能为空")
            saved = conn.execute(
                "UPDATE coding_review_rounds SET report=? WHERE slug=? AND phase=? AND cycle=? AND round_no=?",
                (json.dumps(dict(report, fingerprint=_fingerprint(files))), *key, number),
            )
            if not saved.rowcount:
                raise ValueError("请先运行本轮 review prompt coding")
            return {"ok": True, "phase": phase, "round": number}
        conn.execute(
            "INSERT OR IGNORE INTO coding_review_rounds VALUES (?, ?, ?, ?, ?, NULL)",
            (*key, number, json.dumps(files, sort_keys=True)),
        )
        previous = conn.execute(
            "SELECT baseline, report FROM coding_review_rounds WHERE slug=? AND phase=? AND cycle=? AND round_no=?",
            (*key, number - 1),
        ).fetchone()
    before = json.loads(previous["baseline"]) if previous else None
    prior = json.loads(previous["report"]) if previous and previous["report"] else {}
    changed = None
    if before and files:
        changed = sorted(k for k in before.keys() | files.keys() if before.get(k) != files.get(k))
    context_lost = active and (not files or not files.get("/@session") or not before
                               or before.get("/@session") != files["/@session"])
    rules_changed = any(k.startswith(("/@preference/", "/@template", "/@history/"))
                        or k.rsplit("/", 1)[-1].casefold() == "readme.md" for k in changed or [])
    full = number == 1 or changed is None or context_lost or rules_changed
    return {
        "adjustments": [c for c in state.checks if c["phase"] == phase and c.get("waived")],
        "read_only": active and not series and number > DEFAULT_MAX_ROUNDS[domain],
        "full_read": full, "context_lost": bool(number > 1 and context_lost),
        "rules_changed": rules_changed,
        "phase": phase, "round": number, "series": series,
        "changed": changed, "snapshot_available": files is not None,
        "issues": prior.get("issues") or (state.last_next_cmd if active and state.wf == phase else ""),
        "evidence": prior.get("evidence", ""),
        "matches_report": bool(files and prior.get("fingerprint") == _fingerprint(files)),
    }


def describe_scope(slug, scope):
    number = scope["round"]
    mode = "首轮完整审查本阶段。" if number == 1 else "仅增量复审。"
    if number > 1 and scope["full_read"]:
        mode = "本轮需要完整复读，不能仅增量复审。"
    lines = [f"第 {number} 轮，" + mode]
    if number > 1:
        if scope["full_read"]:
            lines.append("会话、规则或基线无法直接复用。完整复读当前阶段材料和适用约定，保留原轮次预算；不自动扩大测试范围。")
        if scope["changed"] is None:
            lines.append("缺少可比基线。先按上轮记录、实际修订和受影响路径重建范围，禁止自动退回全量。")
        else:
            lines.append("自上轮开始的变化（/@spec 表示图纸） " + json.dumps(scope["changed"], ensure_ascii=False))
        lines.append("上轮问题 " + json.dumps(scope["issues"] or "未记录", ensure_ascii=False))
        lines.append("上轮证据 " + json.dumps(scope["evidence"] or "未记录", ensure_ascii=False))
        if not scope["matches_report"]:
            lines.append("无法确认与上轮记录时的工作区一致，需重新核对证据适用范围。")
    if not scope["snapshot_available"]:
        lines.append("本轮快照不可用，须在记录中写明实际修订路径。")
    flags = f"--phase {scope['phase']} --round {number}"
    if scope["series"]:
        flags += " --series " + scope["series"]
    lines.append(
        f'回复前必须执行 `spechub review record {slug} {flags} --issues "修订路径与遗留问题或无" '
        '--evidence "命令、结果、证据位置、复用依据或扩围原因"`，替换示例文字，不含凭据。'
    )
    return "\n".join(lines)
