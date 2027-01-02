# Spec Hub 本地 Agent 与桌面专项

适用于 CLI 诊断、模型目录、会话恢复或桌面壳变化。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## B23 本地 Agent 集成

仅核对本地 CLI 与工作台的交互。禁止在验收中登录 Claude Code 或 Codex、检查个人账号权限或调用在线模型。

运行下方 agents 用例。空 PATH 覆盖缺失诊断，其他用例需要本机 Codex CLI，终端链还需要浏览器。使用 Git 仓外临时项目、独立 CODEX_HOME 和回环服务，不传入个人凭据。检查 native.jsonl 中的版本、两次 app-server 目录结果、模拟 400 错误、线程 ID、回合和 Lesson 来源，并核对 terminal.png。终端链使用替代目录和本地 SSE 响应，检查三轮对话后恢复同一线程并新增一个回合。

原生审批用例只检查提示与输入，不批准工具执行。Claude Code 需在 PATH 中提供 Windows 原生 claude.exe。使用仓外临时项目、独立用户目录和本机模拟响应。抽查两套截图，留意 CLI 自带底色与工作台前景色组合。

```powershell
python -m pytest verify/e2e/test_agents_e2e.py::test_codex_approval_themes -v -ra
python -m pytest verify/e2e/check_claude.py::test_claude_approval -v -ra
```

## B24 Windows 桌面人工验收

本项目的 B24 默认在当前 Windows 桌面直接执行，无需逐次请求授权。隔离测试数据、偏好、WebView2 用户目录和进程，只操作本次创建的窗口、标签页和合成文件。快捷方式写入临时目录，保留真实桌面原件。系统可能保留最近打开记录。也可使用一次性 Windows 用户，先确认桌面未重定向到真实用户。

安装待验版本、WebView2 和文档关联程序，先检查 PATH 中的 spechub 和 spechub-desktop 均属于测试环境。以下使用独立 PowerShell。

### 真实服务与窗口回调

`python -m pytest verify/e2e/test_desktop_e2e.py::test_desktop_close_callbacks -v -ra` 使用真实 Uvicorn 和窗口替身，检查图标、取消选目录、活动任务提示、关窗取消后服务可用、确认后端口释放。核对 `close.json`。此项不能替代下方实际桌面验收。

### 快捷方式

已有同名快捷方式时禁止覆盖。当前用户下使用以下步骤，在已激活的待验虚拟环境中从仓根运行。仅重定向桌面目录查询，保留真实 CLI、PowerShell 和 Windows 快捷方式写入，核对目标、参数、图标、撤销及原件完整性。记录为临时目录验收，不涵盖真实桌面写入。一次性用户的空桌面也可直接运行 `spechub install-shortcut --json`，记录并核对安装输出与实际快捷方式属性。

```powershell
$ErrorActionPreference = 'Stop'
$lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Spec Hub.lnk'
$existing = Test-Path -LiteralPath $lnk
if ($existing) { $originalHash = (Get-FileHash -LiteralPath $lnk).Hash }
try {
@'
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from win32com.client import Dispatch
from spec_hub.cli import main
from spec_hub.runtime import desktop

with tempfile.TemporaryDirectory() as temp:
    link = Path(temp) / "Spec Hub.lnk"

    def run(args, **kwargs):
        if args[-1] == "[Environment]::GetFolderPath('Desktop')":
            return subprocess.CompletedProcess(args, 0, stdout=temp)
        if f"CreateShortcut('{link}')" not in args[-1]:
            raise RuntimeError("Unexpected shortcut destination")
        return subprocess.run(args, **kwargs)

    with patch.object(desktop, "subprocess", SimpleNamespace(run=run)):
        if main(["--data-dir", temp, "install-shortcut", "--json"]) != 0:
            raise RuntimeError("Shortcut installation failed")
    if not link.is_file() or not link.stat().st_size:
        raise RuntimeError("Missing shortcut")
    shortcut = Dispatch("WScript.Shell").CreateShortcut(str(link))
    target = Path(shortcut.TargetPath)
    scripts = Path(sys.executable).parent
    if not target.is_file() or (target, shortcut.Arguments) not in (
        (scripts / "spechub-desktop.exe", ""), (scripts / "spechub.exe", "desktop")
    ):
        raise RuntimeError("Unexpected shortcut target")
    icon = Path(shortcut.IconLocation.rsplit(",", 1)[0])
    if not icon.is_file() or icon.resolve() != desktop.BUNDLED_ICON_PATH.resolve():
        raise RuntimeError("Unexpected shortcut icon")
    print("Shortcut verified", link.stat().st_size)
if link.exists():
    raise RuntimeError("Shortcut cleanup failed")
print("Temporary shortcut removed")
'@ | python -
if ($LASTEXITCODE -ne 0) { throw '快捷方式验收失败' }
} finally {
    if ((Test-Path -LiteralPath $lnk) -ne $existing) { throw '桌面快捷方式状态变化' }
    if ($existing -and (Get-FileHash -LiteralPath $lnk).Hash -ne $originalHash) { throw '原快捷方式已变化' }
}
if ($existing) { '原快捷方式哈希一致' } else { '桌面没有新增快捷方式' }
```

### 原生窗口自动检查

在有交互桌面的 Windows 环境单独执行 `python -m pytest verify/e2e/check_desktop_window.py -v -ra`。使用隔离工作区和 WebView2 用户目录，子进程只运行 cmd 测试终端。测试在独立进程中设置 1、1.25 和 1.5 的渲染倍率，不修改系统 DPI。抽检 window.json 中的窗口和视口尺寸、截图、window.log、关闭后的 PID 与监听。覆盖本进程原生目录选择与取消、关窗取消和确认、两套外观、分屏、拖拽复位、快捷键与断线续接。保留下面的系统缩放与原生文件操作人工检查。

### 原生窗口

从桌面快捷方式和目标环境的 `spechub-desktop` 分别启动，记录实际 DPI、窗口与任务栏图标，对照浏览器标签。最小化、恢复、切换窗口、关闭重开，核对已固定项（如有）。对照两套外观的窄窗截图，确认终端输入行可见，WebView2 渲染倍率单独记录。

先确认 18764 空闲，保存窗口和 PID 树。以下命令使用独立测试目录。

```powershell
$case = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid()))
$env:SPECHUB_DATA_DIR = "$case/data"
$env:SPECHUB_PREFERENCES_DIR = "$case/preferences"
$env:WEBVIEW2_USER_DATA_FOLDER = "$case/webview"
$env:SPECHUB_PTY_CMD = 'cmd.exe'
$project = New-Item -ItemType Directory -Path "$case/project"
spechub project add demo $project
spechub new desktop-demo --project demo --no-hooks
spechub status desktop-demo in_progress --no-hooks
spechub desktop --port 18764
```

- 添加项目时先取消再选新空目录，取消不改输入。项目和 Spec 的打开目录操作均应进入项目根目录。打开文档后核对默认编辑器中的文件，另在相同环境运行 `spechub open-dir desktop-demo`、`spechub open-doc desktop-demo` 比对。
- 启动合成会话并保持工作中，另窗保存 `Invoke-RestMethod http://127.0.0.1:18764/api/active-work`。关窗提示须逐项吻合。先取消并验证仍能交互，再确认关闭。保存两次截图、进程树前后快照，确认原 PID 和监听均消失。
- 仅关闭本次进程和测试标签页。只撤销确认由本次创建且目标未变的快捷方式，已有原件须核对哈希。导出脱敏证据后清理测试目录，仅销毁本次创建的一次性测试用户。

## Windows 安装包工作台

执行 README 的 `release.ps1 -CheckOnly` 后，在开发环境用独立证据目录运行下列命令。此项需要 .venv/release-check、PowerShell 和 Chromium，单独指定文件以避免日常离线收集依赖构建结果。检查仓外版本、首页和重连截图、health.json、static.json、模板目录与内容、新建及恢复会话的 Hook 和 processes.jsonl。此项使用本地探针，B24 桌面人工操作另验。

```powershell
python -m pytest verify/e2e/check_wheel.py::test_installed_workbench -v -ra
```

## agents

```powershell
# B23 空 PATH 缺 CLI 时返回明确诊断
python -m pytest verify/e2e/test_agents_e2e.py::test_missing_agent_diagnostics -v -ra
# B23 两次读取原生 app-server 模型目录
python -m pytest verify/e2e/test_agents_e2e.py::test_native_model_refresh -v -ra
# B23 模型拒绝请求时终端显示错误，原生日志仅一个完成回合
python -m pytest verify/e2e/test_agents_e2e.py::test_unavailable_model -v -ra
# B23 核对原生 ID 和一次审查。恢复后保留原三回合且只新增一个回合，提炼来源一致
python -m pytest verify/e2e/test_agents_e2e.py::test_agent_settings_and_codex_terminal -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
