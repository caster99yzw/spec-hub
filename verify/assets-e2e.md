# Spec Hub 项目、文档与检索

适用于项目登记、导入、Spec 编辑与检索。核对 CLI、页面、Markdown 与重启后目录。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## projects

```powershell
# B02 注册、移除及重名保护
python -m pytest verify/e2e/test_projects_e2e.py::test_project_lifecycle -v -ra
# B03 导入后登记与去重
python -m pytest verify/e2e/test_projects_e2e.py::test_import_and_register -v -ra
```

## specs

```powershell
# B04 新建、移动与目标冲突保护
python -m pytest verify/e2e/test_specs_e2e.py::test_create_move_and_conflicts -v -ra
# B05 搜索、目录与重启一致性
python -m pytest verify/e2e/test_specs_e2e.py::test_search_catalog_and_restart -v -ra
# B06 TODO 计数、状态切换及归档位置
python -m pytest verify/e2e/test_specs_e2e.py::test_todo_status_and_archive -v -ra
# B06 CLI 勾选、HTTP 撤销后 linked 原件逐字节一致
python -m pytest verify/e2e/test_specs_e2e.py::test_linked_todo_preserves_original_bytes -v -ra
# B03 登记时 Hook 改写文件，核对状态推断与显式覆盖
python -m pytest verify/e2e/test_specs_e2e.py::test_register_after_hook_edit -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
