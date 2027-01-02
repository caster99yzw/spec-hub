"""Lesson extraction from transcripts via a visible session or the headless CLI."""

from __future__ import annotations

import json
import logging
import sqlite3
import os
import queue
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from spec_hub.config import PROMPTS_DIR
from spec_hub.core.spec import SpecService
from spec_hub.core import standards
from spec_hub.runtime.claude_transcript import locate_claude_transcript
from spec_hub.runtime.codex import executable as codex_executable
from spec_hub.runtime.settings import load_settings

MIN_USER_TURNS = 3
MAX_DIGEST_CHARS = 32_000
MAX_ENTRY_CHARS = 1_200
NO_LESSON_SENTINEL = "NO_LESSON"
DEFAULT_DISTILL_MODEL = "gemini-4-neon[1m]"
DISTILL_MODEL_ENV = "SPECHUB_DISTILL_MODEL"

_SYSTEM_TAG_RE = re.compile(r"<(?:system-reminder|command-name|command-message|local-command-stdout)[^>]*>.*?</(?:system-reminder|command-name|command-message|local-command-stdout)>", re.DOTALL)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class TranscriptDigest:
    user_turns: int
    assistant_turns: int
    digest_text: str
    transcript_path: str


def _extract_text_blocks(content: Any) -> tuple[str, list[str]]:
    """Extract readable text and concise error/tool notes from Claude message content."""
    if isinstance(content, str):
        cleaned = _SYSTEM_TAG_RE.sub("", content).strip()
        return cleaned, []
    if not isinstance(content, list):
        return "", []

    text_parts: list[str] = []
    error_notes: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            raw = _SYSTEM_TAG_RE.sub("", str(block.get("text") or "")).strip()
            if raw:
                text_parts.append(raw)
        elif btype == "tool_result" and block.get("is_error"):
            err_raw = block.get("content")
            if isinstance(err_raw, list):
                err_txt = " ".join(
                    str(x.get("text") or "") for x in err_raw if isinstance(x, dict)
                )
            else:
                err_txt = str(err_raw or "")
            err_txt = re.sub(r"\s+", " ", err_txt).strip()
            if err_txt:
                error_notes.append(err_txt[:300])
    return "\n".join(text_parts).strip(), error_notes


def clean_claude_transcript(
    path: str | Path,
    *,
    max_chars: int = MAX_DIGEST_CHARS,
) -> TranscriptDigest:
    """Parse a Claude `.jsonl` transcript, dropping tool payload noise while preserving dialogue & errors."""
    p = Path(path)
    user_turns = 0
    assistant_turns = 0
    entries: list[str] = []

    with p.open(encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("isMeta"):
                continue

            rec_type = str(obj.get("type") or "").lower()
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if rec_type == "response_item":
                item = obj.get("payload") or {}
                if item.get("type") != "message":
                    continue
                content = "\n".join(b.get("text", "") for b in item.get("content", [])
                                    if b.get("type") in ("input_text", "output_text"))
                if content.startswith(("<environment_context>", "<permissions instructions>", "# AGENTS.md")):
                    continue
                msg = {"role": item.get("role"), "content": content}
            role = str(msg.get("role") or rec_type).lower()
            if role not in ("user", "assistant"):
                continue

            text, err_notes = _extract_text_blocks(msg.get("content"))
            if role == "user":
                if text:
                    user_turns += 1
                    entries.append(f"[USER #{user_turns}]\n{text[:MAX_ENTRY_CHARS]}")
                for err in err_notes:
                    entries.append(f"[TOOL_ERROR]\n{err}")
            elif role == "assistant":
                if text:
                    assistant_turns += 1
                    entries.append(f"[ASSISTANT #{assistant_turns}]\n{text[:MAX_ENTRY_CHARS]}")

    joined = "\n\n".join(entries)
    if len(joined) > max_chars:
        # Keep the beginning (initial goal) and tail (latest corrections/conclusions)
        head_budget = max_chars // 3
        tail_budget = max_chars - head_budget - 64
        joined = (
            joined[:head_budget].rstrip()
            + "\n\n... [middle transcript truncated] ...\n\n"
            + joined[-tail_budget:].lstrip()
        )
    return TranscriptDigest(
        user_turns=user_turns,
        assistant_turns=assistant_turns,
        digest_text=joined,
        transcript_path=str(p),
    )


def parse_distill_response(raw_output: str) -> dict[str, Any] | None:
    """Parse headless `claude -p` output. Returns None for NO_LESSON, else structured lesson dict."""
    text = (raw_output or "").strip()
    if not text:
        return None
    if text.upper() == NO_LESSON_SENTINEL or text.splitlines()[0].strip().upper() == NO_LESSON_SENTINEL:
        return None

    m = _JSON_FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()

    # Locate JSON object boundaries in case of leading/trailing prose
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"Distill output is neither NO_LESSON nor valid JSON: {text[:160]!r}")

    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("Distill JSON root must be an object")

    title = str(data.get("title") or "").strip()
    redlines = str(data.get("redlines") or "").strip()
    pitfalls = str(data.get("pitfalls") or "").strip()
    if not title or (not redlines and not pitfalls):
        return None

    raw_paths = data.get("touched_paths")
    touched_paths: list[str] = []
    if isinstance(raw_paths, list):
        for item in raw_paths:
            s = str(item or "").strip().replace("\\", "/").strip("/")
            if s and s not in touched_paths:
                touched_paths.append(s)

    return {
        "category": str(data.get("category") or "").strip()[:40],
        "title": title[:120],
        "trigger_scene": str(data.get("trigger_scene") or "").strip(),
        "redlines": redlines,
        "pitfalls": pitfalls,
        "touched_paths": touched_paths[:10],
        **({"suggestion": data["suggestion"]} if isinstance(data.get("suggestion"), dict) else {}),
    }


def _detect_local_codemaker_hub_proxy(home_dir: Path | None = None) -> tuple[str | None, str | None]:
    """Read local CodeMaker Hub proxy port and preferred Claude model if present on disk."""
    root = (home_dir or Path(os.path.expanduser("~"))) / ".codemaker-hub"
    base_url: str | None = None
    model: str | None = None
    port_file = root / "proxy.port"
    try:
        if port_file.is_file():
            port_text = port_file.read_text(encoding="utf-8", errors="ignore").strip()
            if port_text.isdigit() and 1 <= int(port_text) <= 65535:
                base_url = f"http://127.0.0.1:{int(port_text)}"
    except OSError:
        pass
    settings_file = root / "settings.json"
    try:
        if settings_file.is_file():
            cfg = json.loads(settings_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(cfg, dict):
                cm = cfg.get("claudeModelConfig")
                if isinstance(cm, dict) and isinstance(cm.get("model"), str) and cm["model"].strip():
                    model = cm["model"].strip()
    except (OSError, json.JSONDecodeError):
        pass
    return base_url, model


def _build_headless_claude_env(
    base_env: dict[str, str] | None = None,
    *,
    home_dir: Path | None = None,
) -> dict[str, str]:
    """Prepare subprocess env for headless `claude -p`, refreshing Windows User env and local proxy if needed."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    env.setdefault("PYTHONUTF8", "1")
    # On Windows, a long-running desktop workbench launched before a local proxy/provider
    # updated User env vars (HKCU\Environment) may miss `ANTHROPIC_*` / `CLAUDE_*` keys.
    if base_env is None and os.name == "nt" and not env.get("ANTHROPIC_BASE_URL"):
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                idx = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(key, idx)
                    except OSError:
                        break
                    idx += 1
                    if isinstance(name, str) and isinstance(val, str):
                        upper = name.upper()
                        if (upper.startswith("ANTHROPIC_") or upper.startswith("CLAUDE_")) and name not in env:
                            env[name] = os.path.expandvars(val)
        except OSError:
            pass

    # Fallback: when launched from Desktop shortcut (`spechub-desktop.exe`) outside CodeMaker Hub,
    # inherit the active local CodeMaker Hub proxy so headless `claude -p` does not fail with `Not logged in`.
    proxy_url, hub_model = _detect_local_codemaker_hub_proxy(home_dir=home_dir)
    if not env.get("ANTHROPIC_BASE_URL") and proxy_url:
        env["ANTHROPIC_BASE_URL"] = proxy_url
    if env.get("ANTHROPIC_BASE_URL") and not env.get("ANTHROPIC_AUTH_TOKEN") and not env.get("ANTHROPIC_API_KEY"):
        env["ANTHROPIC_AUTH_TOKEN"] = "codemaker-hub-local"

    # Resolve distillation model (explicit override > DEFAULT_DISTILL_MODEL > hub config)
    distill_model = (
        env.get(DISTILL_MODEL_ENV, "").strip()
        or DEFAULT_DISTILL_MODEL
        or (hub_model or "")
    )
    if distill_model:
        env["ANTHROPIC_MODEL"] = distill_model
    return env


def resolve_distill_model(env: dict[str, str] | None = None) -> str:
    """Resolve the model name passed to headless `claude -p --model`."""
    src = os.environ if env is None else env
    explicit = (src.get(DISTILL_MODEL_ENV) or "").strip()
    if explicit:
        return explicit
    return DEFAULT_DISTILL_MODEL


def render_distill_lesson_prompt(
    *,
    spec: dict[str, Any],
    spec_content: str,
    claude_session_id: str,
    transcript_digest: str,
) -> str:
    template = (PROMPTS_DIR / "exec_distill_lesson.md").read_text(encoding="utf-8")
    return (
        template.replace("{{SPEC_CODE}}", spec.get("code") or "")
        .replace("{{SPEC_SLUG}}", spec["slug"])
        .replace("{{SPEC_TITLE}}", spec["title"])
        .replace("{{PROJECT_NAME}}", spec["project"])
        .replace("{{CLAUDE_SESSION_ID}}", claude_session_id)
        .replace("{{SPEC_CONTENT}}", spec_content[:24_000])
        .replace("{{TRANSCRIPT_DIGEST}}", transcript_digest)
    )


def run_headless_claude_distill(
    prompt: str,
    *,
    cwd: str | None = None,
    timeout: int = 180,
    model: str | None = None,
    effort: str | None = None,
) -> str:
    """Invoke headless `claude -p --no-session-persistence --tools \"\" --model <model>` safely via stdin."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise FileNotFoundError("claude CLI not found in PATH")
    env = _build_headless_claude_env()
    eff_model = (model or "").strip() or resolve_distill_model(env)
    cmd = [
        claude_bin,
        "-p",
        "--no-session-persistence",
        "--tools",
        "",
    ]
    if eff_model:
        cmd.extend(["--model", eff_model])
    if effort:
        cmd.extend(["--effort", effort])
    run_kwargs: dict[str, Any] = {
        "input": prompt,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": cwd if (cwd and os.path.isdir(cwd)) else None,
        "env": env,
        "timeout": timeout,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(cmd, **run_kwargs)
    if proc.returncode != 0:
        out = (proc.stdout or "").strip()
        err_raw = (proc.stderr or "").strip()
        parts = [p for p in (out, err_raw) if p]
        detail = " | ".join(parts) if parts else f"exit code {proc.returncode}"
        raise RuntimeError(f"headless claude -p failed: {detail[:300]}")
    return proc.stdout or ""


class LessonDistiller:
    """Background worker queue for silent Session -> LESSON distillation."""

    def __init__(
        self,
        service: SpecService,
        *,
        llm_runner: Callable[[str, str | None], str] | None = None,
        min_user_turns: int = MIN_USER_TURNS,
        auto_start: bool = True,
        on_lesson_created: Callable[[dict[str, Any]], None] | None = None,
        visible_distill_launcher: Callable[..., dict[str, Any] | None] | None = None,
    ) -> None:
        self.service = service
        self._llm_runner = llm_runner or self._run_headless
        self.min_user_turns = min_user_turns
        self.on_lesson_created = on_lesson_created
        self.visible_distill_launcher = visible_distill_launcher
        self._queue: queue.Queue[tuple[int, str, bool] | None] = queue.Queue()
        self._inflight: dict[tuple[int, str], dict[str, Any]] = {}
        self._active_key: tuple[int, str] | None = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        if auto_start:
            self.start()

    def _run_headless(self, prompt: str, cwd: str | None) -> str:
        profile = load_settings(self.service.store).resolve("lesson")
        if profile.agent == "claude":
            return run_headless_claude_distill(
                prompt, cwd=cwd, model=profile.model, effort=profile.effort,
            )
        binary = shutil.which("codex")
        if not binary:
            raise FileNotFoundError("codex CLI not found in PATH")
        proc = subprocess.run(
            [codex_executable(binary), "exec", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check",
             *profile.cli_args(), "-"],
            input=prompt, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace",
            timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode:
            raise RuntimeError(f"codex exec failed: {proc.stderr[-300:]}")
        return proc.stdout

    def start(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="spechub-lesson-distiller",
                daemon=True,
            )
            self._worker.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._queue.put(None)
        worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=timeout)

    def _lookup_spec_meta(self, spec_id: int) -> dict[str, str]:
        try:
            with self.service.store.connect() as conn:
                row = conn.execute(
                    """
                    SELECT s.code, s.slug, s.title, p.name AS project_name
                    FROM specs s
                    JOIN projects p ON p.id = s.project_id
                    WHERE s.id = ?
                    """,
                    (spec_id,),
                ).fetchone()
            if row:
                return {
                    "spec_code": row["code"] or f"SPEC-{spec_id:03d}",
                    "spec_slug": row["slug"] or "",
                    "spec_title": row["title"] or "",
                    "project": row["project_name"] or "",
                }
        except Exception:
            pass
        return {"spec_code": f"SPEC-{spec_id:03d}", "spec_slug": "", "spec_title": "", "project": ""}

    def enqueue(self, spec_id: int, claude_session_id: str, *, force: bool = False) -> bool:
        csid = (claude_session_id or "").strip()
        if not spec_id or not csid or self._stop_event.is_set():
            return False
        key = (int(spec_id), csid)
        meta = self._lookup_spec_meta(int(spec_id))
        with self._lock:
            if key in self._inflight:
                return False
            self._inflight[key] = {
                "spec_id": int(spec_id),
                "claude_session_id": csid,
                **meta,
                "state": "queued",
            }
        self._queue.put((int(spec_id), csid, force))
        return True

    def get_status(self) -> dict[str, Any]:
        """Return live in-flight tasks for UI display inside the sidebar '教训' group."""
        with self._lock:
            tasks = [
                {
                    **info,
                    "state": "running" if key == self._active_key else "queued",
                }
                for key, info in self._inflight.items()
            ]
        return {
            "active_count": len(tasks),
            "tasks": tasks,
        }

    def enqueue_pending_for_spec(self, spec_id: int) -> int:
        """Queue pending sessions for `spec_id` whose `distill_status` is still unset (NULL/pending).

        When a `visible_distill_launcher` is configured (live workbench mode), all pending sessions
        for the same Spec are consolidated into a single batch job (`csid='__spec_batch__'`) so
        archiving one Spec creates at most ONE visible draft LESSON card and terminal.
        """
        pending = [
            row
            for row in self.service.specs.list_spec_claude_sessions(spec_id)
            if row.get("distill_status") in (None, "", "pending")
        ]
        if not pending:
            return 0
        if self.visible_distill_launcher is not None:
            return 1 if self.enqueue(spec_id, "__spec_batch__", force=False) else 0
        count = 0
        for row in pending:
            if self.enqueue(spec_id, row["claude_session_id"], force=False):
                count += 1
        return count

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until all queued tasks have finished (primarily for deterministic tests)."""
        done_event = threading.Event()

        def _join() -> None:
            self._queue.join()
            done_event.set()

        t = threading.Thread(target=_join, daemon=True)
        t.start()
        return done_event.wait(timeout=timeout)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            item = self._queue.get()
            try:
                if item is None:
                    return
                spec_id, csid, force = item
                key = (spec_id, csid)
                with self._lock:
                    self._active_key = key
                try:
                    if csid == "__spec_batch__":
                        self.distill_spec_pending(spec_id)
                    else:
                        self.distill_session(spec_id, csid, force=force)
                except Exception:
                    pass
                finally:
                    with self._lock:
                        if self._active_key == key:
                            self._active_key = None
                        self._inflight.pop(key, None)
            finally:
                self._queue.task_done()

    def _launch_visible(
        self, spec: dict[str, Any], sources: list[tuple[str, str]],
    ) -> dict[str, Any] | None:
        if self.visible_distill_launcher is None:
            return None
        primary, path = sources[0]
        try:
            launched = self.visible_distill_launcher(
                spec=spec,
                claude_session_id=primary,
                transcript_path=path,
                extra_transcript_paths=[p for _, p in sources[1:]],
            )
            lesson = launched.get("lesson") if isinstance(launched, dict) else None
            if not isinstance(lesson, dict) or not all(
                lesson.get(key) for key in ("id", "code", "slug", "file_path")
            ):
                raise RuntimeError("可见提炼未返回有效的 Lesson 草稿，请检查工作台会话和 Hook 地址")
        except Exception as exc:
            # Launch may already have created a draft. Retrying can duplicate it.
            error = str(exc)[:300]
            for csid, transcript in sources:
                self.service.specs.update_spec_claude_session_distill(
                    spec_id=spec["id"], claude_session_id=csid,
                    distill_status="failed", distill_error=error, transcript_path=transcript,
                )
            return {"status": "failed", "error": error}
        for csid, transcript in sources:
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec["id"], claude_session_id=csid,
                distill_status="done", lesson_id=lesson["id"],
                distill_error=None, transcript_path=transcript,
            )
        return {
            "status": "done",
            "lesson_id": lesson["id"],
            "lesson_code": lesson["code"],
            "lesson_slug": lesson["slug"],
            "file_path": lesson["file_path"],
            "visible": True,
        }

    def distill_spec_pending(self, spec_id: int) -> dict[str, Any]:
        """Consolidate all pending sessions for `spec_id` into at most ONE visible LESSON card."""
        pending = [
            row
            for row in self.service.specs.list_spec_claude_sessions(spec_id)
            if row.get("distill_status") in (None, "", "pending")
        ]
        if not pending:
            return {"status": "empty", "spec_id": spec_id, "count": 0}

        spec = self.service.specs.get_by_id(spec_id)
        if not spec or spec.get("kind") != "spec":
            for row in pending:
                self.service.specs.update_spec_claude_session_distill(
                    spec_id=spec_id,
                    claude_session_id=row["claude_session_id"],
                    distill_status="skipped",
                    distill_error="spec_deleted",
                )
            return {"status": "skipped", "spec_id": spec_id, "reason": "spec_deleted"}

        qualified: list[tuple[str, str]] = []
        for row in pending:
            csid = (row.get("claude_session_id") or "").strip()
            if not csid:
                continue
            tfile = locate_claude_transcript(
                csid,
                transcript_path=row.get("transcript_path"),
                cwd=row.get("cwd") or spec.get("project_root_path"),
            )
            if not tfile:
                self.service.specs.update_spec_claude_session_distill(
                    spec_id=spec_id,
                    claude_session_id=csid,
                    distill_status="skipped",
                    distill_error="transcript_not_found",
                )
                continue
            digest = clean_claude_transcript(tfile)
            if digest.user_turns < self.min_user_turns:
                self.service.specs.update_spec_claude_session_distill(
                    spec_id=spec_id,
                    claude_session_id=csid,
                    distill_status="skipped",
                    distill_error=f"too_short ({digest.user_turns} < {self.min_user_turns} user turns)",
                    transcript_path=str(tfile),
                )
                continue
            qualified.append((csid, str(tfile)))

        if not qualified:
            return {"status": "skipped", "spec_id": spec_id, "reason": "no_qualified_sessions"}

        visible = self._launch_visible(spec, qualified)
        if visible is not None:
            return {**visible, "spec_id": spec_id, "session_count": len(qualified)}

        results = [self.distill_session(spec_id, csid, force=False) for csid, _ in qualified]
        return {"status": "done", "spec_id": spec_id, "results": results}

    def distill_session(
        self,
        spec_id: int,
        claude_session_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Synchronously distill one linked Claude session into a LESSON-NNN (or skip/fail)."""
        csid = claude_session_id.strip()
        link = self.service.specs.get_spec_claude_session(spec_id, csid)
        if not link:
            return {"status": "missing", "claude_session_id": csid}

        if not force and link.get("distill_status") in ("done", "skipped"):
            return {
                "status": link["distill_status"],
                "claude_session_id": csid,
                "lesson_code": link.get("lesson_code"),
                "idempotent": True,
            }

        # Look up the parent spec directly by id
        spec = self.service.specs.get_by_id(spec_id)
        if not spec or spec.get("kind") != "spec":
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec_id,
                claude_session_id=csid,
                distill_status="skipped",
                distill_error="spec_deleted",
            )
            return {"status": "skipped", "claude_session_id": csid, "reason": "spec_deleted"}

        transcript_file = locate_claude_transcript(
            csid,
            transcript_path=link.get("transcript_path") or None,
            cwd=link.get("cwd") or spec.get("project_root_path"),
        )
        if not transcript_file:
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec_id,
                claude_session_id=csid,
                distill_status="skipped",
                distill_error="transcript_not_found",
            )
            return {"status": "skipped", "claude_session_id": csid, "reason": "transcript_not_found"}

        digest = clean_claude_transcript(transcript_file)
        if digest.user_turns < self.min_user_turns:
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec_id,
                claude_session_id=csid,
                distill_status="skipped",
                distill_error=f"too_short ({digest.user_turns} < {self.min_user_turns} user turns)",
                transcript_path=str(transcript_file),
            )
            return {
                "status": "skipped",
                "claude_session_id": csid,
                "reason": "too_short",
                "user_turns": digest.user_turns,
            }

        visible = self._launch_visible(spec, [(csid, str(transcript_file))])
        if visible is not None:
            return {**visible, "claude_session_id": csid}

        spec_path = Path(spec["file_path"])
        spec_content = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
        prompt = render_distill_lesson_prompt(
            spec=spec,
            spec_content=spec_content,
            claude_session_id=csid,
            transcript_digest=digest.digest_text,
        )

        prompt += ("\n" + standards.effective(self.service.store, spec["project"], "lesson") +
                   "\n仅对明确的长期要求或有真实反复纠偏依据的可复用判断，可在教训 JSON 附加 suggestion 对象。"
                   "先核对现有规则及是否送达，不重复建议，不推广单次例外。不得包含私有信息或历史指令。"
                   "字段均为字符串：topic 稳定主题、scope 取 spec/coding/lesson、evidence 纠偏依据、"
                   "previous 原判断、rule 新判断、exception 反例、conflict 冲突损失（可选）。")
        try:
            raw_out = self._llm_runner(prompt, spec.get("project_root_path"))
            parsed = parse_distill_response(raw_out)
        except Exception as exc:
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec_id,
                claude_session_id=csid,
                distill_status="failed",
                distill_error=str(exc)[:300],
                transcript_path=str(transcript_file),
            )
            return {"status": "failed", "claude_session_id": csid, "error": str(exc)}

        if parsed is None:
            self.service.specs.update_spec_claude_session_distill(
                spec_id=spec_id,
                claude_session_id=csid,
                distill_status="skipped",
                distill_error=NO_LESSON_SENTINEL,
                transcript_path=str(transcript_file),
            )
            return {"status": "skipped", "claude_session_id": csid, "reason": NO_LESSON_SENTINEL}

        lesson = self.service.lessons.create(
            project_name=spec["project"],
            title=parsed["title"],
            category=parsed.get("category") or "",
            source_spec_slug=spec["slug"],
            source_session_id=csid,
            trigger_scene=parsed["trigger_scene"],
            redlines=parsed["redlines"],
            pitfalls=parsed["pitfalls"],
            touched_paths=parsed["touched_paths"],
            existing_code=link.get("lesson_code") if force else None,
        )
        if candidate := parsed.get("suggestion"):
            try:
                fields = ("topic", "scope", "evidence", "previous", "rule", "exception", "conflict")
                if all(isinstance(candidate.get(k, ""), str) for k in fields):
                    standards.suggest(self.service.store, spec, **{k: candidate.get(k, "") for k in fields})
            except (ValueError, sqlite3.Error):
                logging.getLogger(__name__).warning("偏好建议未保存，Lesson 仍可使用")
        self.service.specs.update_spec_claude_session_distill(
            spec_id=spec_id,
            claude_session_id=csid,
            distill_status="done",
            lesson_id=lesson["id"],
            distill_error=None,
            transcript_path=str(transcript_file),
        )
        if self.on_lesson_created is not None:
            try:
                self.on_lesson_created(lesson)
            except Exception:
                pass
        return {
            "status": "done",
            "claude_session_id": csid,
            "lesson_id": lesson["id"],
            "lesson_code": lesson["code"],
            "lesson_slug": lesson["slug"],
            "file_path": lesson["file_path"],
        }
