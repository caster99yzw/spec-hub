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
    facets: dict[str, Any] = field(default_factory=dict)

    def phases_as_dicts(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.phases]


_GOAL_HEADING_KEYWORDS = (
    "目标",
    "背景",
    "触发场景",
    "场景",
    "问题",
    "摘要",
    "概述",
    "goal",
    "background",
    "summary",
    "context",
)
_BOUNDARY_HEADING_KEYWORDS = (
    "边界",
    "契约",
    "范围",
    "非目标",
    "红线",
    "约束",
    "教训",
    "踩坑",
    "禁区",
    "取舍",
    "boundary",
    "scope",
    "constraint",
    "lesson",
    "redline",
)
_PATHS_HEADING_KEYWORDS = (
    "实现目录结构",
    "目录结构",
    "涉及路径",
    "涉及文件",
    "受影响文件",
    "改动文件",
    "目录与文件",
    "touched",
    "files",
    "directory",
)
_TREE_GLYPHS_RE = re.compile(r"^[\s│├└─|+\-*]+")
_BACKTICK_PATH_RE = re.compile(r"`([^`\r\n]+)`")
_PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.*-]+(?:\.[A-Za-z0-9_]+)?|[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|css|html|md|json|yaml|yml|toml|cpp|hpp|h|c|cs|go|rs|sh|ps1|bat|sql)"
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def _clean_markdown_text(raw: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", raw)
    text = text.replace("**", "").replace("__", "").replace("`", "")
    lines: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith(">") or s.startswith("```"):
            continue
        if s.startswith("|") and set(s.replace("|", "").replace("-", "").replace(":", "").strip()) == set():
            continue
        s = re.sub(r"^[-*+]\s+", "", s)
        s = re.sub(r"^\d+\.\s+", "", s)
        if s:
            lines.append(s)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _truncate_summary(text: str, max_chars: int = 240) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _extract_paths_from_tree(section_lines: list[str]) -> list[str]:
    """Parse indented ASCII tree blocks (like `## 实现目录结构`) and inline path mentions."""
    paths: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        norm = p.strip().replace("\\", "/").strip("/")
        if not norm or len(norm) > 160 or " " in norm:
            return
        if norm.startswith(("http://", "https://", "file://")):
            return
        if norm not in seen:
            seen.add(norm)
            paths.append(norm)

    # Stack of (indent_level, dir_name) for tree parsing
    dir_stack: list[tuple[int, str]] = []
    for raw_line in section_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("```"):
            dir_stack.clear()
            continue

        # Inline backtick or path tokens on prose/bullet lines
        if stripped.startswith(("-", "*", "+")) and not any(ch in raw_line for ch in ("├", "└", "│")):
            for m in _BACKTICK_PATH_RE.finditer(raw_line):
                cand = m.group(1).strip()
                if "/" in cand or "." in cand:
                    _add(cand)
            for m in _PATH_TOKEN_RE.finditer(raw_line):
                _add(m.group(0))
            continue

        # Tree-style line: e.g. `├── specs/` or `│   └── document.py  # comment`
        no_comment = raw_line.split("#", 1)[0].rstrip()
        if not no_comment.strip():
            continue
        m_glyph = _TREE_GLYPHS_RE.match(no_comment)
        prefix_len = len(m_glyph.group(0)) if m_glyph else (len(no_comment) - len(no_comment.lstrip()))
        token = no_comment[prefix_len:].strip()
        if not token:
            continue
        # Strip trailing annotation separated by whitespace or Chinese punctuation
        token = re.split(r"[\s（(—–:]", token, maxsplit=1)[0].strip("`")
        if not token:
            continue

        is_dir = token.endswith("/")
        clean_tok = token.rstrip("/")
        if not re.match(r"^[A-Za-z0-9_.\-/@]+$", clean_tok):
            continue

        while dir_stack and dir_stack[-1][0] >= prefix_len:
            dir_stack.pop()

        full_path = "/".join([*(d for _, d in dir_stack), clean_tok])
        if is_dir:
            dir_stack.append((prefix_len, clean_tok))
            # Only record top-level or nested dir if it's a concrete path
            if "/" in full_path:
                _add(full_path)
        else:
            if "/" in full_path or "." in clean_tok:
                _add(full_path)

    return paths[:40]


def extract_semantic_facets(text: str) -> dict[str, Any]:
    """Extract compact high-signal semantic facets from a Spec or LESSON Markdown document."""
    lines = text.splitlines()
    _, start_idx = _parse_yaml_frontmatter(lines)

    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_lines: list[str] = []
    in_fence = False

    for line in lines[start_idx:]:
        if CODE_FENCE_RE.match(line):
            in_fence = not in_fence
            current_lines.append(line)
            continue
        if not in_fence:
            m_h2 = SECTION_H2_RE.match(line)
            if m_h2:
                if current_heading or current_lines:
                    sections.append((current_heading, current_lines))
                current_heading = m_h2.group(1).strip()
                current_lines = []
                continue
        current_lines.append(line)
    if current_heading or current_lines:
        sections.append((current_heading, current_lines))

    goal_parts: list[str] = []
    boundary_parts: list[str] = []
    touched_paths: list[str] = []
    seen_paths: set[str] = set()

    def _merge_paths(items: list[str]) -> None:
        for p in items:
            if p not in seen_paths and len(touched_paths) < 40:
                seen_paths.add(p)
                touched_paths.append(p)

    for heading, sec_lines in sections:
        if not heading:
            continue
        h_low = heading.lower()
        body_text = _clean_markdown_text("\n".join(sec_lines))

        if any(k in h_low for k in _PATHS_HEADING_KEYWORDS):
            _merge_paths(_extract_paths_from_tree(sec_lines))
            continue

        if any(k in h_low for k in _GOAL_HEADING_KEYWORDS):
            if body_text:
                goal_parts.append(body_text)

        if any(k in h_low for k in _BOUNDARY_HEADING_KEYWORDS):
            if body_text:
                boundary_parts.append(body_text)

    # Fallback: if no dedicated path section was found, scan backticked paths across the document
    if not touched_paths:
        in_fence = False
        for line in lines[start_idx:]:
            if CODE_FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in _BACKTICK_PATH_RE.finditer(line):
                cand = m.group(1).strip().replace("\\", "/")
                if "/" in cand and " " not in cand and not cand.startswith(("http://", "https://")):
                    _merge_paths([cand.strip("/")])
            if len(touched_paths) >= 20:
                break

    # Fallback goal_summary: first non-empty body paragraph if no goal/background heading matched
    if not goal_parts:
        for heading, sec_lines in sections:
            cleaned = _clean_markdown_text("\n".join(sec_lines))
            if cleaned:
                goal_parts.append(cleaned)
                break

    return {
        "goal_summary": _truncate_summary(" ".join(goal_parts), 260) if goal_parts else "",
        "boundary_summary": _truncate_summary(" ".join(boundary_parts), 260) if boundary_parts else "",
        "touched_paths": touched_paths,
    }


def default_lesson_template(
    *,
    code: str,
    title: str,
    project_name: str,
    project_root: str = "",
    date_str: str,
    status: str = "saved",
    category: str = "",
    source_spec_code: str = "",
    source_spec_slug: str = "",
    source_session_id: str = "",
    trigger_scene: str = "",
    redlines: str = "",
    pitfalls: str = "",
    touched_paths: list[str] | None = None,
) -> str:
    """Standard Markdown format for an independent LESSON-NNN asset."""
    root_part = f" (`{project_root}`)" if project_root else ""
    status_label = {
        "draft": "提炼中（draft）",
        "saved": "已保存（saved）",
        "in_progress": "提炼中（in_progress）",
        "done": "已完成（done）",
        "archived": "已归档（archived）",
    }.get(status, f"已保存（{status}）")
    meta_lines = [
        f"> 编号：{code}",
        f"> 状态：{status_label} · 创建于 {date_str}",
        f"> 项目：{project_name}{root_part}",
    ]
    if category:
        meta_lines.append(f"> 分类：{category}")
    if source_spec_code or source_spec_slug:
        spec_ref = (
            f"{source_spec_code} (`{source_spec_slug}`)"
            if source_spec_code and source_spec_slug
            else (source_spec_code or f"`{source_spec_slug}`")
        )
        meta_lines.append(f"> 来源 Spec：{spec_ref}")
    if source_session_id:
        meta_lines.append(f"> 来源会话：`{source_session_id}`")

    paths_block = (
        "\n".join(f"- `{p}`" for p in touched_paths)
        if touched_paths
        else "- （无特定路径限制）"
    )
    return (
        f"# {title}\n\n"
        + "\n".join(meta_lines)
        + "\n\n"
        "## 触发场景\n"
        f"{(trigger_scene or '').strip() or '（待补充）'}\n\n"
        "## 红线与约束\n"
        f"{(redlines or '').strip() or '（待补充）'}\n\n"
        "## 踩坑与教训\n"
        f"{(pitfalls or '').strip() or '（待补充）'}\n\n"
        "## 涉及路径\n"
        f"{paths_block}\n"
    )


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
        "## 目标\n"
        "<3~5 句话说清：解决什么问题、做成什么样、核心原则是什么>\n\n"
        "## 边界与契约\n"
        "- **包含**：<核心范围>\n"
        "- **不包含**：<明确不做的事，防加戏>\n"
        "- **废弃与清理**：<重构/迁移时必须删掉的旧代码、旧入口、不留兼容层；无则省略>\n"
        "- **关键产物 / 接口**：<只写对外契约与唯一落盘路径；无则省略>\n\n"
        "## 核心概念\n"
        "| 概念 | 定义与职责 | 与其他概念的关系 |\n"
        "|---|---|---|\n"
        "| <名称> | <定义与边界> | <关系> |\n\n"
        "## 方案概览\n"
        "<高层架构、数据流或关键取舍；细节留待施工与 Review 补充>\n\n"
        "## 实现目录结构\n"
        "<项目相对路径树，标明复用 / 修改 / 计划新增 / 计划删除及模块职责>\n\n"
        "## 阶段计划\n\n"
        "### P1：<阶段名称>\n"
        "- [ ] <具体动作>\n"
        "- **验证**：<如何验证通过（对应 verify / 测试 / 人工检查点）>\n\n"
        "## 待澄清 / 变更记录\n"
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
        facets=extract_semantic_facets(text),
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
