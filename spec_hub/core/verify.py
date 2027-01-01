"""Resolve every requested case before creating directories or starting agents."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spec_hub.config import PROMPTS_DIR
from spec_hub.core.verify_run import VERIFY_OUTPUT_DIR_ENV, VerifyRun, prepare_verify_output_dir, report_path
from spec_hub.core.verify_scan import (
    find_project_verify,
    normalize_verify_name,
    parse_csv_names,
    workspace_roots,
)
from spec_hub.runtime.settings import load_settings


def parse_verify_ref(ref: str) -> tuple[str, str]:
    """Parse `<project>:<name>` into `(project, normalized_name)`."""
    raw = ref.strip()
    project, sep, name = raw.partition(":")
    project = project.strip()
    norm_name = normalize_verify_name(name)
    if not sep or not project or not norm_name:
        raise ValueError(
            f"Invalid verify reference '{ref}': expected '<project>:<name>'"
        )
    return project, norm_name


@dataclass(frozen=True)
class VerifyPlan:
    spec: dict
    target: dict
    case: dict
    changed_projects: list[dict]
    note: str

    def prepare(self, *, create: bool) -> tuple[VerifyRun, str]:
        root = self.target["root_path"]
        run = VerifyRun(prepare_verify_output_dir(root, self.case["name"], create=create))
        prompt = render_verify_case_prompt(
            spec=self.spec, verify_case=self.case, verify_project_root=root,
            changed_projects=self.changed_projects, note=self.note, output_dir=run.output_dir,
        )
        return run, prompt

    def preview(self) -> dict:
        run, prompt = self.prepare(create=False)
        return {
            "slug": self.spec["slug"], "verify": self.case, "cwd": self.target["root_path"],
            "output_dir": run.output_dir, "report_path": run.report_path,
            "changed_projects": self.changed_projects, "note": self.note, "prompt": prompt,
        }


def plan_verifications(
    projects, spec: dict, cases: Sequence[tuple[str, str]],
    changed_projects: list[str] | None = None, note: str = "",
) -> list[VerifyPlan]:
    if not cases:
        raise ValueError("At least one verify case is required")
    workspace = workspace_roots(spec["project"], spec["project_root_path"])
    targets = {}
    ambiguous = set()
    for repo in workspace:
        name = repo["name"]
        if name in targets:
            ambiguous.add(name)
        targets[name] = dict(repo, id=spec["project_id"])

    def resolve(name):
        if name in ambiguous:
            raise ValueError(f"工作区存在多个同名仓库 '{name}'，请使用唯一的项目名")
        if name not in targets:
            targets[name] = projects.require(name)
        return targets[name]

    names = parse_csv_names(changed_projects) or [spec["project"]]
    changed = [{"name": name, "root_path": resolve(name)["root_path"]} for name in names]
    plans = []
    for project, name in cases:
        target = resolve(project)
        case = find_project_verify(target["name"], target["root_path"], name)
        plans.append(VerifyPlan(spec, target, case, changed, note))
    return plans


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
        .replace("{{VERIFY_REPORT_PATH}}", str(report_path(resolved_output_dir)))
        .replace("{{NOTE}}", note_text)
    )


def run_direct(service, plan: VerifyPlan, launch) -> int:
    profile = load_settings(service.store).resolve("verify")
    run, prompt = plan.prepare(create=True)
    return launch(
        plan.target["root_path"], prompt, profile=profile,
        extra_env={**service.paths.agent_env, VERIFY_OUTPUT_DIR_ENV: run.output_dir},
    )


def start_managed(sessions, plans: list[VerifyPlan], **options) -> list[dict]:
    started = []
    try:
        for plan in plans:
            run, prompt = plan.prepare(create=True)
            line = (
                f"请先完整阅读 {plan.case['file_path']} 并立即执行本次 Verify 验证，"
                f"完成后将结论报告写入 {run.report_path}；"
                f"不要自动执行 git commit 或 git push。\r"
            )
            session = sessions.start_session(
                project_id=plan.target["id"], project_name=plan.target["name"],
                cwd=plan.target["root_path"], mode="verify", label=plan.case["title"],
                spec_id=plan.spec["id"], spec_slug=plan.spec["slug"],
                resume=False, reuse_existing=False, initial_input=line,
                append_system_prompt=prompt, output=run, **options,
            )
            started.append(session)
        return [session.to_summary() for session in started]
    except Exception:
        for session in started:
            try:
                sessions.stop_session(session.session_id)
            except OSError:
                logging.getLogger(__name__).error("Unable to stop Verify session %s", session.session_id)
        raise
