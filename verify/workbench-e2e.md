# Spec Hub 工作台、Agent 设置、终端与验证页签

适用于工作台资源、交互、隔离夹具或会话协议变化。需要 ConPTY、PowerShell Add-Type 和目录联接。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## 阶段与会话定位

模拟开发中仍绑定草稿且误入审查的任务。确认尚未开工后，核对原生会话标识变化、旧终端零派发、新终端单次派发，并切回草稿记录查看原会话。

阶段项只读，不进入键盘焦点顺序。点击其他阶段不会更改执行目标，勾完当前阶段后刷新进度不自动派发。归档和重新执行确认框打开后，在隔离工作区修改正文并恢复原修改时间。旧确认应被拦截，页面显示新正文且不发送写请求。重新核对后再次确认执行，只派发一次。

```powershell
python -m pytest verify/e2e/test_phase_controls_e2e.py verify/e2e/test_ui_e2e.py::test_workbench_ui_multi_tab_verify_flow_and_zero_js_errors -v -ra
python -m pytest verify/e2e/test_workflow_replay_e2e.py::test_saved_phase_dispatch_once -v -ra
```

用受控终端逐一核对已创建对象的无绑定、恢复绑定与活动绑定。保存和归档确认框打开后模拟工作流进入审查，检查旧确认被拒绝、无写请求、原状态不变且阶段操作禁用。双击、丢失响应与切换对象各检查一次派发请求、一次 PhaseDispatched 和一条终端指令。对照 dispatch.json 和 locate.json，定位仅允许查询，主会话获得焦点时源码阅读位置不变。目标退出时保留仍有效的反馈。布局检查使用 workbench_sample 的合成数据与模拟终端，核对 1440×900 和 1020×660 下两种外观、快捷键、拖拽复位、对比度与归档暂停文案。

## workbench

```powershell
# B13–B15 并行验证、状态灯和关闭
python -m pytest verify/e2e/test_workbench_e2e.py::test_multi_tab_verify_and_zero_js_errors -v -ra
# B01 版本、首页和本地资源
python -m pytest verify/e2e/test_workbench_e2e.py::test_versions_home_and_local_assets -v -ra
# B09 聊天与增强不改主绑定
python -m pytest verify/e2e/test_workbench_e2e.py::test_chat_and_enhance_leave_main_untouched -v -ra
```

## appearance

使用真实浏览器和独立数据目录。文档用例从本地仓克隆已跟踪的 Markdown 文件，在副本中制造两个变更块。终端用例使用受控 cmd.exe，原生 Agent 另见 [环境专项](environment-e2e.md)。

```powershell
# B01 同源预热旧资源和全新浏览器
python -m pytest verify/e2e/test_appearance_e2e.py::test_cached_assets -v -ra
# B07 偏好、关闭重开、加载失败及编辑隔离
python -m pytest verify/e2e/test_appearance_e2e.py::test_appearance_settings -v -ra
# B05 单文档增删、行号、未跟踪、干净和缺损差异
python -m pytest verify/e2e/test_appearance_e2e.py::test_document_changes -v -ra
# B08 前后台 ConPTY、项目切换、分隔比例、输入、对比度和 ANSI
python -m pytest verify/e2e/test_appearance_e2e.py::test_live_appearance -v -ra
```

核对 assets.json、writes.json、multi.diff、events.json、terminal.log 和两套 *-contrast.json。对照截图检查反显、选区、光标与真彩色。手工确认使用者的误判、额外点击和压迫感，未收集时保留待验。

## refresh

```powershell
# B14 Ctrl+K 跨项目选择后清除原 Verify 弹窗和勾选
python -m pytest verify/e2e/test_refresh_e2e.py::test_verify_selection_does_not_follow_palette -v -ra
# B09、B14 在 Verify 与聊天启动期间外部编辑正文
python -m pytest verify/e2e/test_refresh_e2e.py::test_side_tab_launch_during_document_refresh -v -ra
# B01 启动请求断网后恢复
python -m pytest verify/e2e/test_refresh_e2e.py::test_online_after_failed_boot -v -ra
# B01 预热旧版脚本缓存及新上下文
python -m pytest verify/e2e/test_refresh_e2e.py::test_module_cache_upgrade -v -ra
# B05 跨项目迟到响应与在途变更
python -m pytest verify/e2e/test_refresh_e2e.py::test_late_selection_and_dirty_read -v -ra
# B02、B05、B17 隐藏暂停、聚焦补查、项目与订单校准
python -m pytest verify/e2e/test_refresh_e2e.py::test_hidden_resume_and_calibration -v -ra
# B08 重连后保留输入焦点、终端实例
python -m pytest verify/e2e/test_refresh_e2e.py::test_reconnect_keeps_focus_and_terminal -v -ra
```

## agent_settings

```powershell
# B07 设置回显与受控目录
python -m pytest verify/e2e/test_agent_settings_e2e.py::test_settings_browser_and_catalog -v -ra
# B07 默认值、覆盖层及命令预览
python -m pytest verify/e2e/test_agent_settings_e2e.py::test_defaults_overrides_and_previews -v -ra
```

## session

终端关闭遇到 Windows 拒绝信号时，确认进程已退出才释放连接。仍存活时保留错误并允许重试。改动终端或浏览器夹具后按以下顺序在同一进程运行，确保浏览器用例结束后异步单测可以创建事件循环。

```powershell
python -m pytest verify/e2e/test_appearance_e2e.py::test_cached_assets tests/test_terminal.py -v -ra
```

```powershell
# B08 多终端、Hook、清屏与 Verify 隔离
python -m pytest verify/e2e/test_session_e2e.py::test_real_conpty_multi_session_hooks_clear_and_verify_isolation -v -ra
# B08 无效连接关闭码
python -m pytest verify/e2e/test_session_e2e.py::test_websocket_close_codes -v -ra
# B08 WebSocket 重放与隔离
python -m pytest verify/e2e/test_session_e2e.py::test_websocket_replay_and_isolation -v -ra
# B08 独立 ConPTY 输入、缩放、增量续接与退出
python -m pytest verify/e2e/test_session_e2e.py::test_standalone_terminal -v -ra
# B08 读取线程启动前观测到进程退出，停止时仍须释放连接
python -m pytest verify/e2e/test_session_e2e.py::test_exit_observed_before_reader_start -v -ra
# B08 主会话恢复与新建，核对 SessionStart 自定义长路径更新绑定、跨项目回调不改内存与数据库，并分别执行生成的 Hook 脚本
python -m pytest verify/e2e/test_session_e2e.py::test_resume_and_fresh_main -v -ra
# B08 拒绝其他目录和聊天绑定
python -m pytest verify/e2e/test_session_e2e.py::test_resume_rejects_other_directory_and_chat -v -ra
```

## verify

```powershell
# B13 仓库发现、去重与脏文件推荐
python -m pytest verify/e2e/test_verify_e2e.py::test_discovery_and_dirty_recommendations -v -ra
# B14 预览不启动、有效启动一次
python -m pytest verify/e2e/test_verify_e2e.py::test_cli_preview_and_launch -v -ra
# B13–B14 同名仓库的歧义请求在启动前整批拒绝
python -m pytest verify/e2e/test_verify_e2e.py::test_ambiguous_workspace_target_never_launches -v -ra
# B13–B15 父子仓同名案例，预览、并行启动、Stop、关闭及一次恢复
python -m pytest verify/e2e/test_verify_e2e.py::test_same_case_across_repos_survives_restart -v -ra
# B15 无输出目录的旧页签恢复中断后，关闭状态按原生会话隔离
python -m pytest verify/e2e/test_verify_e2e.py::test_legacy_recovery_after_interrupted_retirement -v -ra
# B15 旧库升级与一次恢复
python -m pytest verify/e2e/test_verify_e2e.py::test_upgrade_and_restore_once -v -ra
# B15 完成或归档后不恢复
python -m pytest verify/e2e/test_verify_e2e.py::test_finished_spec_skips_restore -v -ra
```

## isolation

```powershell
# B01 端口冲突不杀占用者
python -m pytest verify/e2e/test_isolation_e2e.py::test_distill_child_environment -v -ra
# B08 提炼子进程凭据隔离
python -m pytest verify/e2e/test_isolation_e2e.py::test_interrupt_and_restore -v -ra
# B01 中断、释放端口与恢复
python -m pytest verify/e2e/test_isolation_e2e.py::test_occupied_port -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。

## 隔离条件自检

从仓根运行 `python -m pytest verify/e2e/test_isolation_e2e.py -v -ra --durations=0`。可分别指定 `::test_interrupt_and_restore` 或 `::test_occupied_port`。需要本机回环连接、Git 和 ConPTY。仅允许夹具在新建的合成工作仓初始化 Git。原节点、专项依赖和 B01–B24 选跑映射见 [覆盖索引](e2e/coverage.md)。

- 查看 `isolation-*/` 下的 paths.json、preferences.json、processes.jsonl、restored.json 和各实例 server.log。A 被强制中断后，端口和子进程应清空，B 可交互且偏好摘要未变。重启 A 复用原数据，只恢复一次。
- 查看 collision 子目录的绑定失败日志和监听 PID，核对占用者仍可服务。常规 teardown 同样记录进程树并关闭本次服务的 Windows Job Object。
- 强制中断 pytest 的核验另开输出目录。由独立观察进程启动上述 `::test_interrupt_and_restore`，在 B 的 paths.json 出现后核对其服务及 cmd.exe 均存活。记录启动的 pytest PID、进程树和监听 PID，只中断该 pytest 进程。观察进程保存退出码、服务日志尾部与退出后进程和端口快照，确认全部释放。此项与服务中断后的恢复测试分别判定。
- Windows 下可单跑 `python -m pytest verify/e2e/test_isolation_e2e.py::test_distill_child_environment -v -ra`。确认提炼环境不读当前用户注册表，子进程使用隔离主目录、偏好和配置。此项仅启动 Python 探针，无需真实 Claude 或联网账号。
- 共享夹具只在新建工作仓暂存合成文件，再修改 README。开发期禁止推送 `master`。发布 E2E 仅向用例自己的本地裸仓推送测试分支和标签，范围见 [覆盖索引](e2e/coverage.md)。

## 核验细节

- workbench 核对版本、静态资源、Chat 和增强隔离。只查多页签时追加节点名 `::test_multi_tab_verify_and_zero_js_errors` 到文件名。对照 01–04 截图、主会话 ID 和两个独立 terminal.log，输入标记只能出现在第一个 Verify 页签。
- agent_settings 核对设置页、配置优先级、七类角色及 CLI 预览。Archive 只验证配置解析，未发起发布。Reviewer 须从本用例的 reviewer-repo 启动，核对工作目录与临时用户的信任记录均未指向开发仓。
- session 核对跨项目输入、续接、截断、Hook 与主绑定。主会话恢复和新建分别在终端核对探针收到的 `--resume` 和 `--session-id`。其他项目的转录和同目录 Chat 都不能用来恢复主绑定。握手前服务拒绝连接时，网络层返回 HTTP 403，另在 ASGI 层核对 4403 和 4404。
- verify 核对仓库去重和推荐集合、命令行预览与受控启动、旧库升级与恢复。检查 launches.txt，预览和无效引用均不得启动探针，有效实启只记录一次。对照各实例 cli.jsonl、server.log、processes.jsonl 和合成库中的会话标记，核对恢复前后页签顺序和输出目录，并在每个 terminal.log 中查验对应的 `Binding --resume` 记录。已有报告时 Stop 放行只代表文件存在。 双仓场景核对 `dual/` 下两份报告与日志、预览和启动提示、主会话绑定及子仓恢复后的项目名。已关闭的父仓页签不再恢复。
