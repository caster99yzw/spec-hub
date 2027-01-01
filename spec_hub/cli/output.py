import json
import sys
from typing import Any


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_error(
    message: str,
    *,
    as_json: bool,
    code: int = 1,
    extra: dict[str, Any] | None = None,
) -> int:
    if as_json:
        payload: dict[str, Any] = {"ok": False, "error": message}
        if extra:
            payload.update(extra)
        _print_json(payload)
    else:
        print(f"Error: {message}", file=sys.stderr)
    return code
