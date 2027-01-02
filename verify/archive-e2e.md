# Spec Hub 本地归档与 Git 发布

适用于归档同步、发布条件、失败重试或停止行为变化。仅在夹具新建的合成工作仓及其本地裸仓复演。开发期禁止推送 master，禁止连接真实远端。检查归档源和目标、状态、分支、标签及前后提交数。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## 远端已一致时恢复本地归档

使用隔离工作仓与本地裸仓中同一份现有提交模拟已同步状态。分别在移动文档和写入归档头时模拟文件占用，再用 SQLite 触发器拒绝归档记录写入，核对远端已核验的记录、源文件和普通归档拦截，重试后检查本地归档。此用例不验证真实推送。

```powershell
python -m pytest verify/e2e/test_archive_e2e.py::test_verified_remote_local_archive_retry -v
```

## archive_local

```powershell
# B18 草稿、完成、外部移动和源文件缺失。缺失时 HTTP 404、CLI 非零，工作流不变
python -m pytest verify/e2e/test_archive_local_e2e.py::test_local_archive -v -ra
# B18 强制归档不发布
python -m pytest verify/e2e/test_archive_local_e2e.py::test_force_archive_and_no_publication -v -ra
```

## archive

`TestArchiveRelease` 用同一归档会话验证改投分支、收回推送、分叉保护和已归档后接续发布。涉及 master 的改投只检查本地引用。接续发布使用夹具允许的 release-test，核对工作区分支保持不变、提交复用和提炼次数。分别在接续发布审核中、推送前撤回授权，核对迟到的审核结果和普通继续均不触发推送，明确重新授权后仍复用原提交。发布探针模拟构建成功或失败，不替代产品验包。

```powershell
# B19–B20 本地裸仓发布、冲突、中断与重试，发布脚本单独执行此组
python -m pytest verify/e2e/test_archive_e2e.py::TestArchiveRelease -q -rs
# B19 只有 VERSION 变化时，构建探针记录、标签和交付分支必须指向同一提交
python -m pytest verify/e2e/test_archive_e2e.py::test_version_only_delivery -v -ra
# B19 发布前置条件
python -m pytest verify/e2e/test_archive_e2e.py::test_publication_preflight -v -ra
# B18 进度与停止
python -m pytest verify/e2e/test_archive_e2e.py::test_archive_progress_and_stop -v -ra
# B19–B20 原子推送、中断与恢复不重复提交
python -m pytest verify/e2e/test_archive_e2e.py::test_publish_and_resume -v -ra
# B19–B20 不安全状态拒绝发布
python -m pytest verify/e2e/test_archive_e2e.py::test_publication_refuses_unsafe_state -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
