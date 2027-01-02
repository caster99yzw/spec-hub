# Spec Hub

CLI-First 垂直 Spec 生命周期管理、支持 Claude Code 和 OpenAI Codex 的多会话桌面工作台与声明式生命周期插件系统。

> 仓库版本 **v0.13.1** · 对应工具版本 **v0.13.1** · 版本日期 **2027-01-02**

## 查看仓库与工具版本

| 要确认的内容 | 查看方式 | 版本来源 |
| --- | --- | --- |
| 当前检出的源码准备构建哪个版本 | 在仓库根目录运行 `spechub version`，查看 `Repository` | `pyproject.toml` 的 `[project].version`，也决定安装包版本 |
| 当前终端实际运行哪个工具 | 任意目录运行 `spechub --version`，或查看 `spechub version` 的 `Tool` | 当前命令加载的 `spec_hub/__init__.py` 中的 `__version__` 和 `__release_date__` |
| 已启动的工作台运行哪个版本 | 查看工作台版本标识或请求 `GET /api/health` | 服务进程启动时加载的工具版本，CLI 和桌面端共用同一套版本号 |

在仓库根目录运行 `spechub version --json` 可供脚本比较两个版本。以下是版本一致时的输出。

```json
{"tool_version": "0.13.1", "release_date": "2027-01-02", "repo_version": "0.13.1"}
```

命令只检查当前目录的 `pyproject.toml`。目录中没有该文件或项目名不是 `spec-hub` 时，仓库版本显示为 `N/A`，JSON 中为 `null`。版本不同仍返回成功，脚本应自行比较两个字段。要定位具体源码提交，另用 `git rev-parse --short HEAD`。

## 设计边界与脱敏约束

- **仅保留通用实现**：本仓库作为独立、通用的 Spec 管理工具，严禁包含任何特定公司/团队的内部系统逻辑、业务项目名、内部域名、工单字段、私有代理配置、本机绝对路径或凭据等敏感内容。
- **外部扩展完全隔离**：所有外部工单系统同步、本地代理环境注入及业务定制能力，均通过声明式 `plugin.json` 外部插件挂载；运行数据与已安装插件注册表严格隔离在 `.gitignore` 排除的 `data/` 目录下，不污染核心源码。

## 安装与桌面入口

使用 Python 3.11+。重新安装前先保存工作并退出该环境的工作台和 CLI，避免 Windows 锁定启动程序。Windows 开发机在仓库根目录执行以下 PowerShell 命令。

```powershell
.\scripts\install.ps1 -Dev
spechub version --json
spechub install-shortcut  # 可选，生成桌面快捷方式
```

[安装脚本](scripts/install.ps1) 默认以 **editable 模式** 安装，直接指向脚本所在仓库。加 `-Dev` 会一并安装测试和打包依赖，等价于 `python -m pip install -e ".[dev]"`。默认使用 PATH 中的 Python，可用 `-Python .\.venv\Scripts\python.exe` 指定已有虚拟环境。脚本会核对实际导入路径和包版本。

- **开发机**每次启动 CLI 都加载开发目录中的代码。拉取源码后重启已运行的工作台。版本、依赖、入口或仓库位置变化后，重新执行安装脚本。用 `python -m pip show spec-hub` 查看 `Editable project location`。
- **发布包用户**可用 `python -m pip install --upgrade <wheel文件路径>` 安装固定版本。请使用独立环境，避免覆盖开发机的 editable 安装。
- **命令找不到或版本不一致时**，用 `Get-Command spechub -All` 核对 PATH。激活目标环境或将其 Scripts 目录加入 PATH 后，可在任意目录启动 `spechub` 和 Windows 桌面入口 `spechub-desktop`。

## 工作台外观与阶段操作

Windows 任务栏使用独立的 Spec Hub 图标。若仍显示 Python 图标，先核对启动环境并重开工作台。只有旧固定项异常时，仅取消该项并从正确窗口重新固定。桌面快捷方式指向错误时，备份该快捷方式后在目标环境重新运行 `spechub install-shortcut`。图标文件损坏时工作台仍可启动，恢复当前安装中的 `spec_hub_web/spechub.ico` 后重开。

关闭仍在运行的会话或验证页签前，工作台会请你确认是否停止任务。已退出的页签可直接关闭。只想暂时隐藏终端时，用顶栏的终端开关。

左下角 **设置 → 外观** 可切换全浅色（默认）与柔和深色，即时生效，无需保存 Agent 配置。浏览器按同源在本机保存 `spechub.appearance`。禁用存储时选择仅在当前页面生效。桌面端更换端口或临时用户目录后可能恢复默认值。

起草时先用真实操作核对需求，保留关键取舍、失败恢复和交互稿。小需求可以只写一个阶段和一条结果型 TODO。仅讨论、部分保存或无法开工时，Agent 用末行单独的 `[TASK:pending]` 表示本轮不送审。此标记仅用于起草或实施，不能跳过已启动的审查。

工作台定稿时核对草稿正文和工作流版本。确认期间有改动时，先核对更新后的内容再保存。归档条件未满足时，阶段栏显示原因。可强制归档时，从 **查看结果 → 查看强制归档后果** 核对保留的缺口并决定是否继续。

保存后，定稿和旧的 `saved` 记录都归入 **开发中**，内部保留 `saved` 表示待开工。只有点击 **开始执行** 后，工作台会保留打开的草稿供回看，并以原 Agent 配置启动独立实施会话。已有实施会话会继续使用。若旧任务显示开发中却仍在草稿终端，先核对是否已开工，再用 **启动实施会话** 恢复。调用派发接口恢复误派阶段时，必须同时传入当前工作流 `version`、`repeat: true` 和核对过的 `recover_session_id`。会话变化后需重新核对。

默认一次只执行一个阶段。点击 **查看结果**，可查看当前 TODO、必验结果和可选观察。若还有下一阶段，可在这里查看具体目标并确认安排，通过前可在阶段栏撤回。暂停、换会话或修改阶段目标后需重新安排。主会话单独输入“继续”“继续吧”或“继续执行”只接续原任务，带问号的追问不恢复工作流。指令送达不明时，先到主会话确认是否已执行，避免重发。

主会话可单独写一行 `[进度] 正在补查交接`，按 `[必验通过] 接单 | 验证报告路径` 或 `[可选未验证] 桌面缩放 | 当前环境缺少桌面` 报告检查。补验沿用同一阶段、同一名称。必验失败或未验证时从 **查看选择** 进入，可等待补验或先看调整建议。只有确认调整范围才会移出本阶段必验，原结果保留在工作流记录、复审提示和归档结果中，不改变全局偏好。

阶段栏只读，标记当前阶段和 TODO 进度。执行按钮显示工作流确定的目标阶段。送达不明时先核对主会话。审查受阻时可用“定位到会话”返回已关联的后台主会话，定位不会重新派发。

## 选择 Agent、模型和 Effort

1. 在运行工作台的环境中安装并登录所需 CLI，用 `codex --version` 或 `claude --version` 检查 PATH。两者都通过 ConPTY 嵌入原生交互终端。Codex 已在 CLI 0.180.0 验证。
2. 打开工作台左下角的 **设置**，进入 **Agent 设置**。选择全局默认 Agent、模型和推理强度（Effort）。模型留空、Effort 选“默认”时跟随 CLI 配置。Codex 可刷新模型目录，选中具体模型后按它支持的档位选择。目录可见不保证账号有调用权限。Claude 可输入自定义模型名，模型及档位需由本机 CLI 支持。
3. 展开 **按会话类型覆盖默认设置**，只调整有特殊需求的行。例如全局选 Codex 和 High，Verify 只改为 Low，Lesson 单独选 Claude Code、Sonnet 和 Medium。点击 **保存设置**。新建草稿时可在“本次会话”临时覆盖，不改变默认值。

| 配置行 | 使用这套配置的操作 |
| --- | --- |
| Spec 主会话 | 新建、自动接单、修订、Spec Review、Coding、各 Phase 的 Review 与返工 |
| Lesson 提炼 | 归档后后台提炼与自检，以及命令行后台提炼 |
| Verify 验证 | 每个验证页签 |
| Archive 归档 | 审查、测试、本地提交和发布构建的独立终端 |
| Chat 聊天 | 独立对话页签 |
| Reviewer 人设 | 维护工程偏好和提示词，不参与主会话的自动 Review |
| 语义增强 | 独立的增强页签 |

**配置按会话生效。** 新会话按本次选择、会话类型、全局默认、CLI 默认的顺序取值。显式切换 Agent 时使用对应 Agent 的设置。修改默认值不影响运行中的会话。自动 Review、返工、后续 Phase 继续使用同一主会话，不另起审查进程。

- **恢复或切换**。工作台恢复时使用该工作目录和会话类型最近保存的绑定。Claude 用原会话 UUID，Codex 用线程 ID。要换 Agent，先结束主会话，再点 **新主会话**。旧记录保留，新的 Agent 不会获得旧会话的原生上下文。Chat 和语义增强页签每次新建。
- **终端操作**。直接在 Claude Code 或 Codex 终端输入，使用原生快捷键、斜杠命令和审批界面。首次使用请按 CLI 提示登录并确认项目权限。Codex 可用 `/model` 切换当前会话模型。工作台只在读取模型列表时调用 `codex app-server`。
- **阶段派发**。保存只定稿。“开始执行”和阶段栏使用同一个派发操作，优先使用空闲主会话。已有派发记录时请先核对终端输入，再决定是否重新执行。审查、升级、轮次耗尽和中断期间请在原会话处理，重连不会补发。
- **暂停与继续**。在阶段栏暂停后可以问进度和改文件。继续时先核对外部操作和工作区变化，保留用户修改。暂停前在复核的任务沿用原轮次。达到上限后，按剩余工作选择继续复核一次或继续整改。只差复核时写 `[NEXT_CMD] 仅复核：<复核范围>`，仍需改动时直接写整改事项。普通追问不会重置预算。等待人工确认时，普通“继续”不能解除门禁。明确要求“继续整改”才重新开始阶段内整改，已拦截的指令不会被重发。
- **自动 Review**。Claude 通过 Hooks、Codex 通过本地会话日志（`CODEX_HOME/sessions`，默认 `~/.codex/sessions`）识别回合结束。工作台会忽略转录路径指向 `.claude/projects` 下其他项目的 Claude Hook。请保持同一线程，使用工作台新建或恢复会话。禁用日志或在终端内切换线程会影响自动 Review 和恢复。
- **数据与兼容性**。设置和绑定保存在当前数据目录的 SQLite 中，Codex 提炼直接读取 CLI 的本地会话记录，不改动 CLI 全局配置。未保存设置时，有 Claude 历史或已安装 Claude 的环境优先使用 Claude，仅检测到 Codex 的新环境默认用 Codex。已有 Claude 会话可继续恢复。缺少原 CLI 时需重新安装或显式新建会话。
- **接口**。`GET /api/agents` 返回 CLI 检测结果和设置，`PUT /api/agents` 接收完整的 `settings` 对象，`GET /api/agents/codex/models` 读取本机模型目录。设置只保存 Agent、模型和 Effort，不保存登录凭据。

## 业务目录结构

```text
spec-hub/
├── spec_hub_web/  # 浏览器入口、样式与图标
│   ├── core/      # HTTP、WebSocket、共享选择状态与页面工具
│   ├── features/  # 工作区、终端、刷新调度与业务模块
│   └── vendor/    # 离线 xterm.js 和 marked
├── spec_hub/
│   ├── app.py        # 创建工作台，装配服务、API、静态资源和进程生命周期
│   ├── config.py     # 数据路径、环境覆盖和内置资产位置
│   ├── database.py   # SQLite 连接、迁移与 FTS5 索引
│   ├── cli/          # spechub 和 python -m spec_hub.cli 共用命令入口
│   ├── api/          # HTTP 请求、响应及终端 WebSocket
│   ├── core/         # 项目、文档、工作流、审查、验证、提炼、接单、插件与归档
│   ├── runtime/      # 会话、PTY、Claude、Codex、Git 和桌面窗口
│   └── assets/       # prompts/、preferences/ 与 archive.md
├── scripts/          # Windows editable 安装、发布检查和构建
├── tests/            # 单元测试（快速、逻辑正确，使用进程内 FakeGit / FakePtyProcess）
├── verify/           # Spec Hub 自身常驻 E2E 验证规范与 Playwright + ConPTY 脚本（日常 pytest 不执行）
└── data/             # 运行期数据（.gitignore 排除，不污染核心源码）
```

命令行和 HTTP 路由共用 core 中的业务操作。工作流决策只读取状态与事件，由 workflow_actions 执行会话操作。runtime 不导入业务模块，插件提供的会话环境由 app.py 注入。桌面入口按需创建工作台，普通 CLI 命令不会加载 Web 服务或启动后台线程。

工作台工厂为 `spec_hub.app.create_app`。修改桌面入口后须在对应 Python 环境重新安装并重启工作台。子会话继承 `SPECHUB_DATA_DIR` 和 `SPECHUB_PREFERENCES_DIR`，使用内置偏好时应指向当前安装的 `spec_hub/assets/preferences`。若父会话传入的包内目录及其一级项目目录均无偏好 Markdown 文件，子进程使用当前内置偏好。包外自定义目录可通过 `spechub pref list --json` 检查加载结果。

## CLI-First 确定性原语

`spechub` 和 `python -m spec_hub.cli` 共用参数、输出和退出码。普通命令无需加载工作台。除 `ui` 和 `desktop` 外，以下子命令支持 `--json`。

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
  - `spechub catalog [--kind all|spec|lesson] [--project P] [--query Q] [--path PATH] [--compact]`
- **会话与 Lesson**
  - `spechub sessions <slug>`
  - `spechub lesson list [--project P] [--status S]` / `spechub lesson show <ref> [--no-content]`
  - `spechub lesson distill <slug> [--session ID] [--force]` 执行后台提炼，`--json` 仅改变输出格式
- **阶段与 TODO**
  - `spechub phases <slug> [--json]`
  - `spechub todo check|uncheck <slug> <phase> <index>`
- **生命周期（草稿 → 开发中（待开工 / 执行中） → 归档）**
  - `spechub new <slug> --project <P> [--title "..."]`
  - `spechub register <file> --project <P>`
  - `spechub move <slug> --project <P> [--no-hooks]`
  - `spechub status <slug> <draft|saved|in_progress|done>`
  - `spechub archive <slug> [--no-hooks]`
- **快捷操作与桌面工作台**
  - `spechub open-dir <slug>` / `spechub open-doc <slug>`
  - `spechub agent <slug> [--phase P1] [--model MODEL] [--effort LEVEL]` 按主会话配置启动原生 CLI，附加 `--json` 只预览提示词和配置
  - `spechub codex <slug>` 和 `spechub claude <slug>` 显式选择 CLI，支持相同参数。工作台自动 Review 需从桌面或 Web 工作台启动
  - `spechub create-session --project <P> [--query "..."]`
  - `spechub ui [--port 8770]` / `spechub desktop` / `spechub install-shortcut`
- **仓库级常驻验证（Verify）**
  - `spechub verify list [--project P1,P2] [--json]`
  - `spechub verify run <slug> --verify <project>:<name> [--changed-projects P1,P2] [--note "..."] [--print-prompt] [--json]`
  - CLI 和工作台按当前 Spec 所属工作区解析案例和变更项目，支持未单独登记的 `.xbd/repos/*` 和 `.gitmodules` 子仓，工作区外按登记名称查找。若所选名称在工作区内对应多个仓库，整批请求会在启动前被拒绝。未指定变更项目时默认使用 Spec 所属项目。
  - `--print-prompt` 或 `--json` 只预览，不分配目录或启动 Agent。实启时在目标仓的 `outputs/verify/` 下独占本次目录，通过 `SPECHUB_VERIFY_OUTPUT_DIR` 传给 Agent，报告写入 `report.md`。CLI 直接执行不登记页签。工作台托管运行另存 `terminal.log`，主动关闭后不再恢复。Stop 放行不代表验证通过。
- **工程偏好与三域 Review（Spec / Coding / Lesson）**
  - `spechub pref context <slug> --scope spec|coding|lesson [--json]` 按文档所属项目查看内置摘要和当前生效的 Reviewer 判断、来源与例外。
  - `spechub pref suggest <slug> --scope spec|coding|lesson --topic <主题键> --evidence <脱敏依据> --previous <原判断> --rule <建议> --exception <反例> [--conflict <冲突及损失>]` 只登记建议。同一项目、阶段、主题和依据复用原决定。先核对已有偏好及送达情况，单次例外不提议。
  - 在「Reviewer 人设」右上角打开「偏好建议」，集中查看所有项目的待确认和已暂缓建议。数字为待处理总数，已采用、拒绝或撤销的建议可在「已处理」中回看。核对前后差异和当前工程偏好原文，修改措辞及反例、选择范围后确认，也可暂缓、拒绝、修订或撤销。默认限来源项目，全局会分享判断和反例。相同阶段与主题的项目决定优先。决定与依据保存在当前数据目录的数据库中，不改写内置文件。更新冲突时刷新重核，建议不阻塞归档。
  - 新建与恢复会话按当前阶段提供依据。Claude 的提交钩子会重新读取，运行中的 Codex 通过上面的 context 命令重新核对。「查看结果」展示当前适用项，实际采用情况需结合交付结果判断。
  - `spechub pref list [--project <name>] [--scope spec|coding|lesson|all] [--json]`
  - `spechub review prompt <spec|coding|lesson> <slug> [--phase <P1>] [--round N] [--series ID] [--json]`
  - Spec 首轮通读，Coding 首轮覆盖本阶段。仅实际变化、新证据或未解决的具体问题触发后续复核。工作流复审仅在同一主会话、原生线程和基线均可核实时复用未变材料，复核遗留问题、上轮开始以来的变化及受影响路径。会话或线程变化、README（含子目录）、偏好、模板或历史材料变化，以及无法还原差异时完整复读，轮次预算不重置。Spec 和 Lesson 脱离工作流时按全面审查处理。
  - Coding Review 测试前说明复用证据、定向检查与理由。仅用户要求、影响扩大无法定向覆盖或基线失效无法局部重建时可全量回归，执行前说明原因。
  - 工作流自动提供阶段与轮次。手动审查用 `spechub review prompt coding <slug> --phase P1 --round 1 --series demo-01`，同组递增轮次，新一组换 ID。非工作流下省略轮次和组名仅预览。每轮首次读取固定 SQLite 基线，同轮重读不覆盖。Git 忽略文件与外部环境需单独核对。
  - 回复前运行 `spechub review record <slug> --phase P1 --round 1 --issues "修订路径及遗留问题" --evidence "检查命令、结果及证据路径"`，手动审查附同一 `--series ID`。记录不含凭据。缺失基线或证据时先定向重建。
  - 偏好源码真源位于 `spec_hub/assets/preferences/pref-*.md`（支持 `spec_hub/assets/preferences/<project>/*.md` 项目级 overlay）；工作台由单一持久化 `WorkflowStore`（纯函数 Reducer + SQLite 事件流）驱动阶段内审查和 Lesson 自检。完整交付用 `[TASK:review]` 送审，单次保存和进度答复不触发送审（默认轮次上限：Spec 2 轮 / Coding 每 Phase 3 轮，回复末行输出 `[TASK:passed]` / `[TASK:review]` / `[TASK:escalated]` 驱动状态流转，本轮修改过文件时必须复审，若已达轮次上限则停在 `max_rounds` 等待人工介入，不能自行通过或推进 Phase），跨阶段与修改 Skill/Preference 一律留给 L2 人工确认，左下角「Reviewer 人设」入口专门以 `spec-hub` 为 `cwd` 迭代人设与内置 Prompt/Skill。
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

## 工作台归档与发布

归档前检查登记的源文档。文件已被外部工具移至项目的 `.claude/spec/archive/` 时，尝试按文件名或 slug 找回。两处都缺失时，CLI 返回非零退出码，工作台归档接口返回 404，保留原状态且不发起发布。

开发中的 Spec 完成全部阶段 TODO、解决必验缺口并通过阶段审查后，点击 **归档**。确认前核对项目、实际仓库、交付结果和未验项。仅归档与强制归档均不触发发布。远端已核验但本地归档失败时，重试会先复查远端，一致时仅补做本地归档。核对弹窗中的 origin 地址和当前分支，选择一种策略。点击确认按钮只授权所选范围。工作台会为同一项目、分支和远端记住上次使用的策略。

| 选择 | 执行内容 |
| --- | --- |
| 提交、构建、打标签并推送 | Agent 审查代码、文档和测试，按项目规范更新版本、执行测试、提交和构建。工作台核对 HEAD、创建附注标签 `vX.Y.Z`，一次推送分支与标签并校验远端 |
| 提交并推送 | 审查、测试、提交并推送当前分支，跳过版本发布与标签 |
| 仅本地提交 | 核验后提交并归档，不创建标签、不推送。归档后可选择 **接续发布**，复用原提交并补验，不重复归档或提炼 |
| 仅归档 | 保留原归档操作，适用于非 Git 项目或不需要推送的交付 |

**归档中** 是后台任务分组。可切换到其他 Spec 继续工作，保持工作台运行即可。打开原 Spec 的「归档」终端可查看审查、测试、构建结果及权限请求。归档 Agent 读取 Spec 和可用的开发记录、工作流、Review、Verify 路径。可在 **Agent 设置 → 按会话类型覆盖默认设置 → Archive 归档** 选择模型和 Effort。通用规则见 [归档执行规范](spec_hub/assets/archive.md)，项目补充要求可写入数据目录下的 `archives/<项目名>.md`。

在原归档终端可输入「改到 master，先只在本地提交，别推送」「提交并推送」或「打标签推送」。工作台只从绑定会话的用户输入更新目标。目标分支须已存在且与起点一致或已指向交付提交。无需切换工作区，提交保留在当前分支，并将未被其他工作区占用的目标分支快进至该提交。分叉或授权不清时暂停。普通「继续」不增加权限。外部会话已经归档时，点 **核对外部交付**，或在原归档终端输入“继续”。有归档前后正文指纹时需同时匹配。工作台只读取本地与远端实际引用，匹配后补记旧任务结果。

**失败恢复**。审核、构建、推送或远端核验失败时，Spec 保持开发中，侧栏显示「等待处理」。修复后点 **继续归档**。已记录的审核提交会在原任务中复用，策略变化时补做相应验证，不重复提交或覆盖标签。强制归档保留未勾选的 TODO 和未验项，不将其计为完成。中断后首次打开工作台会保留任务，须手动继续。Git 推送和本地归档不能跨系统回滚，若推送成功后本地归档失败，重试会先检查远端是否已一致。

发布要求项目根目录就是仓库根目录，origin 有唯一且相同的读写地址，远端支持原子推送。每次任务只接受起始提交或其直接后继的一个新提交，工作区须干净。远端已有分支须位于起始提交或目标提交。发布不强推、不上传 PyPI 或 GitHub Release 附件。测试与构建由 Agent 按项目规范执行并报告，工作台独立检查 Git 状态和远端引用。确认成功后执行正式归档并排队提炼 Lesson。强制归档、自动接单和 `spechub archive <slug>` 不会发起推送。

## 后台提炼

工作台合并来源会话并持久化进度。首次载入列表时恢复未完成任务，主动暂停保持暂停。短暂故障最多自动重试两次，持续失败可在来源 Spec 查看原因并重试。自检通过后回复末行写 `[TASK:passed]`，正文保存到「教训」，不派发独立 Review。确认无增量时保持占位稿不变，仅回复 `NO_LESSON`。来源不可读或正文已有修改时保留现场。提炼不会撤销归档或重做发布。CLI 的 `review prompt lesson` 仍可手动使用。

## 生命周期 Plugin / Hook 协议

Git 安装先在独立目录验证清单及 Hook 入口，再替换同名的已登记 Git 插件。名称须为单个目录名，不能使用保留的 `.staging-` 前缀。遇到未登记的同名目录时停止安装，请先核对其来源和内容。

Windows 短暂文件锁会自动重试。插件目录或注册表仍被占用或缺少写权限时，安装接口返回 409，CLI 非零退出。

- 提示“未能回滚”时，注册表可能仍指向暂时不可用的目录。保留提示中数据目录下的 `plugins/.staging-…/previous` 旧副本。解除占用并核对注册表和目标目录后再恢复，避免覆盖已有文件。
- 提示“已安装，但暂存目录清理失败”时，新版本已生效。核对注册表后再清理提示中的暂存目录。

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

- **前端缓存版本同步**：修改 `spec_hub_web/` 下的 JavaScript 时，同步递增 `index.html` 中 `app.js` 与所有本地模块 import 的 `?v=`，确保同一个模块只加载一个版本。修改 `style.css` 时单独递增其入口版本。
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

1. 运行 `python -m pytest -q -rs`，核对源码、包配置和 README 版本。再单独运行 [隔离发布验证](verify/archive-e2e.md) 中的 `TestArchiveRelease`，仅使用临时工作仓和本地裸仓。检查跳过的用例是否影响本次发布。
2. 运行 `python -m build`，生成源码包和 wheel。
3. 在专用环境 `.venv/release-check` 安装 wheel 并执行 `pip check`。离开仓库根目录验证 `--version`，再回到根目录核对工具版本、仓库版本和日期。该环境仅供验包，脚本会重新安装其中的依赖。
4. 将 wheel、源码包和校验文件 `SHA256SUMS` 放在 `dist/vX.Y.Z/`。仅分发本次成功验证且列在校验文件中的产物。

日常只收集 `tests/`。安装 dev 依赖、Playwright 浏览器，使用 Windows、Git、ConPTY 和独立短路径。按 Spec、实际 diff 和调用方从以下入口选场景，同一次命令合并并去重。每次执行前在 PowerShell 设置 `$env:SPECHUB_VERIFY_OUTPUT_DIR = Join-Path $PWD ("outputs/verify/" + [guid]::NewGuid().ToString("N").Substring(0,8))`。

| 入口 | 适用改动 |
|---|---|
| [项目与文档](verify/assets-e2e.md) | 登记、移动、检索、TODO |
| [工作台](verify/workbench-e2e.md) | 终端、Agent 设置、验证页签与隔离 |
| [审查](verify/workflow-e2e.md) | 人设、三域、回放、经验回流 |
| [集成](verify/integration-e2e.md) | 插件与接单 |
| [归档](verify/archive-e2e.md) | 本地同步、Git 发布与恢复 |
| [环境专项](verify/environment-e2e.md) | 本地 Agent 模拟响应与桌面 |

接单变更按影响面选下面一行。失败、漏跑、关键证据缺失或所需授权不足时停止提交和发布。选跑结论只覆盖所选范围，单测、相关 lint、构建和验包要求照常执行。

```powershell
python -m pytest verify/e2e/test_intake_e2e.py -v -ra
python -m pytest verify/e2e/test_intake_e2e.py verify/e2e/test_plugins_e2e.py -v -ra
python -m pytest verify/e2e/test_intake_e2e.py verify/e2e/test_plugins_e2e.py verify/e2e/test_archive_local_e2e.py -v -ra
```

明确要求全量、影响面无法界定或发布验收要求时，按 [全量步骤与覆盖索引](verify/e2e/coverage.md) 核对清单、执行 `python -m pytest verify/e2e/ -v -ra` 并单独记录人工专项。Agent 功能测试只使用隔离配置、离线探针和本地模拟响应。开发、Review、归档和发布验收均不做 Claude Code 或 Codex 的账号认证、在线模型实测或跨 Agent 实测，不将这些项目列为缺口、跳过项或待补任务。全量通过要求零失败、零跳过。

`-CheckOnly` 仅验证和打包，不创建标签。涉及工作台、终端或自动流程的发布验收还须在验包后，从源码目录外运行验包环境的 `.venv/release-check/Scripts/spechub.exe --data-dir <隔离目录> ui --port 18763 --no-browser`（使用绝对路径及空闲端口）。保存首页截图、`/api/health` 原文，与 `version --json` 对照版本、日期与数据路径，关闭后检查监听及子进程释放。

Windows 可在构建后运行 `.venv/Scripts/python -m pytest verify/e2e/check_wheel.py -v`，使用仓外临时工作目录、Chromium 和本地 Agent 探针检查验包环境的工作台、模板及新建与恢复会话的 Hook。该检查需要 E2E 依赖，须显式指定文件。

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
