"""Managed verification output and one-time missing-report reminder."""

import re
from datetime import datetime
from pathlib import Path

from spec_hub.core.verify_scan import normalize_verify_name

SAFE_DIR_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
VERIFY_OUTPUT_DIR_ENV = "SPECHUB_VERIFY_OUTPUT_DIR"


def prepare_verify_output_dir(
    project_root: str | Path,
    verify_name: str,
    *,
    timestamp: datetime | None = None,
    create: bool = True,
) -> Path:
    """Compute (and optionally pre-create) `<project_root>/outputs/verify/<YYYYMMDD-HHMMSS>-<name>`."""
    ts = (timestamp or datetime.now()).strftime("%Y%m%d-%H%M%S")
    safe_name = SAFE_DIR_SEGMENT_RE.sub("-", normalize_verify_name(verify_name)).strip("-.")
    if not safe_name:
        safe_name = "verify"

    base_dir = Path(project_root).expanduser().resolve() / "outputs" / "verify"
    candidate = base_dir / f"{ts}-{safe_name}"
    if not create:
        return candidate.resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    suffix = 2
    while True:
        try:
            candidate.mkdir()
            return candidate.resolve()
        except FileExistsError:
            candidate = base_dir / f"{ts}-{safe_name}-{suffix}"
            suffix += 1


def report_path(directory: str | Path) -> Path:
    return Path(directory) / "report.md"


class VerifyRun:
    def __init__(self, directory: str | Path):
        path = Path(directory).expanduser().resolve()
        self.output_dir = str(path)
        self.report_path = str(report_path(path))
        self.terminal_log_path = str(path / "terminal.log")
        self.stop_report_reminded = False
        self._log = None

    def prepare(self, env: dict[str, str]) -> None:
        Path(self.output_dir).mkdir(parents=True, exist_ok=True)
        env[VERIFY_OUTPUT_DIR_ENV] = self.output_dir
        try:
            self._log = open(self.terminal_log_path, "a", encoding="utf-8", errors="replace")
        except OSError:
            self._log = None

    def write(self, text: str) -> None:
        if self._log:
            try:
                self._log.write(text)
                self._log.flush()
            except OSError:
                pass

    def close(self) -> None:
        if self._log:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None

    def check_stop(self, stop_hook_active: bool) -> dict[str, str] | None:
        if self.stop_report_reminded or stop_hook_active:
            return None
        report = Path(self.report_path)
        try:
            if report.is_file() and report.stat().st_size:
                return None
        except OSError:
            pass
        self.stop_report_reminded = True
        return {
            "decision": "block",
            "reason": (
                "请先将本次验证的结论报告（总体结论 Pass/Fail、关键指标/问题与产物路径）"
                f"写入 `{self.report_path}`，然后再结束回复。"
            ),
        }
