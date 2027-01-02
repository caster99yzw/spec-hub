# E2E 入口与验收索引

基线为 v0.8.0（a43610c）。本表用于从实际改动查到独立命令。六类入口分别维护节点命令与人工步骤。原节点只证明已列出的部分断言。未实现、未执行及依赖受阻均不计通过。

## 全量验收与证据

在仓根启用 dev 环境。先运行 `spechub verify list --project spec-hub --json`，对照 README 中的六个直属入口。逐项核对文件、函数以及收集到的所有参数。默认输出到 `outputs/verify/<8位随机标识>/`。指定 SPECHUB_VERIFY_OUTPUT_DIR 时，每次使用新的短路径，隔离偏好、Git 与 Agent 配置。本地 Agent 集成、桌面与受控夹具各自独立判定。Agent 仅验离线功能，不包含账号认证、在线模型对照或跨 Agent 实测，汇总时不为这些项目登记缺口。

```powershell
python -m pytest --collect-only -q
python -m pytest -q -rs
python -m pytest verify/e2e/ --collect-only -q
python -m pytest verify/e2e/ -v -ra --ignore=verify/e2e/test_agents_e2e.py
```

第一条只应发现 tests。核心只排除依赖本机 Codex CLI 的 agents。本次套件交付须在两个全新目录连续运行末行，再换新目录反向运行同一核心清单。对照节点集合、顺序及首次失败，保留各轮独立结果。

```powershell
$files = Get-ChildItem verify/e2e/test_*_e2e.py -Exclude test_agents_e2e.py | Sort-Object Name -Descending | Select-Object -ExpandProperty FullName
python -m pytest @files -v -ra
```

另建目录执行 `python -m pytest verify/e2e/ -v -ra`，按 [环境专项](../environment-e2e.md) 核对本地 Agent 结果并完成桌面人工步骤。工作台、终端或自动流程发布验收还须执行 README 的 CheckOnly 与[安装包页面检查](../environment-e2e.md#windows-安装包工作台)。

每次选跑或全量均在本次根 report.md 列明变更依据、编号、选项、未选原因、版本、环境、命令、退出码、耗时、通过/失败/跳过/未执行数、预期、实际与相对证据路径。按类及场景分目录，不覆盖被测 Verify 子报告。检查截图、日志、Markdown 与构建文件的内容和大小，确认进程与端口释放。正常路径不接受 console.error、pageerror、未捕获异常或意外 5xx。故障仅接受预期错误。选中项失败、跳过、漏项、零收集、受阻、残留或关键证据不足均判 Fail，停止提交和发布。未选项不计入统计。全部符合才报所选范围 Pass，重跑不能抹去首次失败。

## 按业务选跑

在仓根使用安装了 dev 依赖的虚拟环境。每次设置新的 `SPECHUB_VERIFY_OUTPUT_DIR`。表中脚本名 X 的独跑命令为 `python -m pytest verify/e2e/test_X_e2e.py -v -ra --durations=0`。一行有多个脚本时按操作分别选跑。每项保留命令、退出码、耗时、日志及对应文件或页面证据。

| 场景 | 目标 Verify 文件（verify/ 下） | CLI 入口与分支 | 独跑脚本或人工步骤 |
|---|---|---|---|
| B01 | `workbench-e2e.md` | version、--version、ui | workbench，隔离自检 isolation |
| B01、B05、B07、B08 | `workbench-e2e.md` | ui、show、agent、sessions | appearance，首绘与缓存、外观偏好、配置迟到与恢复、单文档差异、前后台终端与对比度 |
| B23 | `environment-e2e.md` | codex、claude | agents 的原生输入与审批，Claude Code 另显式运行 check_claude.py |
| B02 | `assets-e2e.md` | project add/list/remove | projects |
| B03 | `assets-e2e.md` | project import-specs、register | projects，登记期间 Hook 改写见 specs 的 test_register_after_hook_edit |
| B04 | `assets-e2e.md` | new、move、create-session 预览 | specs、agent_settings |
| B05 | `assets-e2e.md` | list、show、search、catalog | specs |
| B06 | `assets-e2e.md` | phases、todo check/uncheck、status | specs，现有 workflow_spec |
| B07 | `workbench-e2e.md` | agent、claude、codex 预览 | agent_settings，现有 agents，模型发现见 B23 |
| B08 | `workbench-e2e.md` | sessions、终端与 Hook | session、isolation |
| B09 | `workbench-e2e.md` | Chat、增强 | workbench |
| B09 | `workflow-e2e.md` | pref list/context/suggest、review prompt、人设、/api/reviewer/decisions、批量范围与冲突回滚 | reviewer |
| B10 | `workflow-e2e.md` | 起草审查、五种恢复场景漏项修订与复审 | workflow_spec、ui |
| B11 | `workflow-e2e.md` | 派发与阶段审查 | workflow_coding、ui |
| B01、B05、B08、B11 | `workbench-e2e.md` | 选阶段、派发反馈、审查定位和分屏 | phase_controls、ui，核对工作流事件、命令、焦点和请求 |
| B24 | `environment-e2e.md` | Windows 原生双主题窗口、缩放、关闭确认 | 显式运行 check_desktop_window.py，保留桌面人工验收 |
| B12 | `workflow-e2e.md` | 重启和重复事件 | workflow_replay |
| B13 | `workbench-e2e.md` | verify list、弹窗 | verify、workbench |
| B14 | `workbench-e2e.md` | verify run 预览、并行页签 | verify、session、workbench，使用本地探针启动 |
| B15 | `workbench-e2e.md` | Stop、关闭及恢复 | session、verify、isolation、workbench |
| B16 | `integration-e2e.md` | plugin install/list/test/enable/disable/scope/uninstall | plugins |
| B17 | `integration-e2e.md` | intake pull/list、托盘 | intake |
| B18 | `archive-e2e.md` | archive、仅归档与强制 | archive_local、archive |
| B19 | `archive-e2e.md` | 发布策略与引用核对 | archive |
| B20 | `archive-e2e.md` | 发布失败、停止与恢复 | archive |
| B21 | `workflow-e2e.md` | lesson distill、可见提炼 | workflow_lesson，子进程隔离见 isolation 的 test_distill_child_environment |
| B22 | `workflow-e2e.md` | lesson list/show、catalog、审查与删除 | workflow_lesson、ui |
| B23 | `environment-e2e.md` | CLI 缺失诊断、模型目录、模拟拒绝与终端恢复 | agents，使用独立配置和本地响应服务 |
| B24 | `environment-e2e.md` | desktop、install-shortcut、open-dir、open-doc | desktop 回调验证与 [B24 人工步骤](../environment-e2e.md) |

## P5 工作台刷新

[工作台定向用例](../workbench-e2e.md) 中的 refresh 覆盖 B01 缓存升级与启动断网恢复、B05 在途更新、B08 终端重连、B09 与 B14 页签启动时的正文刷新、B02 与 B17 项目及订单校准。B06 保存期间重复点击与单次写入由 specs 的 test_todo_status_and_archive 验证。测试夹具按页面入口版本导入状态和终端清理函数，仅在 Playwright 上下文中挂载诊断变量。

## P3 跨域验证

| 业务链 | 独立节点 | 核验产物 |
|---|---|---|
| 批量采用与项目隔离 | `test_reviewer_e2e.py::test_batch_decisions` | `screenshots/batch-selection.png` 及 `cli.jsonl` 中两项目的生效内容 |
| 恢复场景补齐 | `test_workflow_spec_e2e.py::test_missing_recovery_case_recheck` | `discussion.jsonl`、`chain.jsonl` 和草稿文件，核对首轮缺项及第二轮变更、复核结果 |
| 草稿到经验回查 | `test_ui_e2e.py::test_draft_to_catalog` | `chain.jsonl` 中的阶段、会话、归档路径与来源，Verify 报告及 `cli.jsonl` 的项目隔离结果 |
| 接单到归档 | `test_intake_e2e.py::test_intake_order_chain` | `observe/calls.jsonl` 中的拉单、游标和领取次数，订单与原 Spec 关联 |
| 发布与恢复 | `test_archive_e2e.py::test_publish_and_resume` | `chain.jsonl` 中的分支与标签引用、提交和归档数量，`attempts` 接收次数及 `data/build.txt` |

各链在独立输出目录记录 Hook 请求和工作流快照。受控终端在 `data/<会话 ID>.inputs` 记录实际输入。离线提炼使用同一探针，不读取真实模型账号。工作台托盘打开时读取订单列表，手动拉取由 CLI 和 HTTP 入口验证，现有 UI 没有独立拉取按钮。

开发期禁止推送 `master`。发布 E2E 在每个用例独立的临时工作仓提交，向同目录的本地裸仓 origin 真实推送。接收端 update 钩子仅允许 `refs/heads/release-test` 和 `refs/tags/v1.0.0`，与用于模拟拒收的 pre-receive 钩子分开。不得使用开发仓或外部远端。发布前置门禁可单独选 `test_archive_e2e.py::test_publication_preflight`，该节点只使用空仓。缺失归档文档的负例要求请求失败且原状态不变，若返回成功须保留失败现场。

## P2 拆分后入口

保留原 ui 节点名供原命令调用，独立运行阶段派发、审查、升级与重放。多页签与 01–04 截图移到 `test_workbench_e2e.py::test_multi_tab_verify_and_zero_js_errors`。起草、Lesson、Reviewer、接单托盘分别由 workflow_spec、workflow_lesson、reviewer、intake 独立建数。贯穿归档与提炼的完整链见上表。

agent_settings、workbench、session 与 verify 的离线启动检查由 Windows PowerShell Add-Type 在隔离目录编译 AgentProbe.cs。探针接收真实进程参数，不连接模型。Archive 只读取落库配置并核对角色解析。B08 独立运行 ConPTY，核对 shell 无绑定。异源有效会话与同源未知会话在 ASGI 层分别返回 4403、4404，websockets 同步客户端另核对本机服务两次 HTTP 403、未升级且响应体为空。Claude 探针在新建和恢复时分别核对并调用实际 Hook 脚本。B13 使用 Windows 目录联接验证真实路径去重。B13–B15 的双仓测试在父仓和未独立登记的子仓运行同名案例，核对两份独立输出、主绑定和重启后唯一恢复的子仓页签。B15 仅在停服期间从合成库移除旧版缺少的列，重启后对照 CLI 历史、关闭标记、主绑定和页签顺序。B08 和 B15 通过离线进程启动参数回显区分新建和恢复。证据目录会进入转录路径两次，Windows 下宜使用较短的绝对路径。

B07 与 B09 中启动 Reviewer 的节点使用独立 Git 工作仓内的 spec_hub 包副本。Reviewer 从导入包位置推导工作目录，单独指定数据目录无法隔离这一入口。启动会话前核对 /api/reviewer/profile 的仓根、提示目录和偏好路径，结束后核对临时 profile/.claude.json 的所有信任目录均在本用例内。该验证只使用本地探针。

## 拆分前运行基线

2026-12-31，Windows，Python 3.13.3，pytest 9.2.0，httpx 0.29.0，Playwright 1.66.1，pywinpty 3.1.2。以下均为改动夹具前的结果。运行数据仅留在本地输出根目录。沙箱拒绝回环连接（10013），首次快测和组合尝试中断，以下在允许回环连接的环境复测。

- `python -m pytest --collect-only -q` 收集 87 项，均在 tests 下。禁用 Git 全局和系统配置时，`python -m pytest -q -rs` 的 3 个发布测试失败，84 项通过（17.28s）。在隔离配置中显式指定 core.autocrlf=true 后 87 项通过（21.24s）。
- 历史基线收集 8 项，执行其中 7 项，6 通过、1 失败，退出码 1，总耗时 37.91s。独跑与组合的结果一致。组合列仅计 call，独跑列含启动清理。原后台联网用例当时未执行，现已移除。
- UI 在 Lesson 审查等待终端显示 `spechub review prompt lesson` 超时。将偏好目录改到原夹具的 data/preferences 并指定 Windows 换行设置后，组合仍超时。该配置下独跑产出 01–06 截图，最终控制台断言因 `GET /api/agents/codex/models` 返回 503 失败。保留原断言，后续拆分需单独验证终端和原生目录。

| 脚本 | 组合 call 秒 | 独跑秒 | 结果 |
|---|---:|---:|---|
| agents | 5.92 | 6.98 | 通过 |
| archive | 5.99 | 7.91 | 通过 |
| session | 0.84 | 2.12 | 通过 |
| ui | 21.02 | 23.43 | 失败 |
| workflow_coding | 0.73 | 1.97 | 通过 |
| workflow_lesson | 0.43 | 1.72 | 通过 |
| workflow_spec | 0.68 | 1.88 | 通过 |
| distill | — | — | 未执行 |

## 原始独跑节点及证据

Windows + pywinpty，浏览器节点另需 Playwright 和 Chromium、Edge 或 Chrome。session、ui、archive、三域 workflow 使用真实服务、合成 Git 工作仓与 shell。仅在允许临时仓初始化时运行。禁止指向开发仓发布。三域回合及 Hook 为合成输入。

```powershell
# 专项，先检查条件
# python -m pytest verify/e2e/test_agents_e2e.py::test_agent_settings_and_codex_terminal -v -ra --durations=0
python -m pytest verify/e2e/test_archive_e2e.py::test_archive_progress_and_stop -v -ra --durations=0
python -m pytest verify/e2e/test_session_e2e.py::test_real_conpty_multi_session_hooks_clear_and_verify_isolation -v -ra --durations=0
python -m pytest verify/e2e/test_ui_e2e.py::test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors -v -ra --durations=0
python -m pytest verify/e2e/test_workflow_coding_e2e.py::test_coding_workflow_e2e_l2_gate_rearm_and_auto_advance_phases -v -ra --durations=0
python -m pytest verify/e2e/test_workflow_lesson_e2e.py::test_lesson_workflow_e2e_two_round_polish_promote_and_discard_empty -v -ra --durations=0
python -m pytest verify/e2e/test_workflow_spec_e2e.py::test_spec_workflow_e2e_no_premature_review_escalation_rearm_and_pass -v -ra --durations=0
```

| 原脚本及定义行 | 已有行为与编号 | 拆分落点及依赖 |
|---|---|---|
| session 第 11 行 | B08、B14、B15，主会话 Hook、清屏、并发 Verify、报告拦截和关闭 | workbench，真实服务与 ConPTY |
| ui 第 8 行 | B09–B11、B13–B15、B17、B22，弹窗、页签、三域状态、Reviewer 和接单 | workbench 保留弹窗与截图，workflow 承接审查和人设，integration 承接接单。依赖浏览器、服务、终端及插件子进程 |
| workflow_spec 第 50 行 | B06、B10，澄清、写稿、升级、恢复、复审与保存 | workflow，服务、终端与合成回合 |
| workflow_coding 第 52 行 | B11，派发、拦截越权、人工恢复与阶段推进 | workflow，服务、终端与合成回合 |
| workflow_lesson 第 55 行 | B22，两轮提炼审查、转正和丢弃空稿 | workflow，服务、终端与合成回合 |
| archive 第 7 行 | B19、B20，策略展示、归档进度与停止，未证明推送成功 | archive，临时 Git 仓、服务与浏览器 |
| agents 第 78 行 | B07、B08、B23，设置、Codex 终端及恢复 | 设置断言拆到 workbench，原生进程保留在 environment，依赖 Codex、本地响应服务与浏览器，模型目录为替身 |
| 原 distill | B21，后台提炼、文件内容及目录索引 | 模拟提炼和目录断言见 tests/test_distiller.py，工作台入库见 ui，子进程隔离见 isolation |

- UI 第 90、104、183、202 行依次对应 `01-verify-modal.png`、`02-multi-tabs.png`、`03-waiting-badge.png`、`04-after-close.png`，随 B13–B15 保留。第 640 行 `05-reviewer-profile.png` 随 B09 移至 reviewer，第 712 行 `06-intake-pool.png` 随 B17 移至 intake。拆出后各浏览器节点分别核对原第 777–778 行的控制台和页面异常断言。
- Agents 第 126 行 `agents.png` 对应设置页面，第 162 行 `review-stalled.png` 用于停滞诊断，第 176 行 `terminal.png` 对应原生终端。分别记录正常检查点与条件触发的诊断截图，避免将未触发故障误计为缺图。

## 专项条件

- 原生工作目录由 pytest 的 tmp_path 提供，不能位于 Git 仓内，防止把父仓纳入信任范围。证据保存在本次输出目录。测试清除继承的 API 密钥、代理和偏好路径。
- Windows 后台提炼的测试夹具显式指定环境和主目录，禁止从当前用户注册表补读凭据。用 `python -m pytest verify/e2e/test_isolation_e2e.py::test_distill_child_environment -v -ra` 独立检查此边界。

- B23 需要 PATH 中有 Codex，使用独立 CODEX_HOME 和回环响应服务。分别核对本机目录、模拟错误与终端恢复，详见[环境专项](../environment-e2e.md)。
- B24 按 [桌面验收步骤](../environment-e2e.md) 运行 `spechub desktop`，安装快捷方式前先检查同名原件，检查快捷方式目标，选择目录并取消一次。对合成项目和文档运行 `spechub open-dir <slug>`、`spechub open-doc <slug>` 并与 UI 对照。活动会话中关窗先取消再确认，保存截图、active-work 和进程退出记录，只移除本次创建的测试快捷方式。

## HTTP 与 WebSocket

| 场景 | 服务入口 |
|---|---|
| B01 | `GET /`、`GET /api/health` |
| B02 | `GET /api/projects`、`POST /api/projects`、`PATCH /api/projects/{name}`、`DELETE /api/projects/{name}` |
| B03 | `POST /api/projects/{name}/import-specs`、`POST /api/specs/register` |
| B04 | `POST /api/specs`、`POST /api/sessions/create-spec` |
| B05 | `GET /api/specs` |
| B05、B22 | `GET /api/specs/{slug}` |
| B06 | `GET /api/specs/{slug}/phases`、`POST /api/specs/{slug}/todos/{phase_id}/{index}`、`POST /api/specs/{slug}/status` |
| B07 | `GET /api/agents`、`PUT /api/agents` |
| B07、B23 | `GET /api/agents/codex/models` |
| B08 | `GET /api/sessions`、`WEBSOCKET /ws/terminal/{session_id}` |
| B08、B15、B20 | `DELETE /api/sessions/{session_id}` |
| B08、B15、B23 | `POST /api/sessions/{session_id}/hook` |
| B08、B21 | `POST /api/specs/{slug}/session` |
| B09 | `POST /api/specs/{slug}/chat-sessions`、`POST /api/specs/{slug}/enhance-session`、`GET /api/reviewer/profile`、`POST /api/reviewer/session` |
| B10、B11、B12、B22 | `GET /api/specs/{slug}/workflow` |
| B11 | `POST /api/specs/{slug}/dispatch-phase` |
| B10、B11、B12、B22 | `POST /api/specs/{slug}/workflow/control` |
| B13 | `GET /api/verifies`、`GET /api/specs/{slug}/verify-context` |
| B14 | `POST /api/specs/{slug}/verify-sessions` |
| B15 | `POST /api/specs/{slug}/verify-sessions/restore` |
| B16 | `GET /api/plugins`、`POST /api/plugins/install`、`DELETE /api/plugins/{name}`、`POST /api/plugins/{name}/enable`、`POST /api/plugins/{name}/disable`、`POST /api/plugins/{name}/scope` |
| B17 | `GET /api/intake/orders`、`POST /api/intake/pull`、`POST /api/intake/daemon`、`POST /api/intake/orders/{order_id}/dismiss` |
| B18 | `POST /api/specs/{slug}/archive` |
| B19、B20 | `GET /api/specs/{slug}/publication`、`POST /api/specs/{slug}/publication` |
| B21 | `GET /api/distiller/status` |
| B22 | `DELETE /api/specs/{slug}` |
| B22、B24 | `GET /api/active-work` |
| B24 | `POST /api/pick-directory`、`POST /api/projects/{name}/open-dir`、`POST /api/specs/{slug}/open-dir`、`POST /api/specs/{slug}/open-doc`、`POST /api/app/confirm-close` |

B08 终端连接携带 `since`。以原始非 JSON 文本和 `input` 分别验证输入，发送 `resize` 后核对终端尺寸，发送 `ping` 核对 `pong.status`。以 `output.seq` 对照断线前后的输出，历史截断时核对 `reset`，退出时核对 `exit`。断线期间由另一连接输入标记，重连后在首个快照中核对新增内容，排除旧序号与跨项目标记。Origin 不匹配和同源会话不存在分别在 ASGI 层核对 4403、4404，握手前拒绝在网络层均返回 HTTP 403。

## 页面、操作分支与预期

| 编号与安排 | 入口与操作 | 必须观察到的结果 |
|---|---|---|
| B01 新增 | 在仓库、非仓库及版本不一致的临时目录运行 version、--version，启动 ui 并访问首页和 health | 工具版本和日期跨端一致，仓库版本按目录取值，缺失为 null，版本差异不导致命令失败。静态资源本地可用 |
| B02 新增 | CLI 添加、列出项目，UI 默认取名、改名、删除，尝试重名与无效路径 | 改名后列表、Spec 归属及检索一致。删除前停掉该项目活动会话，项目源码及另一项目不受影响。失败无半条记录 |
| B03 新增 | import-specs 两次，包含活跃文档、历史归档和索引页。register 独立文件并尝试缺失文件 | 活跃文档 linked，导入不改原件，归档复制到中心，索引跳过。复导不重复建档，核对源文件摘要及目标内容 |
| B04 新增 | 手工 new、工作台新建、create-session 带中文需求，重复 slug，move 跨项目及目标冲突 | 草稿头、编号、路径和归属可互查。中心文档移动后旧路径无残留，linked 文档保留外部原件，冲突时两侧文件均不被覆盖。会话提示包含目录召回要求 |
| B05 新增 | 外部编辑后 list、show、search、catalog 和侧栏互查。中英文、空命中、项目、状态、数量限制及目录 kind/path/query/compact 过滤 | 比对预置命中集合和排除项，更新后旧词消失。SPEC 与 LESSON 编号、摘要、来源及路径可追溯，compact 省略 boundary_summary，默认 search 排除归档草稿，按状态核对归档记录 |
| B06 扩展 | CLI 与 UI 交替读取 phases、勾选及撤销 TODO，试越界索引。人工切换 draft、saved、in_progress、done | 只改目标项，计数、Markdown、状态头、Workflow 与刷新后展示一致。无效输入保留原文。完成与物理归档分别断言 |
| B07 扩展 | Agent 设置保存、刷新、按类型及单次覆盖，预览 agent、claude、codex 的模型、effort 和 phase，切换默认值 | 未保存设置时，有 Claude 历史或已安装 Claude 优先选 Claude，仅检测到 Codex 的新环境选 Codex。配置落库不含凭据。覆盖顺序为单次、会话类型、全局、CLI。主会话、Lesson、Verify、Archive、Chat、Reviewer、增强逐类核对。运行中会话不漂移，预览不拉起终端 |
| B08 扩展 | 两项目同时开主会话，WS 输入、缩放、断线续接，Hook 切换运行、等待、结束，执行 /clear、关闭并重启 | 输出无串流、续接无重复，清屏不误杀 PTY，sessions 历史可查。按目录及类型恢复绑定，显式新主会话保留旧历史，停服无残留 |
| B09 扩展 | 新开 Chat、语义增强、Reviewer，切换资产和 Spec，修改隔离偏好后刷新。pref list 与 review prompt 覆盖三域 | Chat 和增强每次独立，不替换主绑定或触发主 Review。Reviewer 预览更新，同 ID 项目覆盖与 scope 生效，其他项目不泄漏 |
| B10 扩展 | Spec 先只澄清、再写稿，分别输入通过、要求复审、升级及无有效末行的回合 | 澄清不抢跑。写稿触发 Review，修改后须复审。两轮耗尽停在 max_rounds，升级后须人工恢复，通过不自动保存或开发 |
| B11 扩展 | 人工 dispatch-phase，勾完 P1，经历返工、无修改、L2 拦截、重新触发、经明确安排后通过进入 P2，末阶段通过 | 复用主 PTY，勾完仍审查，每 Phase 三轮独立计数。回合末尾用 [TASK:review] 加下一行 [NEXT_CMD] 分别请求合法返工、提交及修改偏好，合法指令只注入一次，越权指令零注入且进入 escalated 并显示原因，未通过不推进，末阶段不自行提交或归档 |
| B12 新增 | 在等待 Review、升级及轮次耗尽时重启，重放同一已处理回合，送入过期会话事件 | 对照前后 workflow 快照、事件与终端注入次数，阶段、轮次、阻断原因可恢复，不重复推进或把旧事件算到新会话 |
| B13 新增 | verify list、verify-context 和弹窗扫描根仓、嵌套仓、无 verify 目录、同名案例及链接目录，制造暂存、未暂存、未跟踪改动 | 以实际仓库去重并核对归属、标题、过滤和变更推荐集合。无关项目不误选。链接能力缺失单列环境限制 |
| B14 扩展 | verify run 预览和启动，指定项目、案例及备注，试无效引用。UI 多选并行启动、切换、关闭 | --json 或 --print-prompt 只预览，不创建产物目录或进程。实际 CLI 启动核对 cwd、提示词及输出环境变量，工作台页签另查独立目录和 terminal.log 内容。无效项不误启动。切换保留屏幕，后台 waiting 聚合，关闭回切，主会话 ID 不变 |
| B15 扩展 | Verify 缺报告连续 Stop、已有报告 Stop，重启恢复多页签，重复恢复、已关闭、目录消失及已完成或归档 | 缺报告首次拦截、重试放行，有报告直接放行。放行不代表验收通过。有效页签按序恢复一次，其余跳过，关闭不遗留进程 |
| B16 新增 | 插件本地目录及本地 Git 来源安装、list、test、启停、scope、热更新、卸载。注入无效清单、超时及异常输出 | CLI 与工作台配置互见，验证指定 ref、缺失必需环境变量、白名单与恢复全部项目，普通只读 Spec 查询不触发 Hook。子进程记录事件、输入和调用次数，核对 ext_links、ext_data、环境注入不覆盖原值及 warn/block 差异 |
| B17 扩展 | intake pull/list 与托盘手拉、重复拉、忽略、Daemon 启停、同项目两单与跨项目单、领取失败和跳转 | 托盘打开不切走主工作区，按项目和状态过滤，按来源和订单去重，已忽略不领取。成功单各绑定一份草稿与可见会话，失败可诊断。停止后不再领取，完成或归档单向同步 done，不自动编码或推送 |
| B18 新增 | CLI archive、工作台仅归档与强制归档，覆盖草稿、开发完成、文件已移动及缺失 | 核对中心归档内容、状态头、工作流、订单和提炼资格。可恢复的已移动文件不重复复制，缺失无虚假成功，远端引用不变 |
| B19 扩展 | 工作台发布预览、取消、提交推送、构建打标签推送，切换项目、分支、origin 后再看策略 | 取消无副作用。仅相同目标记忆策略。用临时裸仓核对分支 SHA，推送模式不增标签，发布模式核对附注标签解引用、构建产物和远端分支一致后才归档 |
| B20 扩展 | TODO 未完、脏工作区、项目根与仓根不符、origin 多地址或读写不一致、HEAD 多出两个提交、远端分叉、目标变化、标签冲突、缺完成标记、构建失败、拒绝原子推送、停止、重启及继续 | 按发生时点阻止启动或停在等待处理。启动后中断须保留 in_progress，重启不自动发布。无强推、无覆盖、无提前归档。推送前后分别中断，重试复核已审提交和远端，最终只归档一次、不重复提交 |
| B21 扩展 | 归档后观察 distiller，合并多会话，运行 lesson distill，覆盖短记录、无经验、失败、重复和指定会话 | 比对队列、来源 ID、产物数量和内容。无有效经验不产生正式条目，普通重跑不重复，失败不冒充成功，已删除来源不再提炼 |
| B22 扩展 | Lesson 可见终端两轮审查、升级、通过、空稿丢弃，lesson list/show、catalog 回查，删除 Lesson 并尝试删除 Spec | 草稿与正式分组正确，通过后仅一份可检索资产，按编号和 slug 查得同一来源。删除后文件与索引一致，普通 Spec 拒绝物理删除 |
| B23 专项 | 模拟 CLI 缺失，刷新 Codex 模型目录，使用本地响应服务验证模型拒绝、会话新建、回合结束、恢复和提炼 | 核对版本、线程 ID、审查触发次数和恢复上下文。缺 CLI 或不可用模型给出可诊断结果 |
| B24 专项 | 隔离 Windows 用户或经授权的当前桌面验证 desktop、install-shortcut、选目录与取消、open-dir/open-doc、活动任务关窗取消及确认 | 快捷方式指向测试环境，系统打开目标正确。核对 active-work 与关闭提示，取消后仍能交互，确认后进程释放，撤销测试快捷方式 |

## 组合路径与插件事件

1. 独立设置一条不中途改库的主链，归入 workflow 的 ui 分支。注册项目 → UI 起草与审查 → 人工保存和派发 → 两阶段通过 → 启动 Verify 并核实报告 → 仅归档 → 提炼并审查 Lesson → 新进程 catalog 按项目与 kind 找回并核对来源字段。贯穿记录 slug、会话 ID、来源 ID 和文件路径。旁置另一项目同名案例作隔离对照。
2. 另跑接单链。插件拉两单，忽略一单，另一单进入起草，人工完成后从订单跳到原 Spec。结合 B06、B16、B18 的独立操作，对子进程日志核对 before/after_save、before/after_status_change、after_phase_done、before/after_archive、before_session_start、intake_pull、after_intake_claimed 各自触发条件。另测支持的 --no-hooks 路径。前置 block 核对未写入且无对应后置调用，warn 核对诊断和业务成功。后置 block 核对错误传回调用端并回读已写入的文件和记录，不假设自动回滚。
3. 发布链仅允许临时工作仓与临时裸 origin。受控终端在临时仓内生成可核验提交、构建文件和完成信号，真实服务负责核验与推送。分别用拒收钩子和本地归档阻断制造故障。后者应保留已推送 SHA，解除阻断后继续，比较前后提交数、引用和归档记录。不得触及开发仓或外部远端。 运行前校验仓根及解析后的所有读写地址均属于本用例临时目录，否则立即失败。Verify 会话不得自行提交或推送。临时 Git 操作仅由隔离夹具和被测发布流程执行。
