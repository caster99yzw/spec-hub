# Spec Hub Workbench 全链路 E2E 验证

## 适用场景与前置条件
- 适用于每次改动 Spec Hub 后端会话模型、REST API 或 Workbench 前端（多页签终端、`+ 验证` 弹窗、侧栏聚合状态灯）后的端到端回归验收。
- 前置环境：Python 3.11+、`pytest`、`httpx`、`playwright`（支持默认 Chromium 或本机已安装的 Edge / Chrome）。
- 所有临时数据、服务日志与截图均严格写入 `$SPECHUB_VERIFY_OUTPUT_DIR`（未设置时自动落盘到 `outputs/verify/<timestamp>-workbench-e2e/`），绝不读写仓库真实 `data/` 目录。

## 执行步骤与命令
1. **核验快测隔离性**（确认日常 `pytest` 仅运行 `tests/`，不触发 `verify/e2e/`）：
   ```bash
   pytest -q
   ```
2. **运行真实浏览器 + 真实 ConPTY 全链路 E2E**：
   ```bash
   pytest verify/e2e/ -v
   ```
3. **核查产物与截图**：
   - 检查 `$SPECHUB_VERIFY_OUTPUT_DIR/server.log`（或本次 `outputs/verify/.../server.log`）中是否存在未捕获异常（Traceback / 500 错误）。
   - 使用 Read 抽查 `$SPECHUB_VERIFY_OUTPUT_DIR/screenshots/` 下的关键截图（`01-verify-modal.png`、`02-multi-tabs.png`、`03-waiting-badge.png`、`04-after-close.png`），确认多页签栏、`+ 验证` 弹窗与状态灯排版清晰无错位。

## 判定要点
- `pytest -q` 全绿且不包含 `verify/e2e/` 用例。
- `pytest verify/e2e/ -v` 全绿：
  - 真实浏览器零 `console.error`、零 `pageerror`；
  - `+ 验证` 弹窗多选项目与 verify、并行启动多个 Tab、零清屏切换、后台 Verify Tab `waiting` 状态灯同步聚合到侧栏卡片、点 `×` 销毁并回切 `开发` Tab 均通过；
  - 真实 ConPTY 多会话 Hook 状态机、`/clear` 不误判退出、Verify 会话不覆盖主 `claude_session_id`、`terminal.log` 落盘、`Stop` Hook 缺失 `report.md` 限次拦截与停服零残留进程均通过。
- 截图视觉排版正常，无遮挡、溢出或异常报错提示。

## 产物与结论报告要求
- 如通过 `spechub verify` 或 Workbench `+ 验证` 启动，请将完整结论报告写入 `$SPECHUB_VERIFY_OUTPUT_DIR/report.md`（否则写入本次 `outputs/verify/.../report.md`），并在终端输出精炼结论（总体 Pass/Fail、测试结果计数、截图核查要点与产物路径）。
- 禁止自动执行 `git commit` 或 `git push`。
