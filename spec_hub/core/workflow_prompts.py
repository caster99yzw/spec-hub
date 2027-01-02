"""Phase implementation and automated single-line terminal prompts."""

from __future__ import annotations

import re
from typing import Any

from spec_hub.config import PROMPTS_DIR

SPEC_WF_ID = "S1"
LESSON_WF_ID = "L1"
RECHECK_PREFIX = "仅复核："

DEFAULT_MAX_ROUNDS: dict[str, int] = {
    "spec": 2,
    "coding": 3,
    "lesson": 2,
}


def build_review_kickstart_line(
    domain: str,
    slug: str,
    *,
    phase_id: str | None = None,
    round_number: int = 1,
    max_rounds: int | None = None,
    next_cmd: str = "",
) -> str:
    """Build a short single-line terminal instruction for the next Review/remediation round."""
    eff_max = max_rounds if max_rounds is not None else DEFAULT_MAX_ROUNDS.get(domain, 3)
    domain_label = {"spec": "Spec", "coding": "Coding", "lesson": "Lesson"}.get(domain, domain)
    phase_flag = (
        f" --phase {phase_id.strip().upper()}"
        if (domain == "coding" and phase_id and phase_id not in (SPEC_WF_ID, LESSON_WF_ID))
        else ""
    )
    cli_cmd = f"spechub review prompt {domain} {slug}{phase_flag}"
    protocol_tail = (
        "独立核对交付结果、组合操作、遗漏和必验证据。通过即停。只因实际变化、遗留问题或证据缺失追加复核，"
        "同一问题无新证据或可行办法时说明卡点、已尝试动作和下一步选项，交还人工。"
        f"只差复核时下一步写 [NEXT_CMD] {RECHECK_PREFIX}<复核范围>，仍需改动时直接写整改事项。"
        "回复末尾单独输出任务状态：[TASK:passed]（零缺陷且本轮一行未改）、"
        "[TASK:review]（需继续整改/复审，并在下一行附 `[NEXT_CMD] <下一步具体指令>`）"
        "或 [TASK:escalated]（需人工确认）。\r"
    )
    sanitized_cmd = re.sub(r"[\r\n]+", " ", (next_cmd or "")).strip()
    if round_number > DEFAULT_MAX_ROUNDS[domain]:
        command = f"{cli_cmd} --round {round_number}" if phase_flag else cli_cmd
        scope = f"核对范围为 {sanitized_cmd}。" if sanitized_cmd else ""
        return (
            f"请执行一次只读 {domain_label} 复核，先运行 `{command}`。"
            f"{scope}只核对未决问题、实际变化和受影响路径，依据失效时按提示复读。"
            "测试前说明范围和原因，默认禁止全量回归。只记录证据，不改文件。"
            "发现问题列出整改待办，禁止自行加轮。" + protocol_tail
        )
    if domain == "coding" and phase_flag:
        scope = "完整审查本阶段" if round_number == 1 else "同一会话且依据有效时仅增量复审上轮问题、实际变化和受影响路径，否则按提示完整复读"
        followup = f" 上轮待办（服从本轮范围）为 {sanitized_cmd}。" if sanitized_cmd else ""
        return (
            f"请执行 Coding Review（第 {round_number}/{eff_max} 轮），"
            f"先运行 `{cli_cmd} --round {round_number}`，{scope}。"
            f"测试前说明选项和原因，默认禁止全量回归。按 L1 要求修订并记录证据。{followup}{protocol_tail}"
        )
    if sanitized_cmd:
        return (
            f"请按上轮 {domain_label} Review 下一步指令继续执行（第 {round_number}/{eff_max} 轮）："
            f"先运行 `{cli_cmd}`，按本轮要求复核上轮待办：{sanitized_cmd}。{protocol_tail}"
        )
    return (
        f"请执行本阶段 {domain_label} Review（第 {round_number}/{eff_max} 轮）："
        f"先运行 `{cli_cmd}` 获取完整审查要求与偏好红线，按要求自查并在 L1 范围内直接修订；"
        f"{protocol_tail}"
    )


def build_phase_dispatch_line(slug: str, phase_id: str, *, file_path: str = "") -> str:
    """Build the single-line terminal instruction to start implementing a Spec phase."""
    pid = phase_id.strip().upper()
    return (
        f"请开始实现 {slug} 的 {pid} 阶段"
        f"（Spec 路径：{file_path}），先通读定稿正文及确认的取舍，只实施本阶段。无法开工时末行单独写 [TASK:pending]。完成后用 spechub todo check 更新进度；"
        f"先运行 spechub pref context {slug} --scope coding 核对当前项目标准，后续相关判断前刷新，不沿用已撤销的偏好。"
        "仅执行当前阶段，不自行转入下一阶段。每次有实质进展可另起一行写 [进度] 已做事项及下一步。"
        "交付时逐行写 [必验通过] 检查名 | 证据和选测原因。必验或可选后接通过、失败、未验证、不适用，"
        "更新沿用同名，缺必验时列出原因、可行选项和代价，末行写 [TASK:pending]。"
        "授权范围内自主调查、选测、修复。插话先答再接续，纠偏保留有效工作，假设性提问不扩大授权。"
        "明确叫停后不再执行，手动继续时先重查上述命令，核对用户改动与外部结果，冲突先问。无新证据时停止重复尝试。"
        "按风险说明复用、缺口与必验结果，区分通过、失败、未验证、不适用。仅准备交付时末行单独写 [TASK:review]。"
        "不要自动执行 git commit 或 git push，等人工 review 后再由用户发起提交。\r"
    )


def build_spec_draft_kickstart_line(
    code: str, *, file_path: str = "", idea: str = ""
) -> str:
    """Build the single-line terminal instruction to draft a new Spec."""
    return (
        f"先运行 spechub pref context {code} --scope spec 核对适用判断，再运行 `spechub catalog --json` 自主检索跨项目历史 SPEC 与 LESSON（精读 0~3 篇最相关条目），"
        f"手动继续时重查当前标准，先核对暂停期间的用户修改和外部结果，冲突先问。再帮我起草并完善 Spec「{code}」（文件路径：{file_path}），"
        "先核实项目 README、现状与历史，区分事实和推断，用具体操作比较选择、推荐和后果。"
        "先讨论时不落盘。涉及界面时先展示入口、可点动作与反馈。按模板保留原话、所有对比场景、交互稿和异常恢复，"
        "区分确认与建议，改口同步示例和阶段。小需求可合并章节，只需一条结果型 TODO。"
        "仅讨论、提问、待反馈或部分保存时末行单独写 [TASK:pending]，明确要求审查或完整稿讨论结束后写 [TASK:review]。"
        f"初步想法：{idea or '待讨论'}。"
        f"注意：当前为草稿阶段，不要实现正式业务代码，仅限需求澄清、完善文档与必要的临时原型验证。\r"
    )


def build_lesson_distill_kickstart_line(
    *,
    claude_session_id: str,
    transcript_path: str,
    spec_code: str,
    spec_file_path: str,
    lesson_file_path: str,
    extra_transcript_paths: list[str] | None = None,
) -> str:
    """Build the single-line terminal instruction to distill a LESSON from one or more source sessions."""
    all_paths = [transcript_path] + [
        p for p in (extra_transcript_paths or []) if p and p != transcript_path
    ]
    if len(all_paths) > 1:
        joined = "、".join(f"`{p}`" for p in all_paths)
        src_desc = (
            f"源 Spec `{spec_code}`（`{spec_file_path}`）关联的 {len(all_paths)} 份会话 transcript（{joined}）"
        )
    else:
        src_desc = (
            f"源会话 `{claude_session_id}`（transcript：`{transcript_path}`）与源 Spec `{spec_code}`（`{spec_file_path}`）"
        )
    return (
        f"请从{src_desc}"
        f"中综合去重提炼可复用的工程教训与红线，直接精炼写入 `{lesson_file_path}`（保留编号/项目元信息，严禁复述 Spec 原文，"
        f"只保留真实摩擦/纠偏/返工踩坑，最多 1~3 条红线与教训）。"
        "先核对已有正文和用户改动，只补缺失工作，冲突先问。自检来源、真实纠偏、适用范围及与既有教训的差异。"
        "来源缺失或自检未完成请说明阻碍。确认无增量时保持占位稿不变，仅回复 NO_LESSON。"
        "长期偏好仅建议。自检通过后仅在回复末行写 [TASK:passed]，正文不得包含控制标记。\r"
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
