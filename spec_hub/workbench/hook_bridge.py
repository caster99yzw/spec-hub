"""Lightweight Claude Code hook bridge script invoked via `--settings`."""

from __future__ import annotations

import json
import os
import sys
import urllib.request


def main() -> int:
    try:
        url = os.environ.get("SPECHUB_HOOK_URL", "").strip()
        if not url:
            return 0
        # Always read raw bytes and decode as UTF-8 so Windows GBK default encoding
        # never corrupts Chinese prompts or raises surrogate errors.
        raw_bytes = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8", "replace")
        raw = raw_bytes.decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {"raw": raw}

        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=1.5):
                pass
        except Exception:
            # Never block Claude CLI if the local workbench server is unavailable.
            pass
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
