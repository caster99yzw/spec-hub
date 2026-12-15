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
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                resp_raw = resp.read().decode("utf-8", errors="replace").strip()
            if resp_raw:
                try:
                    resp_obj = json.loads(resp_raw)
                except json.JSONDecodeError:
                    resp_obj = None
                if isinstance(resp_obj, dict) and isinstance(resp_obj.get("hook_output"), dict):
                    out_bytes = (
                        json.dumps(resp_obj["hook_output"], ensure_ascii=False) + "\n"
                    ).encode("utf-8")
                    if hasattr(sys.stdout, "buffer"):
                        sys.stdout.buffer.write(out_bytes)
                        sys.stdout.buffer.flush()
                    else:
                        sys.stdout.write(out_bytes.decode("utf-8", errors="replace"))
                        sys.stdout.flush()
        except Exception:
            # Never block Claude CLI if the local workbench server is unavailable.
            pass
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
