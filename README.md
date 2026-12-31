# Spec Hub

CLI-First 垂直 Spec 生命周期管理、原生桌面多并发 Claude CLI 工作台与声明式生命周期插件系统。

> 仓库版本 **v0.7.0** · 对应工具版本 **v0.7.0** · 版本日期 **2026-12-31**

## 查看仓库与工具版本

| 要确认的内容 | 查看方式 | 版本来源 |
| --- | --- | --- |
| 当前检出的源码准备构建哪个版本 | 在仓库根目录运行 `spechub version`，查看 `Repository` | `pyproject.toml` 的 `[project].version`，也决定安装包版本 |
| 当前终端实际运行哪个工具 | 任意目录运行 `spechub --version`，或查看 `spechub version` 的 `Tool` | 当前命令加载的 `spec_hub/__init__.py` 中的 `__version__` 和 `__release_date__` |
| 已启动的工作台运行哪个版本 | 查看工作台版本标识或请求 `GET /api/health` | 服务进程启动时加载的工具版本，CLI 和桌面端共用同一套版本号 |

在仓库根目录运行 `spechub version --json` 可供脚本比较两个版本。以下是版本一致时的输出。

```json
{"tool_version": "0.7.0", "release_date": "2026-12-31", "repo_version": "0.7.0"}
```

命令只检查当前目录的 `pyproject.toml`。目录中没有该文件或项目名不是 `spec-hub` 时，仓库版本显示为 `N/A`，JSON 中为 `null`。版本不同仍返回成功，脚本应自行比较两个字段。要定位具体源码提交，另用 `git rev-parse --short HEAD`。

## 设计边界与脱敏约束

- **仅保留通用实现**：本仓库作为独立、通用的 Spec 管理工具，严禁包含任何特定公司/团队的内部系统逻辑、业务项目名、内部域名、工单字段、私有代理配置、本机绝对路径或凭据等敏感内容。
- **外部扩展完全隔离**：所有外部工单系统同步、本地代理环境注入及业务定制能力，均通过声明式 `plugin.json` 外部插件挂载；运行数据与已安装插件注册表严格隔离在 `.gitignore` 排除的 `data/` 目录下，不污染核心源码。

## 安装与桌面入口

使用 Python 3.11+。Windows 开发机在仓库根目录执行以下 PowerShell 命令。

```powershell
.\scripts\install.ps1 -Dev
spechub version --json
spechub install-shortcut  # 可选，生成桌面快捷方式
```

[安装脚本](scripts/install.ps1) 默认以 **editable 模式** 安装，直接指向脚本所在仓库。加 `-Dev` 会一并安装测试和打包依赖，等价于 `python -m pip install -e ".[dev]"`。默认使用 PATH 中的 Python，可用 `-Python .\.venv\Scripts\python.exe` 指定已有虚拟环境。脚本会核对实际导入路径和包版本。

- **开发机**每次启动 CLI 都加载开发目录中的代码。拉取源码后重启已运行的工作台。版本、依赖、入口或仓库位置变化后，重新执行安装脚本。用 `python -m pip show spec-hub` 查看 `Editable project location`。
- **发布包用户**可用 `python -m pip install --upgrade <wheel文件路径>` 安装固定版本。请使用独立环境，避免覆盖开发机的 editable 安装。
- **命令找不到或版本不一致时**，用 `Get-Command spechub -All` 核对 PATH。激活目标环境或将其 Scripts 目录加入 PATH 后，可在任意目录启动 `spechub` 和 Windows 桌面入口 `spechub-desktop`。

## 业务目录结构

```text
spec-hub/
├── spec_hub/
│   ├── projects/     # 项目工作区注册、删除与存量 .claude/spec/ 导入
│   ├── specs/        # Spec Markdown 文档解析/规范化写回、FTS5 检索仓储与生命周期服务
│   ├── workflow/     # 单一状态源 WorkflowStore（纯函数 Reducer + SQLite 事件流回放 + 三域轮次预算）
│   ├── reviews/      # 工程偏好源码真源（spec_hub/reviews/preferences/）、项目 overlay 与作用域过滤
│   ├── verifies/     # 仓库级常驻 verify/*.md 扫描、递归子仓 Git Diff 检测与产物目录管理
│   ├── workbench/    # 127.0.0.1 双栏工作台、pywebview 桌面壳、多页签 ConPTY 会话、L1 自动 Review 闭环与离线静态资源
│   ├── plugins/      # 声明式 plugin.json 清单、插件安装/卸载/作用域与生命周期 Hook 调度
│   ├── intake/       # 极简 SQLite 接单池与工作台托管自动接单 Daemon（Pull-Only 插件解耦）
│   ├── storage/      # data/ 目录解析与 SQLite + FTS5 trigram 迁移管理
│   └── cli.py        # 全局 CLI `spechub`（全命令支持 `--json`）
├── scripts/          # Windows editable 安装、发布检查和构建
├── tests/            # 单元测试（快速、逻辑正确，使用进程内 FakeGit / FakePtyProcess）
├── verify/           # Spec Hub 自身常驻 E2E 验证规范与 Playwright + ConPTY 脚本（日常 pytest 不执行）
└── data/             # 运行期数据（.gitignore 排除，不污染核心源码）
```

## CLI-First 确定性原语（所有命令支持 `--json`）

- **版本查询** — `spechub version [--json]`，简短输出用 `spechub --version`
- **项目管理**
  - `spechub project add <name> <root_path>`
  - `spechub project list`
  - `spechub project remove <name>`
  - `spechub project import-specs <name>`（活跃文档只读 `linked`，历史归档统一复制到中心 `data/archive/<project>/`）
- **检索与查看**
  - `spechub search <query> [--project P] [--status S] [--limit N] [--json]`
  - `spechub list [--project P] [--status S] [--json]`
  - `spechub show <slug> [--json]`
- **阶段与 TODO**
  - `spechub phases <slug> [--json]`
  - `spechub todo check|uncheck <slug> <phase> <index>`
- **生命周期（草稿 → 创建 → 开发中 → 归档）**
  - `spechub new <slug> --project <P> [--title "..."]`
  - `spechub register <file> --project <P>`
  - `spechub move <slug> --project <P> [--no-hooks]`
  - `spechub status <slug> <draft|saved|in_progress|done>`
  - `spechub archive <slug> [--no-hooks]`
- **快捷操作与桌面工作台**
  - `spechub open-dir <slug>` / `spechub open-doc <slug>`
  - `spechub claude <slug> [--phase P1]`
  - `spechub create-session --project <P> [--query "..."]`
  - `spechub ui [--port 8770]` / `spechub desktop` / `spechub install-shortcut`
- **仓库级常驻验证（Verify）**
  - `spechub verify list [--project P1,P2] [--json]`
  - `spechub verify run <slug> --verify <project>:<name> [--changed-projects P1,P2] [--note "..."] [--print-prompt] [--json]`
- **工程偏好与三域 Review（Spec / Coding / Lesson）**
  - `spechub pref list [--project <name>] [--scope spec|coding|lesson|all] [--json]`
  - `spechub review prompt <spec|coding|lesson> <slug> [--phase <P1>] [--json]`
  - 偏好源码真源位于 `spec_hub/reviews/preferences/pref-*.md`（支持 `spec_hub/reviews/preferences/<project>/*.md` 项目级 overlay）；工作台由单一持久化 `WorkflowStore`（纯函数 Reducer + SQLite 事件流）驱动三域阶段内可见终端自动 Review（默认轮次上限：Spec 2 轮 / Coding 每 Phase 3 轮 / Lesson 2 轮，回复末行输出 `[TASK:passed]` / `[TASK:review]` / `[TASK:escalated]` 驱动状态流转，且本轮修改过文件强制进下一轮复审），跨阶段与修改 Skill/Preference 一律留给 L2 人工确认，左下角「Reviewer 人设」入口专门以 `spec-hub` 为 `cwd` 迭代人设与内置 Prompt/Skill。
- **生命周期插件**
  - `spechub plugin install <local_dir_or_git_url> [--ref R] [--projects P1,P2]`
  - `spechub plugin uninstall <name>`
  - `spechub plugin enable|disable <name>`
  - `spechub plugin scope <name> (--projects P1,P2 | --all)`
  - `spechub plugin list [--json]`
  - `spechub plugin test <name> <event> <slug>`
- **自动接单池（Intake）**
  - `spechub intake list [--status queued|claimed|done|dismissed|error] [--project P] [--json]`
  - `spechub intake pull [--plugin <name>] [--json]`
  - 工作台左下角「接单池」托盘式上弹菜单托管 Daemon 启停、待接单忽略与已接单跳转原生 Spec（不遮挡/切走主工作区）；启动 Daemon 后自动周期拉单并直接取件创建 `draft` Spec、拉起可见终端进入既有起草与 Spec Review 管线（不跨大阶段自动进入编码、不阻塞同项目起草），原生归档/完成 Spec 时单向同步订单为 `done`（严禁自动 `git commit / push / archive`）。

## 生命周期 Plugin / Hook 协议

任意外部目录或 Git 仓库含 `plugin.json` 即为标准插件：

```json
{
  "name": "my-plugin",
  "version": "1.0.0",
  "description": "Custom lifecycle hook",
  "required_env": [],
  "hooks": [
    {
      "event": "after_save",
      "command": ["{python}", "{plugin_dir}/hook.py"],
      "timeout_seconds": 30,
      "on_error": "warn"
    }
  ]
}
```

- 支持事件：`before_save`、`after_save`、`before_status_change`、`after_status_change`、`after_phase_done`、`before_archive`、`after_archive`、`before_session_start`、`intake_pull`、`after_intake_claimed`。
- 通信协议：通过子进程 `stdin` 传入 JSON（`event`, `spec`, `project`, `changes`, `ext_data`），读取 `stdout` JSON（`ok`, `message`, `ext_links: [{label, url}]`, `ext_data: {...}`, `env: {...}` — 其中 `env` 在 `before_session_start` 时注入会话环境，不覆盖已有环境变量）。
- 失败策略：`on_error: "block"` 阻断操作并如实报错；`on_error: "warn"` 记录诊断信息继续执行。
- 隔离性：所有插件登记在 `data/plugins.json`（Git URL 克隆在 `data/plugins/<name>/`），按 `mtime` 热重载，只读 CLI 命令零插件加载开销。

## 开发与交付约定

- **前端缓存版本同步**：改动 `spec_hub/workbench/static/` 下的 `app.js` 或 `style.css` 时，必须同步递增 `index.html` 中对应的 `?v=` 查询参数。
- **生命周期状态单一收口**：涉及 `specs.status` 与工作流状态联动的变更（如 `set_status`、`archive_spec`）必须统一收口在 `SpecService` 内，确保 CLI 与 Web 双入口行为一致。
- **自动化推进边界**：阶段内 L1 自检返工默认在可见终端自动闭环；严禁未经人工确认跨大阶段自动推进（如 `draft -> saved -> in_progress`）。

## 版本规范与发布流程

### 发布账号与 Git 身份

官方仓库为 [caster99yzw/spec-hub](https://github.com/caster99yzw/spec-hub)，发布账号为 **`caster99yzw`**，发布分支为 `master`。维护者首次在本机克隆仓库后，在仓库根目录设置发布署名，并在提交和打标签前核对实际身份及推送地址。

```powershell
git config --local user.name caster99yzw
git config --show-scope --get user.name
git var GIT_AUTHOR_IDENT
git var GIT_COMMITTER_IDENT
git remote get-url --push origin
```

确认用户名显示为 `local` 作用域的 `caster99yzw`，作者和提交者的姓名、邮箱符合预期，推送目标为 `github.com/caster99yzw/spec-hub`。带注释标签默认使用提交者身份。其他贡献者请保留自己的署名。

`--local` 只影响当前克隆，保留全局配置和已有提交、标签。Git 的 `user.name` 只设置署名，GitHub 登录账号由 HTTPS 凭据或 SSH 密钥决定。若需让 GitHub 将提交关联到发布账号，另请核对 `user.email` 是否为该账号已验证的邮箱或其 GitHub 提供的隐私邮箱。

### 版本规则

本项目遵循 [Semantic Versioning](https://semver.org/)（`MAJOR.MINOR.PATCH`）：

- **MAJOR（主版本）**：不兼容的 CLI、数据格式或插件协议破坏性变更。
- **MINOR（次版本）**：向后兼容的新功能、新 CLI 子命令、新 Hook 事件或重要架构升级（如 `0.1.x -> 0.2.0`）。
- **PATCH（修订号）**：向后兼容的 Bug 修复、UI/体验微调与文档优化（如 `0.2.0 -> 0.2.1`）。

### 1. 确定版本并同步文件

每次提交前按上述规则确定版本，低位随高位升级归零。同步修改 `pyproject.toml` 的 `version`、`spec_hub/__init__.py` 的 `__version__` 和 `__release_date__`，以及 README 顶部和 JSON 示例。包版本使用纯数字三段式，Git 标签加 `v` 前缀，日期采用 `YYYY-MM-DD`。变更历史保留在 Git 中。

### 2. 测试、打包与验包

在仓库根目录执行以下 PowerShell 命令。更新版本后先刷新 editable 安装。

```powershell
.\scripts\install.ps1 -Dev
.\scripts\release.ps1 -CheckOnly
```

[发布脚本](scripts/release.ps1) 默认使用当前 Python，也接受 `-Python` 参数。脚本依次执行以下检查，任一步失败即停止。

1. 运行 `python -m pytest -q -rs`，核对源码、包配置和 README 版本。检查跳过的用例是否影响本次发布。
2. 运行 `python -m build`，生成源码包和 wheel。
3. 在专用环境 `.venv/release-check` 安装 wheel 并执行 `pip check`。离开仓库根目录验证 `--version`，再回到根目录核对工具版本、仓库版本和日期。该环境仅供验包，脚本会重新安装其中的依赖。
4. 将 wheel、源码包和校验文件 `SHA256SUMS` 放在 `dist/vX.Y.Z/`。仅分发本次成功验证且列在校验文件中的产物。

`-CheckOnly` 仅验证和打包，不创建标签。日常测试只覆盖 `tests/`。涉及工作台、终端或自动流程时，按 [工作台 E2E 规范](verify/workbench-e2e.md) 准备环境并执行 `python -m pytest verify/e2e/ -v`，再启动验包环境的 `spechub.exe ui` 检查页面和 `/api/health`。

### 3. 正式发布并自动打标签

审核并提交发布改动，确认目标分支及远端，先同步远端标签。正式发布时省略 `-CheckOnly`。

```powershell
git fetch origin --tags
.\scripts\release.ps1
```

正式发布要求工作区干净且本地没有同名标签。脚本重新执行全部检查，确认工作区仍干净、HEAD 未变化后，自动为验过的提交创建带注释的本地标签 `vX.Y.Z`。已有标签不会被覆盖。脚本不代为提交、推送或上传。

### 4. 推送与分发

仅在正式发布成功后执行以下命令，检查标签指向的提交，再推送当前分支和这一个标签。

```powershell
$tag = git describe --exact-match HEAD
git show --no-patch $tag
git push origin HEAD
git push origin "refs/tags/$tag"
```

将本次验证过的 wheel、源码包和 `SHA256SUMS` 随对应标签分发。推送标签不会自动上传到 PyPI。使用者可用 `python -m pip install --upgrade <wheel文件路径>` 安装并复查 `spechub --version`。若需回退，安装上一版已验证的 wheel 并重启工作台，先确认数据格式兼容性。已发布标签保持不变，修复后递增版本重新发布。
