from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import time

from spec_hub import __version__
from spec_hub.runtime.codex import executable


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
