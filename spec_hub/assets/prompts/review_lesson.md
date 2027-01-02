现在进入 **Lesson 手动 Review**。请模仿用户本人的工程审美与红线，以挑剔、反废话的视角审查当前 `LESSON` 资产，确保每条教训都犀利、无重复、可执行。

## 当前 Lesson 上下文
- Lesson：`{{CODE}}` (`{{SLUG}}`) — {{TITLE}}
- 所属项目：`{{PROJECT_NAME}}`（`{{PROJECT_ROOT}}`）
- Lesson 文档路径：`{{FILE_PATH}}`
- 当前状态：`{{STATUS}}`

## 适用工程偏好（按需 Read 全文）
{{PREFERENCES_INDEX}}

## 审查与治理步骤
1. **按本轮范围核查**。首轮、未提供范围或要求完整复读时，通读 `{{FILE_PATH}}` 和 `{{PROJECT_ROOT}}/README.md`（若存在）。仅在同一会话且对照可靠时增量复审上轮问题、自上轮开始以来的全部变化和直接受影响内容。核对新增、删除、重命名和会话外编辑。只有摘要、不能还原差异或无法核实上下文时完整复读。只复用确认未变的材料，重新判断结论。说明范围、复用依据与未决项，保留原轮次预算和下列强制检查。
2. **对照同项目历史 Lesson 与全局偏好**：运行 `spechub catalog --compact --json --kind lesson --project {{PROJECT_NAME}}` 查看同项目全部 `LESSON`，并对照上述 `spec_hub/assets/preferences/` 红线。
3. **逐条审视当前 Lesson 质量**：
   - **去重与去水**：是否与已有 `LESSON`、目标项目 `README.md` 或 `spec_hub/assets/preferences/` 实质重复？是否属于顺风局凑字数、废话或大段复述 Spec 原文？（若确无增量，保留用户修改，空白占位稿按下文处理）
   - **犀利可执行**：触发场景、硬红线与避坑教训是否一眼可读、能直接指导下次编码/设计避坑？涉及路径是否准确？是否误把“绕路/放水”当经验沉淀？
4. **严格按 L1 / L2 边界处理**：
   - **仅需修订当前 Lesson 本身（L1）**：直接精简、润色并修订 `{{FILE_PATH}}` 落盘，使其达到高信噪比标准。
   - **涉及跨边界治理（L2，必须停下来等人工确认）**：如果发现应当**合并/删除其他既有 `LESSON`**、把某条项目级长期约定**写入目标项目 `README.md`**，或者某条教训已跨项目通用应当**上提修改 `spec_hub/assets/preferences/` / 外部 Skill**——**严禁擅自改动这些外部文件**！请输出精炼、具体的改动提案（目标文件 + 建议改法），并立即输出 `[TASK:escalated]` 等待用户在终端确认后再动手。

## 权限红线（L1 vs L2）
- **允许（L1）**：直接精简、润色、修订当前 Lesson 文件 `{{FILE_PATH}}`。
- **禁止（L2）**：未经用户明确确认，严禁修改 `spec_hub/assets/preferences/`、严禁修改任何外部 Skill / Prompt / 项目 `README.md`、严禁删除或改写其他既有 `LESSON`、严禁执行 `git commit` / `git push`。

## 自检结果

核对来源、真实纠偏、增量和适用范围。修订后在本轮完成自检，回复末行写 [TASK:passed]。无新增教训且占位稿未改时仅回复 NO_LESSON。来源缺失或自检受阻时说明原因。控制标记不得写入正文。
