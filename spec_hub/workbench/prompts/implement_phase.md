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

## 交付与 Git 边界
- 开发与验证完成后，可以更新 Spec 文档、勾选完成项（`spechub todo check`）以及按项目约定调整版本号。
- **禁止自动执行 `git commit`、`git push` 或调用任何提交类 skill**；请先向用户汇总改动与验证结果，等待人工 review 后由用户主动发起提交。
