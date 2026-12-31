"""Prompt template rendering for create-spec, implement-phase, verify, and review Claude sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from spec_hub.reviews.preferences import Preference, format_preference_index

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

# Single source of truth for Reviewer workspace dropdown grouping & display labels.
PROMPT_ASSET_META: dict[str, tuple[str, str, str]] = {
    "review_spec": ("review_prompt", "审查提示词", "审查 · Spec 草稿审查"),
    "review_coding": ("review_prompt", "审查提示词", "审查 · Coding 阶段审查"),
    "review_lesson": ("review_prompt", "审查提示词", "审查 · Lesson 教训审查"),
    "review_profile": ("review_prompt", "审查提示词", "审查 · 人设迭代工作区"),
    "exec_create_spec": ("exec_prompt", "执行提示词", "执行 · 新建 Spec 草稿"),
    "exec_enhance_spec": ("exec_prompt", "执行提示词", "执行 · Spec 语义增强"),
    "exec_implement_phase": ("exec_prompt", "执行提示词", "执行 · 分阶段开发实现"),
    "exec_verify_case": ("exec_prompt", "执行提示词", "执行 · 运行 Verify 验证"),
    "exec_distill_lesson": ("exec_prompt", "执行提示词", "执行 · 后台提炼 Lesson"),
}


def describe_prompt_asset(stem: str) -> tuple[str, str, str]:
    """Return `(group, group_label, display_title)` for a built-in prompt stem."""
    if stem in PROMPT_ASSET_META:
        return PROMPT_ASSET_META[stem]
    if stem.startswith("review_"):
        return ("review_prompt", "审查提示词", f"审查 · {stem[len('review_'):]}")
    if stem.startswith("exec_"):
        return ("exec_prompt", "执行提示词", f"执行 · {stem[len('exec_'):]}")
    return ("exec_prompt", "执行提示词", stem)


def render_create_spec_prompt(
    *,
    project_name: str,
    project_root: str,
    idea: str,
) -> str:
    template = (PROMPTS_DIR / "exec_create_spec.md").read_text(encoding="utf-8")
    return (
        template.replace("{{PROJECT_NAME}}", project_name)
        .replace("{{PROJECT_ROOT}}", project_root)
        .replace("{{IDEA}}", idea or "（用户尚未输入具体想法，请先询问需求）")
    )


def render_enhance_spec_prompt(*, spec: dict[str, Any]) -> str:
    template = (PROMPTS_DIR / "exec_enhance_spec.md").read_text(encoding="utf-8")
    return (
        template.replace("{{CODE}}", spec.get("code") or "")
        .replace("{{SLUG}}", spec["slug"])
        .replace("{{TITLE}}", spec["title"])
        .replace("{{PROJECT_NAME}}", spec["project"])
        .replace("{{PROJECT_ROOT}}", spec.get("project_root_path") or "")
        .replace("{{FILE_PATH}}", spec["file_path"])
        .replace("{{STATUS}}", spec["status"])
    )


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


def render_implement_phase_prompt(
    *,
    spec: dict[str, Any],
    phase_id: str | None = None,
) -> str:
    template = (PROMPTS_DIR / "exec_implement_phase.md").read_text(encoding="utf-8")
    if phase_id:
        pid = phase_id.strip().upper()
        phase = next((p for p in spec.get("phases", []) if p.get("id") == pid), None)
        if phase:
            todos = "\n".join(
                f"  - [{'x' if t['checked'] else ' '}] ({t['index']}) {t['text']}"
                for t in phase.get("todos", [])
            )
            phase_block = (
                f"请开始实现阶段 **{pid}：{phase.get('title', '')}**。\n"
                f"本阶段 TODO：\n{todos}\n"
                f"每完成一项 TODO，可使用 `spechub todo check {spec['slug']} {pid} <index>` 写回勾选。"
            )
        else:
            phase_block = f"请开始实现阶段 **{pid}**。"
    else:
        phase_block = "请先阅读该 Spec 文档并按 `### P1/P2/P3` 阶段顺序推进实现。"

    return (
        template.replace("{{SLUG}}", spec["slug"])
        .replace("{{TITLE}}", spec["title"])
        .replace("{{PROJECT_NAME}}", spec["project"])
        .replace("{{FILE_PATH}}", spec["file_path"])
        .replace("{{STATUS}}", spec["status"])
        .replace("{{PHASE_INSTRUCTION}}", phase_block)
    )


def render_verify_case_prompt(
    *,
    spec: dict[str, Any],
    verify_case: dict[str, Any],
    verify_project_root: str,
    changed_projects: list[dict[str, Any]] | None = None,
    note: str = "",
    output_dir: str | Path | None = None,
) -> str:
    template = (PROMPTS_DIR / "exec_verify_case.md").read_text(encoding="utf-8")
    projects_list = changed_projects or [
        {
            "name": spec["project"],
            "root_path": spec.get("project_root_path", ""),
        }
    ]
    changed_block = "\n".join(
        f"- `{p['name']}` (`{p['root_path']}`)" if p.get("root_path") else f"- `{p['name']}`"
        for p in projects_list
    )
    resolved_output_dir = (
        Path(output_dir)
        if output_dir is not None
        else Path(verify_project_root) / "outputs" / "verify"
    )
    report_path = resolved_output_dir / "report.md"
    note_text = note.strip() if note and note.strip() else "（无额外补充说明）"

    return (
        template.replace("{{SLUG}}", spec["slug"])
        .replace("{{TITLE}}", spec["title"])
        .replace("{{PROJECT_NAME}}", spec["project"])
        .replace("{{FILE_PATH}}", spec["file_path"])
        .replace("{{STATUS}}", spec["status"])
        .replace("{{CHANGED_PROJECTS}}", changed_block)
        .replace("{{VERIFY_PROJECT}}", verify_case["project"])
        .replace("{{VERIFY_PROJECT_ROOT}}", verify_project_root)
        .replace("{{VERIFY_NAME}}", verify_case["name"])
        .replace("{{VERIFY_TITLE}}", verify_case["title"])
        .replace("{{VERIFY_FILE_PATH}}", verify_case["file_path"])
        .replace("{{VERIFY_OUTPUT_DIR}}", str(resolved_output_dir))
        .replace("{{VERIFY_REPORT_PATH}}", str(report_path))
        .replace("{{NOTE}}", note_text)
    )


def _render_review_common(
    template_name: str,
    *,
    doc: dict[str, Any],
    preferences: list[Preference],
) -> str:
    template = (PROMPTS_DIR / template_name).read_text(encoding="utf-8")
    return (
        template.replace("{{CODE}}", doc.get("code") or "")
        .replace("{{SLUG}}", doc["slug"])
        .replace("{{TITLE}}", doc["title"])
        .replace("{{PROJECT_NAME}}", doc["project"])
        .replace("{{PROJECT_ROOT}}", doc.get("project_root_path") or "")
        .replace("{{FILE_PATH}}", doc["file_path"])
        .replace("{{STATUS}}", doc["status"])
        .replace("{{PREFERENCES_INDEX}}", format_preference_index(preferences))
    )


def render_review_spec_prompt(
    *,
    spec: dict[str, Any],
    preferences: list[Preference],
) -> str:
    return _render_review_common("review_spec.md", doc=spec, preferences=preferences)


def render_review_coding_prompt(
    *,
    spec: dict[str, Any],
    preferences: list[Preference],
    phase_id: str | None = None,
    review_scope: str = "当前仅预览。手动审查请指定 --phase、--round 和同组共用的 --series，先建立或读取基线。",
) -> str:
    rendered = _render_review_common("review_coding.md", doc=spec, preferences=preferences)
    if phase_id:
        pid = phase_id.strip().upper()
        phase = next((p for p in spec.get("phases", []) if p.get("id") == pid), None)
        if phase:
            todos = "\n".join(
                f"  - [{'x' if t['checked'] else ' '}] ({t['index']}) {t['text']}"
                for t in phase.get("todos", [])
            )
            phase_context = f"**{pid}：{phase.get('title', '')}**\n{todos}" if todos else f"**{pid}：{phase.get('title', '')}**"
        else:
            phase_context = f"**{pid}**"
    else:
        phase_context = "当前进行中的阶段（请核对 Spec 最新未完成 Phase 与当前 `git diff`）"
    return rendered.replace("{{PHASE_CONTEXT}}", phase_context).replace("{{REVIEW_SCOPE}}", review_scope)


def render_review_lesson_prompt(
    *,
    lesson: dict[str, Any],
    preferences: list[Preference],
) -> str:
    return _render_review_common("review_lesson.md", doc=lesson, preferences=preferences)


def render_reviewer_profile_prompt(
    *,
    repo_root: str | Path,
    preferences_dir: str | Path,
) -> str:
    template = (PROMPTS_DIR / "review_profile.md").read_text(encoding="utf-8")
    return (
        template.replace("{{REPO_ROOT}}", str(Path(repo_root).resolve()))
        .replace("{{PREFERENCES_DIR}}", str(Path(preferences_dir).resolve()))
        .replace("{{PROMPTS_DIR}}", str(PROMPTS_DIR.resolve()))
    )


