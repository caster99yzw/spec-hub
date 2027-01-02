# Spec Hub 人设、三域审查与经验回流

适用于偏好覆盖、审查调度、Lesson 或跨域衔接。共用轮次逻辑选三域及回放，影响衔接再加 ui。比对 workflow 事件、终端注入次数、目录与页面。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## 长期偏好

- `verify/e2e/test_reviewer_e2e.py::test_batch_decisions` 在 Reviewer 混选全局与项目建议，调整措辞及反例，折叠取消一项。核对冲突建议不能批选、冲突批次整体回滚、重开后只有选中项生效。检查 batch-selection.png 和两个项目的 CLI 输出。
- `verify/e2e/test_workflow_spec_e2e.py::test_missing_recovery_case_recheck` 在另一个项目提交故意缺一项的草稿。离线审查替身逐行比对 discussion.jsonl 中的五个已确认场景与实际文件。检查 chain.jsonl 的首轮遗漏、复审待办、图纸变化和第二轮空缺失清单。会前摘要不改正文、不新增偏好、不重启审查。该用例验证流程及材料送达，不评价自然语言理解能力。

- `verify/e2e/test_reviewer_e2e.py::test_preference_scope_and_overlays` 保留首条摘要，仅调整项目偏好后文。核对当前项目 context 版本变化，其他项目输出不变。
- `verify/e2e/test_reviewer_e2e.py::test_preference_decisions` 用两项目验证去重、暂缓重开、编辑、拒绝、缩小范围和撤销。隔离第二个页面检查版本冲突与数据库忙，核对失败前后的有效内容和重试。核对刷新后的偏好原文，修改反例并验证跨项目只传修订版。探针检查新会话、草稿侧聊、语义增强及下一条 Claude 提交钩子。
- `verify/e2e/test_ui_e2e.py::test_draft_to_catalog` 保留一项建议，核对归档和提炼继续进行。
- `verify/e2e/test_agents_e2e.py::test_agent_settings_and_codex_terminal` 用本地响应服务观察原生 Codex 终端请求，核对修订前和恢复后的版本。探针与本地响应只能验证传递。
- 长期偏好按项目、阶段和会话核对实际送达的内容及工作流状态。使用隔离数据与本地响应，不安排账号认证、在线模型对照或跨 Agent 实测。

## 交付决策与阶段授权

单独执行以下节点。核对关闭、等待、确认各自的工作流记录，检查归档后未验项仍可回看。阶段安排用例核对撤回与重新安排，默认路径核对通过后等待手动启动。

```powershell
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_delivery_decision_and_archive verify/e2e/test_ui_e2e.py -v
```

## reviewer

```powershell
# B09 人设资产与即时刷新
python -m pytest verify/e2e/test_reviewer_e2e.py::test_reviewer_assets_and_live_refresh -v -ra
# B09 偏好作用域和覆盖顺序
python -m pytest verify/e2e/test_reviewer_e2e.py::test_preference_scope_and_overlays -v -ra
```

## workflow_spec

```powershell
# B10 草稿审查、升级与恢复
python -m pytest verify/e2e/test_workflow_spec_e2e.py::test_spec_workflow_e2e_no_premature_review_escalation_rearm_and_pass -v -ra
# B10 页面轮次上限
python -m pytest verify/e2e/test_workflow_spec_e2e.py::test_draft_review_budget_ui -v -ra
```

## workflow_coding

```powershell
# B11 L2 拦截、重新派发及阶段推进
python -m pytest verify/e2e/test_workflow_coding_e2e.py::test_coding_workflow_e2e_l2_gate_rearm_and_auto_advance_phases -v -ra
```

### 变化范围与审查预算

运行 `python -m pytest verify/e2e/test_workflow_coding_e2e.py::test_review_changes_outside_previous_findings -v -ra`，核对首次整改、未列入问题的新增文件、删除和重命名、中央草稿、偏好变化。B10、B22 的两轮用例同时记录草稿和会话外变化，模板仍要求通读时保留完整读取。检查输出目录中的 `chain.jsonl`、`cli.jsonl` 和轮次记录。用受控回合核对审查范围、派发次数和执行结果。

## workflow_replay

```powershell
# B11 新建、恢复、活动主会话派发，检查重启前后实际输入与重复请求
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_saved_phase_dispatch_once -v -ra
# B12 首次读取前改文件、遗漏审查命令、追加只读复核与整改分流
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_early_edit_and_read_only_recheck -v -ra
# B12 保存后明确交付、暂停与追问、同时间戳修改、重启后按原轮次恢复和误判通过拦截
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_pause_review_restart_and_user_edit -v -ra
# B12 上下文丢失需完整复读，保留原轮次
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_new_session_preserves_budget_but_requires_full_read -v -ra
# B12 重启及重复 Stop 不重复推进
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_restart_and_duplicate_stop -v -ra
# 分别覆盖直接回复和工具返回后回复，转录落盘前后重复 Stop 只推进一次，下一回合相同回复仍能推进
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_stop_replay_after_transcript_flush -v -ra
```

## workflow_lesson

```powershell
# B22 自检保存与空内容丢弃
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_lesson_workflow_e2e_self_check_promote_and_discard_empty -v -ra
# B22 分组与晋升界面
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_lesson_groups_and_promotion_ui -v -ra
# B21 工作台重启后先完成或仅归档，两个来源合并为一个可见提炼会话
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_visible_distill_first_request_after_restart -v -ra
# B21 来源缺失、手动重试与暂停重启
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_missing_source_retry_and_pause -v -ra
# B21 命令行离线提炼结果
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_offline_distill_outcomes -v -ra
```

## 历史改动漏记回放

从起草时前 159 条工作流结束记录中，按回合标识对照本地事件。筛选工作流标为未修改、实际出现成功 FileChange 的 12 个回合。原始记录仅在本地内存中回放。仓库中的 `tests/fixtures/missed_turns.json` 保留每个回合的 event_msg 顺序、事件种类、条目类型和执行状态，省略消息正文、路径、标识和工具参数。

```powershell
python -m pytest tests/test_agents.py::TestAgentSessions::test_completed_file_changes_cannot_self_pass -v -ra
```

核对 748 条事件中共 30 次成功文件修改，12 个回合均识别为有修改。模拟返回通过时，11 个正常结束的回合应进入复审，第 2 个回合应保持中断。失败的文件修改不能单独算作成功修改。

## ui

```powershell
# B11–B12 阶段派发、升级与回放无脚本错误
python -m pytest verify/e2e/test_ui_e2e.py::test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors -v -ra
# B22 草稿到目录回流
python -m pytest verify/e2e/test_ui_e2e.py::test_draft_to_catalog -v -ra
```

核对 partial-draft.png 和 save-failed.png。只读草稿应仅在定稿请求产生一次预期的 HTTP 409，正文逐字节不变，解除只读后沿用原会话。核对仅归档取消时没有创建任务，确认后重开能看到原验收记录，CLI 与工作台读取同一份归档正文。

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
