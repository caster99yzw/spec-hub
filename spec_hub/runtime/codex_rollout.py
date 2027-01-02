from __future__ import annotations

import datetime as dt
import json
import time
import uuid
from pathlib import Path

from spec_hub.runtime.session import AgentTurn


def sessions_root(env) -> Path:
    return Path(env.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def find_rollouts(root: Path, thread_ids: set[str], *, known: dict[str, Path] | None = None) -> dict[str, Path]:
    """Recheck known files and look up the remaining threads in a single history scan."""
    found: dict[str, Path] = {}
    pending = set()
    for key in thread_ids:
        path = known.get(key) if known is not None else None
        if path and path.is_relative_to(root) and path.is_file():
            found[key] = path
            continue
        try:
            pending.add(str(uuid.UUID(key)))
        except ValueError:
            continue
    if pending:
        suffix = next(iter(pending)) if len(pending) == 1 else "*"
        for path in root.glob(f"*/*/*/rollout-*-{suffix}.jsonl"):
            key = path.stem[-36:]
            if key in pending and path.stem.endswith("-" + key) and path.is_file():
                found[key] = path
                pending.remove(key)
                if not pending:
                    break
    return found


class Rollout:
    """Follow only this CLI's local JSONL, without writing to the user's Codex home."""

    def __init__(self, env, session_id, thread_id=None):
        self.root = sessions_root(env)
        self.origin = "spec_hub_" + session_id
        env["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] = self.origin
        self.started = time.time() - 2
        self.unrelated = set()
        self.offset = 0
        self.path = None
        self.turn = None
        self.user_text = ""
        self.mutated = False
        if thread_id:
            key = str(uuid.UUID(thread_id))
            self.path = find_rollouts(self.root, {key}).get(key)
            if not self.path:
                raise FileNotFoundError(f"找不到 Codex 会话 {key}")
            self.offset = self.path.stat().st_size

    def _find(self):
        for day in {dt.date.today(), dt.datetime.now(dt.timezone.utc).date()}:
            for path in (self.root / day.strftime("%Y/%m/%d")).glob("rollout-*.jsonl"):
                if path in self.unrelated:
                    continue
                if path.stat().st_mtime < self.started:
                    self.unrelated.add(path)
                    continue
                with path.open("rb") as f:
                    line = f.readline()
                if not line.endswith(b"\n"):
                    continue
                self.unrelated.add(path)
                meta = json.loads(line).get("payload", {})
                if (meta.get("originator") == self.origin and meta.get("source") == "cli"
                        and meta.get("thread_source", "user") == "user"):
                    self.unrelated.clear()
                    self.path = path
                    self.offset = len(line)
                    return meta["id"]

    def events(self):
        if not self.path:
            thread = self._find()
            if not thread:
                return
            yield "ThreadPersisted", {"thread_id": thread, "path": str(self.path)}
        if self.path.stat().st_size <= self.offset:
            return
        with self.path.open("rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                rec = json.loads(line)
                if rec.get("type") != "event_msg":
                    continue
                data = rec["payload"]
                kind = data.get("type")
                if kind == "task_started":
                    self.turn = data.get("turn_id")
                    self.user_text = ""
                    self.mutated = False
                    yield "UserPromptSubmit", {}
                elif kind == "user_message" and self.turn:
                    text = str(data.get("message") or "")
                    if text and text != self.user_text:
                        self.user_text = text
                        yield "PromptText", {"prompt": text}
                elif kind == "item_completed" and self.turn:
                    item = data.get("item") or {}
                    if item.get("type") == "UserMessage":
                        parts = item.get("content") or []
                        if parts and all(isinstance(p, dict) and p.get("type") == "text" for p in parts):
                            text = "\n".join(str(p.get("text") or "") for p in parts)
                            if text and text != self.user_text:
                                self.user_text = text
                                yield "PromptText", {"prompt": text}
                    if item.get("type") == "FileChange" and item.get("status") == "completed":
                        self.mutated = True
                elif kind == "patch_apply_end" and data.get("success"):
                    self.mutated = True
                elif kind in ("task_complete", "turn_aborted") and self.turn:
                    if data.get("turn_id") and data["turn_id"] != self.turn:
                        continue
                    turn, self.turn = self.turn, None
                    yield "Stop", {"turn_id": turn, "user_text": self.user_text, "mutated": self.mutated,
                                   "interrupted": kind == "turn_aborted",
                                   "last_assistant_message": data.get("last_agent_message") or ""}


def read_turn(payload: dict) -> AgentTurn:
    return AgentTurn(
        turn_id=payload["turn_id"],
        last_user_text=payload.get("user_text", ""),
        last_assistant_text=str(payload.get("last_assistant_message") or ""),
        mutated_in_turn=bool(payload.get("mutated")),
        user_interrupted=bool(payload.get("interrupted")),
    )
