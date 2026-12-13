"""Prompt template rendering for create-spec and implement-phase Claude sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


def render_create_spec_prompt(
    *,
    project_name: str,
    project_root: str,
    idea: str,
    reference_specs: list[dict[str, Any]],
) -> str:
    template = (PROMPTS_DIR / "create_spec.md").read_text(encoding="utf-8")
    if reference_specs:
        ref_block = "\n".join(
            f"- [{sp['project']}] `{sp['slug']}` — {sp['title']} "
            f"(status: {sp['status']}, file: `{sp['file_path']}`)"
            for sp in reference_specs
        )
    else:
        ref_block = "（无选中参考 Spec，必要时可运行 `spechub search <关键词> --json` 检索历史 Spec）"

    return (
        template.replace("{{PROJECT_NAME}}", project_name)
        .replace("{{PROJECT_ROOT}}", project_root)
        .replace("{{IDEA}}", idea or "（用户尚未输入具体想法，请先询问需求）")
        .replace("{{REFERENCE_SPECS}}", ref_block)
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
