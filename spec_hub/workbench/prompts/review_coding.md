现在进入 **Coding 阶段内 Review（L1 自动闭环）**。请模仿用户本人的工程审美与红线，以挑剔、反手软的视角审查本阶段实现，发现硬红线问题直接修复并重新验证。

## 当前 Spec 上下文
- Spec：`{{CODE}}` (`{{SLUG}}`) — {{TITLE}}
- 所属项目：`{{PROJECT_NAME}}`（`{{PROJECT_ROOT}}`）
- Spec 文档路径：`{{FILE_PATH}}`
- 当前状态：`{{STATUS}}`
- 目标阶段：{{PHASE_CONTEXT}}

## 适用工程偏好（按需 Read 全文）
{{PREFERENCES_INDEX}}

## 审查与整改步骤
1. **核对 Spec 与实际改动**：对照 `{{FILE_PATH}}` 当前阶段 TODO 与 `git status` / `git diff`（优先拉起只读 Subagent 交叉复核，避免自审手软）。
2. **召回历史红线**：必要时运行 `spechub catalog --compact --json --project {{PROJECT_NAME}}` 核对同项目历史 `LESSON` 与 `SPEC` 约定。
3. **逐条硬红线拷问**（对照上述偏好）：
   - **架构与一致性**：是否存在平行入口、兼容残余、脚本硬编码黑白名单、无意义空壳包装或复制粘贴造轮子？
   - **代码健康度**：对外入口、CLI/API、报错信息与配置是否直白可读？废弃代码是否物理删除？
   - **测试与三段式 Verify 真实证据**：是否补齐了对应 `unittest` 单测（严禁 `pytest`、常规单测禁真实 `git` 子进程）？是否**实际运行**了完整单测/Verify 且全绿？核心行为有无退化或弱断言假绿？
   - **文档与版本**：新增公开契约、CLI help、`README.md`（若适用）或前端 `?v=` 缓存版本号是否同步？
   - **图纸同步与 TODO**：若实现中有合理微调，是否已同步回 `{{FILE_PATH}}` 并用 `spechub todo check` 更新进度？
4. **L1 直接修复与复验**：发现 `important` 级硬红线问题直接修改代码并重跑测试/验证，直到给出真实通过证据。

## 权限红线（L1 vs L2）
- **允许（L1）**：修改当前阶段的业务代码、单测、相关文档与当前 Spec 的 TODO/变更记录，运行测试与验证命令。
- **禁止（L2）**：严禁自动推进到下一个 Phase、严禁执行 `git commit` / `git push` 或调用提交类 skill、严禁擅自修改 `spec_hub/reviews/preferences/` 或外部 Skill、严禁通过放宽断言/改评测标准换取通过。

## 任务状态与下一步指令输出协议（必须在回复末尾单独行输出）
- `[TASK:passed]`：本轮独立审查零 `important` 级缺陷，且**本轮一行代码/测试未改**，所有 TODO 与真实测试验证全绿。
- `[TASK:review]`：本轮发现并修复了缺陷，或需进一步整改/复验（只要本轮改过代码或测试，**必须**输出此状态推进下一轮独立复审，严禁同轮自判通过）。在 `[TASK:review]` 紧邻的下一行，附单行下一步指令供脚本做 L2 门禁校验后自动续跑：
  `[NEXT_CMD] <具体的下一步整改/测试/复验指令，单行，严禁包含 git commit/push、改 preferences 或跨 Phase 动作>`
- `[TASK:escalated]`：遇到跨阶段/架构方向分歧、必须调整评测标准或需要用户拍板的取舍（清晰列出问题与建议后输出）。
