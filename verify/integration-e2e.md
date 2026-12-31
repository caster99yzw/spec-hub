# Spec Hub 插件与自动接单

适用于插件清单、事件协议、拉单或认领变化。使用合成插件、本地 Git 和受控进程。核对事件日志、订单状态、跳转目标及终端绑定。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## plugins

```powershell
# B16 启停、作用域与卸载
python -m pytest verify/e2e/test_plugins_e2e.py::test_plugin_controls_and_lifecycle -v -ra
# B16 block 在对应事件阻断
python -m pytest verify/e2e/test_plugins_e2e.py::test_block_boundary -v -ra
# B16 清单校验与 warn 放行
python -m pytest verify/e2e/test_plugins_e2e.py::test_manifest_and_warn -v -ra
# B16 指定 ref 安装、错误 ref 保留旧版本、Windows 注册表文件锁下 HTTP 409 和 CLI 回滚、解锁重装与卸载
python -m pytest verify/e2e/test_plugins_e2e.py::test_local_git_ref -v -ra
```

## intake

```powershell
# B17 接单池、守护开关、双单独立绑定与终端输入
python -m pytest verify/e2e/test_intake_e2e.py::test_intake_pool_and_daemon -v -ra
# B17 忽略一单、认领另一单、归档并跳转回原 Spec
python -m pytest verify/e2e/test_intake_e2e.py::test_intake_order_chain -v -ra
# B17 认领失败、跨项目和停止
python -m pytest verify/e2e/test_intake_e2e.py::test_claim_failure_cross_project_and_stop -v -ra
# B17 不同来源同号订单分开保留
python -m pytest verify/e2e/test_intake_e2e.py::test_same_external_order_from_two_sources -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
