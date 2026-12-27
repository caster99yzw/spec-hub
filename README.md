# Spec Hub (`v0.6.2`)

CLI-First 垂直 Spec 生命周期管理、原生桌面多并发 Claude CLI 工作台与声明式生命周期插件系统。

> 当前版本：**v0.6.2**

## 设计边界与脱敏约束

- **仅保留通用实现**：本仓库作为独立、通用的 Spec 管理工具，严禁包含任何特定公司/团队的内部系统逻辑、业务项目名、内部域名、工单字段、私有代理配置、本机绝对路径或凭据等敏感内容。
- **外部扩展完全隔离**：所有外部工单系统同步、本地代理环境注入及业务定制能力，均通过声明式 `plugin.json` 外部插件挂载；运行数据与已安装插件注册表严格隔离在 `.gitignore` 排除的 `data/` 目录下，不污染核心源码。

## 安装与桌面入口

```bash
# 在仓库根目录安装全局 CLI（包含 spechub 与无黑框桌面入口 spechub-desktop）
pip install .

# 开发模式安装
pip install -e ".[dev]"

# 生成 Windows 桌面快捷方式（直接指向已安装的 spechub-desktop CLI）
spechub install-shortcut
```

安装后全机任意目录可用 `spechub`（CLI）与 `spechub-desktop`（原生桌面窗口）。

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
├── tests/            # 单元测试（快速、逻辑正确，使用进程内 FakeGit / FakePtyProcess）
├── verify/           # Spec Hub 自身常驻 E2E 验证规范与 Playwright + ConPTY 脚本（日常 pytest 不执行）
└── data/             # 运行期数据（.gitignore 排除，不污染核心源码）
```

## CLI-First 确定性原语（所有命令支持 `--json`）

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

## 版本规范（SemVer）

本项目遵循 [Semantic Versioning](https://semver.org/)（`MAJOR.MINOR.PATCH`）：

- **MAJOR（主版本）**：不兼容的 CLI、数据格式或插件协议破坏性变更。
- **MINOR（次版本）**：向后兼容的新功能、新 CLI 子命令、新 Hook 事件或重要架构升级（如 `0.1.x -> 0.2.0`）。
- **PATCH（修订号）**：向后兼容的 Bug 修复、UI/体验微调与文档优化（如 `0.2.0 -> 0.2.1`）。
- 每次提交同步更新 `pyproject.toml`、`spec_hub/__init__.py` 与本 `README.md` 顶部的版本号保持一致；变更历史以 Git commit 为准，不在 README 中重复维护。
