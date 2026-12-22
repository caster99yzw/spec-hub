"""Prompt template rendering for create-spec, implement-phase, and verify Claude sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def render_create_spec_prompt(
    *,
    project_name: str,
    project_root: str,
    idea: str,
) -> str:
    template = (PROMPTS_DIR / "create_spec.md").read_text(encoding="utf-8")
    return (
        template.replace("{{PROJECT_NAME}}", project_name)
        .replace("{{PROJECT_ROOT}}", project_root)
        .replace("{{IDEA}}", idea or "（用户尚未输入具体想法，请先询问需求）")
    )


def render_enhance_spec_prompt(*, spec: dict[str, Any]) -> str:
    template = (PROMPTS_DIR / "enhance_spec.md").read_text(encoding="utf-8")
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
    template = (PROMPTS_DIR / "distill_lesson.md").read_text(encoding="utf-8")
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
    template = (PROMPTS_DIR / "implement_phase.md").read_text(encoding="utf-8")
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
    template = (PROMPTS_DIR / "verify_case.md").read_text(encoding="utf-8")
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
