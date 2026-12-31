"""Native Codex terminal integration. Only model discovery uses app-server."""
from __future__ import annotations

import datetime as dt
import json
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from spec_hub import __version__


class Rpc:
    def __init__(self, cwd=None, env=None):
        exe = shutil.which("codex")
        if not exe:
            raise FileNotFoundError("未找到 Codex CLI，请先安装并检查 PATH")
        self.proc = subprocess.Popen(
            [executable(exe), "app-server", "--listen", "stdio://"], cwd=cwd, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.messages = queue.Queue()
        self.lock = threading.Lock()
        self.seq = 0
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "spec_hub", "version": __version__}})
            self.send({"method": "initialized"})
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        finally:
            self.messages.put(None)

    def send(self, message):
        with self.lock:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def request(self, method, params):
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        return self.seq

    def call(self, method, params):
        rid = self.request(method, params)
        deadline = time.monotonic() + 20
        while True:
            try:
                msg = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"Codex {method} 超时") from None
            if msg is None:
                raise RuntimeError(f"Codex 在 {method} 时退出，请检查 CLI 版本和登录状态")
            if "method" in msg:
                if "id" in msg:
                    self.unsupported(msg)
                continue
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(msg["error"]["message"])
                return msg["result"]

    def unsupported(self, msg):
        self.send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported client request"}})

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()


def models():
    rpc = Rpc()
    try:
        result = []
        cursor = None
        while True:
            page = rpc.call("model/list", {"cursor": cursor})
            for m in page["data"]:
                if not m.get("hidden"):
                    result.append({
                        "model": m["model"], "name": m["displayName"],
                        "efforts": [e["reasoningEffort"] for e in m["supportedReasoningEfforts"]],
                        "default": m["defaultReasoningEffort"],
                    })
            cursor = page.get("nextCursor")
            if not cursor:
                return result
    finally:
        rpc.close()


def executable(binary):
    # npm's batch shim cannot safely forward arbitrary multiline prompts through cmd.exe.
    path = Path(binary)
    if path.suffix.lower() in (".cmd", ".bat", ".ps1"):
        package = path.parent / "node_modules/@openai/codex"
        exe = next(package.glob("**/bin/codex.exe"), None)
        if not exe:
            raise FileNotFoundError("未找到 Codex 原生可执行文件，请检查 CLI 安装")
        return str(exe)
    return binary


class Rollout:
    """Follow only this CLI's local JSONL, without writing to the user's Codex home."""

    def __init__(self, env, session_id, thread_id=None):
        self.root = Path(env.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        self.origin = "spec_hub_" + session_id
        env["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] = self.origin
        self.started = time.time() - 2
        self.unrelated = set()
        self.offset = 0
        self.path = None
        self.turn = None
        self.mutated = False
        if thread_id:
            key = str(uuid.UUID(thread_id))
            self.path = next(self.root.glob(f"*/*/*/rollout-*-{key}.jsonl"), None)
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
                    self.mutated = False
                    yield "UserPromptSubmit", {}
                elif kind == "patch_apply_end" and data.get("success"):
                    self.mutated = True
                elif kind in ("task_complete", "turn_aborted") and self.turn:
                    if data.get("turn_id") and data["turn_id"] != self.turn:
                        continue
                    turn, self.turn = self.turn, None
                    yield "Stop", {"turn_id": turn, "mutated": self.mutated,
                                   "interrupted": kind == "turn_aborted",
                                   "last_assistant_message": data.get("last_agent_message") or ""}
