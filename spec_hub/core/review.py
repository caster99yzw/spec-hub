from pathlib import Path
from typing import Any

from spec_hub.config import PROMPTS_DIR
from spec_hub.core.preferences import Preference, format_preference_index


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
