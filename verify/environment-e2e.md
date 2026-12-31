# Spec Hub 原生 Agent、联网提炼与桌面专项

适用于原生 CLI、模型发现、联网提炼或桌面壳变化。逐项确认下方条件。缺依赖时记录阻塞，未授权时禁止联网。

从仓根使用 Windows、Python 3.11+、dev 依赖和 Git。页面用例另需 Playwright Chromium、Edge 或 Chrome。按 [覆盖索引](e2e/coverage.md) 创建独立输出目录。每行可单选，参数化节点默认覆盖所有参数，可按收集清单追加 `[参数]`。同文件全部相关时用文件路径去掉双冒号及其后节点名，多选合并路径且去重。

## B23 依赖与人工补验

空 PATH 用例独立执行。其余 agents 节点需要本机 Codex，终端链还需要浏览器。仅使用 Git 仓外临时项目、独立 CODEX_HOME 与回环服务。核查 native.jsonl 的版本、两次真实目录响应、400、线程 ID、回合及 Lesson 来源和 terminal.png。终端链设置页用替代目录，gpt-5.2 回答来自本地 SSE。目录可见、回环调用和联网调用分列，不能互相证明。

distill 会实际调用 claude -p。仅在获准联网的专用测试账号下，把 CLAUDE_CONFIG_DIR 指向独立测试配置并设置 SPECHUB_E2E_ALLOW_CLAUDE=1。禁止复制个人密钥。核对合成对话、提炼文件、来源与目录索引，退出专用终端并回收测试配置。未授权时单选不执行，显式全量保留 skip。

### B04、B07、B14 与 B23 原生交互

1. 在获准的隔离账号和空白 PowerShell 中为每种 CLI 各建一个 Git 仓外项目。将 SPECHUB_DATA_DIR、SPECHUB_PREFERENCES_DIR、CLAUDE_CONFIG_DIR、CODEX_HOME 分设到本次测试目录，使用专用登录，清除 SPECHUB_PTY_CMD 和继承的服务凭据。记录 claude --version、codex --version、提供方和模型。注册 `spechub project add demo $project`，仅写合成内容到项目 verify/smoke.md，要求输出测试标记。
2. `spechub ui` 的设置页选择被测 Agent。执行 `spechub create-session --project demo --query "起草演示 Spec，记住标记 resume-demo"`。另在工作台新建同类草稿并输入独立标记，观察 Claude SessionStart、UserPromptSubmit、Stop 或 Codex 原生日志，与 sessions、workflow 事件和终端比对。首回合完成只触发一次审查。若有首次信任提示只确认测试目录。
3. 在工作台补充合成约束至至少三轮，关闭并恢复主会话，询问该草稿的独立标记。核对原生 ID、转录路径及回答。标记 done，核对提炼来源为原会话、Lesson 审查与入库。对独立草稿分别运行 `spechub agent <slug>`、`spechub claude <slug>`、`spechub codex <slug>` 及 `spechub verify run <slug> --verify demo:smoke --note smoke-marker`（替换实际 slug）。检查启动参数、工作目录、标记和 Verify 独立绑定。Verify 启动提示应包含标题、规范路径、备注和报告路径，正文由 Agent 读取。这里仅测试启动入口，禁止委派本轮验证。
4. 保留脱敏事件、截图、ID、审查次数和实际响应来源，停止会话与服务，确认端口和子进程释放。未获准实调、Hook 缺失或无法恢复均记录对应阻塞或失败。

## B24 Windows 桌面人工验收

默认使用一次性 Windows 用户并确认桌面未重定向到真实用户。经用户明确授权可在当前桌面执行，保留数据、偏好、WebView2 用户目录和进程隔离。系统可能保留最近打开记录。安装待验版本、WebView2 和文档关联程序，先检查 PATH 中的 spechub 和 spechub-desktop 均属于测试环境。以下使用独立 PowerShell。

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
from spec_hub.workbench import desktop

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

### 原生窗口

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

## distill

```powershell
# B23 授权 Claude 后台提炼及目录索引
python -m pytest verify/e2e/test_distill_e2e.py::test_real_headless_claude_distills_lesson_and_indexes_into_catalog -v -ra
```

按节点保留命令、退出码、日志及相关截图或文件，汇总到本次根 report.md。核对 [分支预期](e2e/coverage.md#页面操作分支与预期)。检查夹具关闭浏览器、服务、监听端口和子进程，仅清理本次临时资源。失败、漏跑、所需环境或证据缺失立即停止提交和发布。
