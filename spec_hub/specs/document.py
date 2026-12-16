"""Spec Markdown document structure: metadata, P1/P2/P3 phases, and TODO writeback."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PHASE_HEADING_RE = re.compile(
    r"^(#{2,4})\s+(P\d+(?:-[A-Za-z0-9]+)?)"
    r"(?:\s*(?:[（(][^）)\r\n]+[）)])?\s*[:：\-—–·]\s*(.*)|\s+(.+)|\s*([（(][^）)\r\n]+[）)]))?$"
)
TODO_LINE_RE = re.compile(r"^(\s*-\s+\[)([ xX])(\]\s+)(.*)$")
H1_RE = re.compile(r"^#\s+(.+?)\s*$")
STATUS_QUOTE_RE = re.compile(r"^>\s*状态\s*[:：]\s*(.+?)\s*$")
KV_QUOTE_RE = re.compile(r"^>\s*([A-Za-z_][A-Za-z0-9_-]*)\s*[:：]\s*(.+?)\s*$")
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
SECTION_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
CODE_FENCE_RE = re.compile(r"^\s*```")

STATUS_DISPLAY_LABELS = {
    "draft": "草稿（draft）",
    "saved": "已保存（saved）",
    "in_progress": "开发中（in_progress）",
    "done": "开发完成（done）",
    "archived": "已归档（archived）",
}


@dataclass
class TodoItem:
    index: int
    phase_id: str
    line_no: int
    checked: bool
    text: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PhaseInfo:
    id: str
    title: str
    line_no: int
    todos: list[TodoItem] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.todos)

    @property
    def done(self) -> int:
        return sum(1 for t in self.todos if t.checked)

    @property
    def completed(self) -> bool:
        return self.total > 0 and self.done == self.total

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "line_no": self.line_no,
            "done": self.done,
            "total": self.total,
            "completed": self.completed,
            "todos": [t.to_dict() for t in self.todos],
        }


@dataclass
class ParsedSpec:
    title: str
    frontmatter: dict[str, Any]
    inferred_status: str | None
    doc_date: str
    phases: list[PhaseInfo]

    def phases_as_dicts(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.phases]


def default_spec_template(
    title: str,
    date_str: str,
    *,
    project_name: str = "",
    project_root: str = "",
) -> str:
    """Default formal/draft Spec template aligned with existing project Spec conventions."""
    project_line = ""
    if project_name:
        root_part = f" (`{project_root}`)" if project_root else ""
        project_line = f"> 项目：{project_name}{root_part}\n"
    return (
        f"# {title}\n\n"
        f"> 状态：草稿（draft） · 创建于 {date_str}\n"
        f"{project_line}\n"
        "## 背景\n"
        "<要解决的问题、现状与必要依据；不清楚的部分标待讨论>\n\n"
        "## 目标\n"
        "<本次交付应达到的结果>\n\n"
        "## 范围与非目标\n"
        "- 包含：\n"
        "- 不包含：\n\n"
        "## 核心概念\n"
        "| 概念 | 定义与职责 | 与其他概念的关系 |\n"
        "|---|---|---|\n"
        "| <名称> | <定义与边界> | <关系> |\n\n"
        "## 需求详述\n"
        "- R-1：<明确且可验收的需求>\n\n"
        "## 实现目录结构\n"
        "<项目相对路径树，标明复用 / 修改 / 计划新增及职责>\n\n"
        "## 落地路径与阶段 TODO\n\n"
        "### P1：<阶段名称>\n"
        "- 对应需求：R-1\n"
        "- 前置依赖：无\n"
        "- 参考：无\n"
        "- 实现落点：<本阶段涉及的目录/文件及职责>\n"
        "- 可执行 TODO：\n"
        "  - [ ] <具体动作与预期产物>\n"
        "- 验收目标：\n"
        "  - <本阶段可观察的通过条件>\n"
        "- 验证方式：<如何检查通过条件及保留证据>\n"
        "- 约束与不变项：\n"
        "  - P1-C1：<本阶段必须满足的约束；无则写无>\n\n"
        "## 整体验收标准\n"
        "| 编号 | 对应需求 / 约束 | 对应阶段 | 通过条件 | 验证方式与所需证据 |\n"
        "|---|---|---|---|---|\n"
        "| AC-1 | R-1 / P1-C1 | P1 | <可观察的结果> | <验证方法与证据> |\n\n"
        "## 备注 / 待澄清\n"
        "无。\n"
    )


def _parse_yaml_frontmatter(lines: list[str]) -> tuple[dict[str, Any], int]:
    if not lines or lines[0].strip() != "---":
        return {}, 0
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, 0
    fm: dict[str, Any] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key:
                fm[key] = val
    return fm, end_idx + 1


def _infer_status(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.lower()
    if "archived" in low or "已归档" in raw or "归档" in raw:
        return "archived"
    if "done" in low or "开发完成" in raw or "已完成" in raw:
        return "done"
    if "in_progress" in low or "开发中" in raw or "进行中" in raw:
        return "in_progress"
    if "saved" in low or "已保存" in raw:
        return "saved"
    if "draft" in low or "草稿" in raw:
        return "draft"
    return None


def parse_spec_text(text: str, fallback_title: str = "") -> ParsedSpec:
    lines = text.splitlines()
    frontmatter, start_idx = _parse_yaml_frontmatter(lines)

    title = str(frontmatter.get("title", "")).strip()
    inferred_status = _infer_status(
        str(frontmatter.get("status", "")) if "status" in frontmatter else None
    )

    phases: list[PhaseInfo] = []
    current_phase: PhaseInfo | None = None
    in_code_fence = False
    doc_date = ""

    for i in range(start_idx, len(lines)):
        line = lines[i]
        line_no = i + 1

        if CODE_FENCE_RE.match(line):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        if not title:
            m_h1 = H1_RE.match(line)
            if m_h1:
                title = m_h1.group(1).strip()
                continue

        if line_no <= start_idx + 25 and line.startswith(">"):
            if not doc_date:
                m_date = DATE_RE.search(line)
                if m_date:
                    doc_date = m_date.group(1)
            m_status = STATUS_QUOTE_RE.match(line)
            if m_status:
                frontmatter.setdefault("status_line", m_status.group(1).strip())
                if inferred_status is None:
                    inferred_status = _infer_status(m_status.group(1))
                continue
            m_kv = KV_QUOTE_RE.match(line)
            if m_kv:
                frontmatter.setdefault(m_kv.group(1).strip(), m_kv.group(2).strip())
                continue

        m_phase = PHASE_HEADING_RE.match(line)
        if m_phase:
            current_phase = PhaseInfo(
                id=m_phase.group(2).upper(),
                title=(m_phase.group(3) or m_phase.group(4) or m_phase.group(5) or "").strip(),
                line_no=line_no,
                todos=[],
            )
            phases.append(current_phase)
            continue

        if current_phase is not None and SECTION_H2_RE.match(line):
            current_phase = None
            continue

        if current_phase is not None:
            m_todo = TODO_LINE_RE.match(line)
            if m_todo:
                current_phase.todos.append(
                    TodoItem(
                        index=len(current_phase.todos) + 1,
                        phase_id=current_phase.id,
                        line_no=line_no,
                        checked=m_todo.group(2).lower() == "x",
                        text=m_todo.group(4).strip(),
                    )
                )

    return ParsedSpec(
        title=title or fallback_title or "Untitled Spec",
        frontmatter=frontmatter,
        inferred_status=inferred_status,
        doc_date=doc_date,
        phases=phases,
    )


def parse_spec_file(path: str | Path) -> ParsedSpec:
    p = Path(path)
    return parse_spec_text(p.read_text(encoding="utf-8"), fallback_title=p.stem)


def update_todo_in_file(
    path: str | Path,
    phase_id: str,
    todo_index: int,
    checked: bool,
) -> tuple[TodoItem, PhaseInfo, bool]:
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    trailing_newline = raw.endswith("\n")
    lines = raw.splitlines()

    parsed = parse_spec_text(raw, fallback_title=p.stem)
    target_phase_id = phase_id.strip().upper()
    target_phase = next((ph for ph in parsed.phases if ph.id == target_phase_id), None)
    if target_phase is None:
        raise ValueError(f"Phase '{phase_id}' not found in {p.name}")

    if todo_index < 1 or todo_index > len(target_phase.todos):
        raise ValueError(
            f"TODO index {todo_index} out of range for phase {target_phase_id} "
            f"(1..{len(target_phase.todos)})"
        )

    was_completed = target_phase.completed
    target_todo = target_phase.todos[todo_index - 1]
    line_idx = target_todo.line_no - 1
    orig_line = lines[line_idx]
    m = TODO_LINE_RE.match(orig_line)
    if not m:
        raise ValueError(f"Line {target_todo.line_no} is no longer a TODO line")

    mark = "x" if checked else " "
    new_line = f"{m.group(1)}{mark}{m.group(3)}{m.group(4)}"
    if new_line != orig_line:
        lines[line_idx] = new_line
        p.write_text(
            newline.join(lines) + (newline if trailing_newline else ""),
            encoding="utf-8",
        )

    reparsed = parse_spec_file(p)
    updated_phase = next(ph for ph in reparsed.phases if ph.id == target_phase_id)
    updated_todo = updated_phase.todos[todo_index - 1]
    just_completed = (not was_completed) and updated_phase.completed
    return updated_todo, updated_phase, just_completed


def normalize_archived_spec_header(
    path: str | Path,
    *,
    code: str,
    project_name: str,
    project_root: str,
    date_str: str,
    from_draft: bool = False,
) -> None:
    """Normalize an archived Spec's top metadata blockquote so it is self-contained and consistent.

    Ensures the top metadata block under H1 contains:
      > 编号：SPEC-NNN
      > 状态：已归档（archived） · 归档于 YYYY-MM-DD
      > 项目：<project_name> (`<project_root>`)
    When `from_draft=True`, marks status as `已归档（archived · 草稿直接归档）`,
    appends `> 归档来源：草稿直接归档（未定稿，不参与搜索检索）`, and leaves `- [ ]`
    checkboxes untouched. Preserves any extra metadata lines (e.g. external ticket IDs).
    """
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    trailing_newline = raw.endswith("\n")
    lines = raw.splitlines()

    h1_idx = 0
    for idx, line in enumerate(lines[:20]):
        if H1_RE.match(line):
            h1_idx = idx
            break

    # Collect existing blockquote block immediately following H1
    i = h1_idx + 1
    while i < len(lines) and lines[i].strip() == "":
        i += 1

    extra_meta: list[str] = []
    while i < len(lines) and lines[i].startswith(">"):
        ln = lines[i]
        is_managed = (
            STATUS_QUOTE_RE.match(ln)
            or re.match(r"^>\s*编号\s*[:：]", ln)
            or re.match(r"^>\s*项目\s*[:：]", ln)
            or re.match(r"^>\s*归档来源\s*[:：]", ln)
        )
        if not is_managed:
            extra_meta.append(ln)
        i += 1
    meta_end = i

    root_part = f" (`{project_root}`)" if project_root else ""
    status_line = (
        f"> 状态：已归档（archived · 草稿直接归档） · 归档于 {date_str}"
        if from_draft
        else f"> 状态：已归档（archived） · 归档于 {date_str}"
    )
    new_meta = [
        f"> 编号：{code}",
        status_line,
        f"> 项目：{project_name}{root_part}",
    ]
    if from_draft:
        new_meta.append("> 归档来源：草稿直接归档（未定稿，不参与搜索检索）")
    new_meta.extend(extra_meta)

    before = lines[: h1_idx + 1]
    after = lines[meta_end:]
    while after and after[0].strip() == "":
        after.pop(0)

    # Mark remaining `- [ ]` checkboxes as `- [x]` for normal archived specs;
    # keep checkboxes untouched when archived directly from draft.
    if from_draft:
        cleaned_after = list(after)
    else:
        in_fence = False
        cleaned_after = []
        for ln in after:
            if CODE_FENCE_RE.match(ln):
                in_fence = not in_fence
                cleaned_after.append(ln)
                continue
            if not in_fence:
                m_todo = TODO_LINE_RE.match(ln)
                if m_todo and m_todo.group(2) == " ":
                    ln = f"{m_todo.group(1)}x{m_todo.group(3)}{m_todo.group(4)}"
            cleaned_after.append(ln)

    out_lines = [*before, "", *new_meta, "", *cleaned_after]
    p.write_text(
        newline.join(out_lines) + (newline if trailing_newline else ""),
        encoding="utf-8",
    )


def update_status_in_file(path: str | Path, status: str, date_str: str) -> None:
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    trailing_newline = raw.endswith("\n")
    lines = raw.splitlines()
    label = STATUS_DISPLAY_LABELS.get(status, status)
    status_line = f"> 状态：{label} · 更新于 {date_str}"

    updated = False
    for idx in range(min(len(lines), 30)):
        if STATUS_QUOTE_RE.match(lines[idx]):
            lines[idx] = status_line
            updated = True
            break

    if not updated:
        insert_at = 0
        for idx, line in enumerate(lines[:20]):
            if H1_RE.match(line):
                insert_at = idx + 1
                break
        lines.insert(insert_at, "")
        lines.insert(insert_at + 1, status_line)

    p.write_text(
        newline.join(lines) + (newline if trailing_newline else ""),
        encoding="utf-8",
    )


def update_project_in_file(
    path: str | Path,
    project_name: str,
    project_root: str = "",
) -> None:
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    trailing_newline = raw.endswith("\n")
    lines = raw.splitlines()
    root_part = f" (`{project_root}`)" if project_root else ""
    project_line = f"> 项目：{project_name}{root_part}"

    project_re = re.compile(r"^>\s*项目\s*[:：]")
    updated = False
    for idx in range(min(len(lines), 30)):
        if project_re.match(lines[idx]):
            lines[idx] = project_line
            updated = True
            break

    if not updated:
        insert_at = None
        for idx in range(min(len(lines), 30)):
            if STATUS_QUOTE_RE.match(lines[idx]):
                insert_at = idx + 1
                break
        if insert_at is None:
            for idx, line in enumerate(lines[:20]):
                if H1_RE.match(line):
                    insert_at = idx + 1
                    lines.insert(insert_at, "")
                    insert_at += 1
                    break
        if insert_at is None:
            insert_at = 0
        lines.insert(insert_at, project_line)

    p.write_text(
        newline.join(lines) + (newline if trailing_newline else ""),
        encoding="utf-8",
    )
