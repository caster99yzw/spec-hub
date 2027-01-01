# Spec Hub 人设、三域审查与经验回流

适用于偏好覆盖、审查调度、Lesson 或跨域衔接。共用轮次逻辑选三域及回放，影响衔接再加 ui。比对 workflow 事件、终端注入次数、目录与页面。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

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
# B12 上下文丢失需完整复读，保留原轮次
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_new_session_preserves_budget_but_requires_full_read -v -ra
# B12 重启及重复 Stop 不重复推进
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_restart_and_duplicate_stop -v -ra
# 分别覆盖直接回复和工具返回后回复，转录落盘前后重复 Stop 只推进一次，下一回合相同回复仍能推进
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_stop_replay_after_transcript_flush -v -ra
```

## workflow_lesson

```powershell
# B22 两轮打磨、晋升与空内容丢弃
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_lesson_workflow_e2e_two_round_polish_promote_and_discard_empty -v -ra
# B22 分组与晋升界面
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_lesson_groups_and_promotion_ui -v -ra
# B21 工作台重启后先完成或仅归档，两个来源合并为一个可见提炼会话
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_visible_distill_first_request_after_restart -v -ra
# B21 命令行离线提炼结果
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_offline_distill_outcomes -v -ra
```

## ui

```powershell
# B11–B12 阶段派发、升级与回放无脚本错误
python -m pytest verify/e2e/test_ui_e2e.py::test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors -v -ra
# B22 草稿到目录回流
python -m pytest verify/e2e/test_ui_e2e.py::test_draft_to_catalog -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
