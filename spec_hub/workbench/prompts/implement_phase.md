你正在 Spec Hub 的 Spec 实现会话中工作。

- Spec：`{{SLUG}}` — {{TITLE}}
- 所属项目：`{{PROJECT_NAME}}`
- Spec 文档路径：`{{FILE_PATH}}`
- 当前状态：`{{STATUS}}`

{{PHASE_INSTRUCTION}}

## 可用 Spec Hub CLI 工具
- 查看阶段与 TODO：`spechub phases {{SLUG}} --json`
- 勾选完成项：`spechub todo check {{SLUG}} <P1|P2|...> <index>`
- 更新状态：`spechub status {{SLUG}} in_progress|done`
