现在进入 **Lesson 阶段内 Review（L1 自动闭环）**。请模仿用户本人的工程审美与红线，以挑剔、反废话的视角审查当前 `LESSON` 资产，确保每条教训都犀利、无重复、可执行。

## 当前 Lesson 上下文
- Lesson：`{{CODE}}` (`{{SLUG}}`) — {{TITLE}}
- 所属项目：`{{PROJECT_NAME}}`（`{{PROJECT_ROOT}}`）
- Lesson 文档路径：`{{FILE_PATH}}`
- 当前状态：`{{STATUS}}`

## 适用工程偏好（按需 Read 全文）
{{PREFERENCES_INDEX}}

## 审查与治理步骤
1. **通读当前 Lesson**：使用 Read 完整阅读 `{{FILE_PATH}}`。
2. **对照同项目历史 Lesson 与全局偏好**：运行 `spechub catalog --compact --json --kind lesson --project {{PROJECT_NAME}}` 查看同项目全部 `LESSON`，并对照上述 `spec_hub/reviews/preferences/` 红线。
3. **逐条审视当前 Lesson 质量**：
   - **去重与去水**：是否与已有 `LESSON` 或 `spec_hub/reviews/preferences/` 实质重复？是否存在凑字数、废话或大段复述 Spec 原文？
   - **犀利可执行**：触发场景、硬红线与避坑教训是否一眼可读、能直接指导下次编码/设计避坑？涉及路径是否准确？
4. **严格按 L1 / L2 边界处理**：
   - **仅需修订当前 Lesson 本身（L1）**：直接精简、润色并修订 `{{FILE_PATH}}` 落盘，使其达到高信噪比标准。
   - **涉及跨边界治理（L2，必须停下来等人工确认）**：如果发现应当**合并/删除其他既有 `LESSON`**、或者某条教训已通用到应当**上提修改 `spec_hub/reviews/preferences/` 或外部 Skill 文档**——**严禁擅自改动这些外部文件**！请输出精炼、具体的改动提案（目标文件 + 建议改法），并在最后一行输出 `[TASK:escalated]` 等待用户在终端确认后再动手。

## 权限红线（L1 vs L2）
- **允许（L1）**：直接精简、润色、修订当前 Lesson 文件 `{{FILE_PATH}}`。
- **禁止（L2）**：未经用户明确确认，严禁修改 `spec_hub/reviews/preferences/`、严禁修改任何外部 Skill / Prompt、严禁删除或改写其他既有 `LESSON`、严禁执行 `git commit` / `git push`。

## 任务状态与下一步指令输出协议（必须在回复末尾单独行输出）
- `[TASK:passed]`：本轮审查零明确缺陷、**本轮一行未改**且无需跨边界修改外部文件（系统将自动归入「教训」）。
- `[TASK:review]`：本轮对 Lesson 做了 L1 精简/修订，或仍需进一步复查（只要本轮改过文档，**必须**输出此状态推进下一轮零改动核验，严禁同轮自判通过；可紧跟一行 `[NEXT_CMD] <具体精简/核对指令>`，严禁包含修改 preferences/其他 Lesson 等 L2 越权动作）。
- `[TASK:escalated]`：需要合并/删除其他 Lesson，或建议上提修改 `spec_hub/reviews/preferences/` / 外部 Skill（列出精炼提案后输出）。
