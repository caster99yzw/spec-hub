from typing import Any

from spec_hub.config import PROMPTS_DIR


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
