# Antigravity 条款更新与 CLI 接入前置调查

## 问题

2026-12-01 前后 Google 更新了 Antigravity 的附加服务条款与 FAQ。这份记录续查 [2026-10-27](2026-10-27-antigravity-harness.md)、[2026-10-28](2026-10-28-antigravity-api-key-and-smoke.md) 与 [2026-11-05](2026-11-05-antigravity-skill-locations.md) 三份记录，回答两件事：消费者订阅下由黑板驱动 Antigravity CLI（`agy`）的条款障碍是否已经解除；对照 [ADR-023](../decisions/023-harness-integration-principles.md)、[ADR-030](../decisions/030-harness-layer-scope.md) 与 [harness 接入清单](../reference/harness-integration.md)，`agy` CLI 的两条候选通道（`agy acp` 与 `agy -p` / `stream-json`）各自满足哪些能力、还有哪些缺口需要真机探针核实。为即将起草的接入决定与执行计划服务。

## 看了什么

- **厂商的公开文档**（2026-12-02 拉取原文，页面未标统一版本号，变更日志见下）：
  - [Terms of Service](https://antigravity.google/terms)（全文，重点核对第 3、5、6、8 条）与 [FAQ](https://antigravity.google/docs/faq)（全文，含新增的两条第三方工具与 headless 条目）；
  - [Plans](https://antigravity.google/docs/plans)、[Authenticate](https://antigravity.google/docs/install)、[Choose a model](https://antigravity.google/docs/models)、[Get started](https://antigravity.google/docs/getting-started)；
  - Antigravity CLI 文档：[Headless mode](https://antigravity.google/docs/cli/headless)、[Agent Client Protocol (ACP)](https://antigravity.google/docs/cli/acp)、[Other editors (ACP)](https://antigravity.google/docs/ide/extensions/acp)、[CLI commands](https://antigravity.google/docs/cli/reference)、[Choose an execution mode](https://antigravity.google/docs/cli/modes)、[Agent permissions](https://antigravity.google/docs/permissions)、[Terminal sandbox](https://antigravity.google/docs/sandbox)、[MCP](https://antigravity.google/docs/mcp)、[Settings](https://antigravity.google/docs/settings)、[Managing conversations](https://antigravity.google/docs/cli/conversations)、[Model quotas (/usage)](https://antigravity.google/docs/cli/commands/usage)、[Agent skills](https://antigravity.google/docs/skills)、[CLI troubleshooting](https://antigravity.google/docs/cli/troubleshooting)；
  - [Changelog](https://antigravity.google/docs/changelog) 的 `Antigravity CLI` 分节，覆盖 `v1.4.9`（2026-10-28）至 `v1.5.16`（2026-11-24）。
- **本机安装的软件**（2026-12-02 只读观察，未读取凭据文件，未升级软件，未调用模型）：
  - Antigravity CLI `1.4.8`（`~/.local/bin/agy`）：`--version`、`--help`、`agy acp --help`、`agy models --help`；
  - Antigravity App `2.37.0`（macOS）：应用包 `Info.plist` 的 `CFBundleIdentifier` 与 `Contents/` 下带 `agy` 的文件名。
- **第三方包元数据**（2026-12-02）：查询控制台已锁定的 `@lobehub/icons-static-svg@1.95.1` 文件列表。
- **二手材料**：公开报道称此次条款修订约于 2026-12-01 由 Google Antigravity 负责人公布；正文结论均以直接读到的官方原文为准。没有读任何项目的源码。

## 看到的事实

**条款与 FAQ 的变化（厂商自述，与 2026-10-27 相比完全转向）**

- [Terms of Service](https://antigravity.google/terms) 第 6 条明确允许通过受支持接口运行未经修改的 Antigravity harness，原文列举了用第三方 UI 包装（如 ACP）、由另一个 harness 作为工具或子代理调用、以 headless 模式使用 Antigravity CLI，以及通过受支持的定制与扩展机制（自定义代理、MCP、skill、规则、钩子、插件）配置。
- [FAQ](https://antigravity.google/docs/faq) 新增专条点名 `agy -p`：在服务条款下，允许以 headless 模式（`agy -p`）运行未经修改的 Antigravity CLI，包括由另一个 harness 将其作为工具或子代理调用。10 月底读到的“消费者计划下把 `agy` 包进第三方 coding agent 不受支持”的表述已经撤除。
- 第 6 条与 FAQ 同时保留三条禁令：(a) 不得将 Antigravity 的权益或凭据（如 OAuth token）提取出来，在官方运行时之外的第三方软件或服务里直接使用；(b) 不得修改或绕过 Antigravity 运行时，也不得将 Antigravity harness 改造成外部 agent loop 或推理后端的裸模型代理（raw model proxy）；(c) 不得跨多用户共享、池化或转售个人订阅权益。
- 第 6 条与 FAQ 明确处罚边界：违约可能导致暂停 Antigravity 访问权限并提供申诉恢复路径，不会影响更广泛的 Google 账户。
- [Plans](https://antigravity.google/docs/plans) 写明个人 Google 账户（Free、Google AI Pro、Google AI Ultra）适用该 `/terms`，Pro 与 Ultra 采用每 5 小时刷新的基线额度加每周上限，额度与 agent 实际工作量挂钩；第 3、5 条写明消费者账户默认收集交互记录用于产品改进与人工审阅，需由用户在设置中关闭；第 8 条写明在 Antigravity 内选用第三方或开源模型作主模型时同时受该提供方条款约束（对 Anthropic 点名适用其 Commercial Terms）。

**形态、发现与环境（厂商自述与本机观察）**

- **CLI 安装路径**（厂商自述）：macOS 与 Linux 默认装在 `~/.local/bin/agy`，Windows 默认装在 `%LOCALAPPDATA%\agy\bin\agy.exe`；`harness_locations.py` 的 `_common_dirs` 已包含 `~/.local/bin`，尚未包含 Windows 的 `%LOCALAPPDATA%\agy\bin`。
- **App 不自带 `agy` CLI**（本机观察，macOS Antigravity App `2.37.0`，bundle ID `com.google.antigravity`）：包内仅有 `agy-desktop-helper`、`agy-desktop-rtc` 与 `agy-desktop-script`，不含命令行 `agy`。
- **CLI 版本差**（本机观察与变更日志自述）：本机已装 `agy` 为 `1.4.8`，尚无 `acp` 与 `conversations` 子命令；`agy acp` 自 `v1.5.0`（2026-11-04）引入，并在 `v1.5.1`–`v1.5.16` 间有多项关键修复。
- **配置目录与钥匙串**（厂商自述，10-28 实测印证）：文档未列出独立的配置目录环境变量（如类似 `CODEX_HOME` / `CLAUDE_CONFIG_DIR` 的变量），CLI 仅按 `HOME` 读写 `~/.gemini/antigravity-cli/settings.json`、`~/.gemini/config/mcp_config.json` 与 `~/.gemini/antigravity-cli/conversations/`。个人账户登录凭据存在系统钥匙串（macOS Keychain、Linux D-Bus secret-service、Windows Credential Manager），App 与 CLI 共享本地统一认证层；Linux 无头或 SSH 下依赖 D-Bus 会话环境变量。
- **自动更新开关**（厂商自述）：`CLI troubleshooting` 记载了 `AGY_CLI_DISABLE_AUTO_UPDATE=true`；按 ADR-030，黑板不擅自替用户开关此项，需在接入时明确边界。
- **用户级 skill 发现**（变更日志自述，续查 2026-11-05）：Antigravity CLI 自 `v1.5.16` 起原生发现 `~/.agents/skills`，同名冲突时 `~/.gemini` 优先；[Agent skills](https://antigravity.google/docs/skills) 中 Antigravity App 一节仍只列 `~/.gemini/config/skills/`，目前 `install/skill_install.py` 已在存在 `~/.gemini/antigravity` 或 `~/.gemini/antigravity-cli` 时创建 `~/.gemini/config/skills/hey-my-buddy` 链接。

**两条候选执行通道对比（厂商自述，未在本机 `v1.5.16` 实测）**

- **通道 A：`agy acp`（ACP v1 over stdio）**：
  - 协议能力（文档与变更日志自述）：支持 `initialize`、`session/new`、`session/load`、`session/resume`、`session/list`、`session/close`、`session/prompt`、`session/cancel`，以及 `configOptions`（模型与推理强度 `Low`、`Medium`、`High`、`Extra`、`Max`）与 `auto` 模式（`v1.5.4`）。
  - 模型覆盖（变更日志自述）：`docs/ide/extensions/acp.md` 仍写着第三方模型仅开放给少数 IDE，但 `v1.5.1` 变更日志明确改为向所有 ACP 客户端提供账户可用的全部模型；以实测为准。
  - 实时问询与权限（文档自述）：回合运行中发送新 prompt 会直接引导当前回合（steering）；需要审批的编辑与命令向客户端发权限请求（Allow / Deny），用户已有规则仍然生效；`v1.5.10` 与 `v1.5.15` 修复了取消或关闭会话时结束子代理与后台任务、以及回合在后台任务结束前保持打开。
  - MCP 与用量缺口（推断，待实测）：`acp.md` 提到 `--process-per-session` 用于编辑器配置的 HTTP MCP，侧面表明 ACP 会话支持客户端传入 `mcpServers`，但是否支持 `stdio` MCP 尚未在文档明说；变更日志仅提到 `v1.5.8` 增加了上下文窗口占用更新，文档未说明 ACP 响应是否携带分项 token 用量或结构化提供方拒绝码。
- **通道 B：`agy -p` / `--input-format stream-json --output-format stream-json`（Headless 模式）**：
  - 强项（文档自述与 10-28 实测）：原生支持 `--json-schema` 结构化输出（`v1.5.8` 修复了续接回合丢失结构化结果的问题）、完整分项 token 用量（`input_tokens`、`output_tokens`、`thinking_tokens`、`cache_read_tokens`、`total_tokens`）、`finished_reason`（`v1.4.11`）以及 stderr 上的结构化 `AGY_ERROR` JSON。
  - 硬缺口（文档自述）：`CLI commands` 全量参数表与 `MCP` 文档中均无 `--mcp-config`、`--strict-mcp-config` 或工具白名单开关，无法在不改用户全局配置或污染检出的前提下为单次执行挂载私有 stdio MCP 服务（Worker 问询服务与 ADR-035 Router 快照查询服务都依赖该能力）；`--input-format stream-json` 文档明确要求等上一个 `result` 到达后再发下一条，不支持回合中插队，且 `control_request` 直接报错退出。

**模型、权限档位、会话删除与控制台（厂商自述与元数据核对）**

- **当前模型**（文档自述）：个人 Pro / Ultra 提供 `Gemini 4 Neon`（`low` / `medium` / `high` / `xhigh`）、`Gemini 4 Carbon`（`low` / `medium` / `high`）、`Gemini 4 Hydrogen`（`low` / `medium` / `high` / `xhigh`）、`Orchestrator`（双模型组合，不支持独立 `--effort`）以及非试用 Pro / Ultra 上的 Claude Sonnet 5.5 / Opus 5.5；Free 仅提供 `Gemini 4 Hydrogen`；`Gemini 4 Argon` 与 `3.x` 在账户表中列为 Enterprise 专用（API key 模式另支持 Neon / Carbon / Hydrogen / Argon）。
- **权限与沙盒**（文档自述）：CLI 在 macOS（`sandbox-exec`）、Linux（namespaces）与 Windows 11 24H2+（AppContainer）均有终端沙盒，沙盒内默认无网络、可写工作区与临时目录及常见构建缓存；但 CLI 无独立只读工具白名单参数，工作区文件写入默认自动放行，`--mode plan` 仅在提示词前拼 `/plan`；并且 `v1.5.16` 将默认 `auto` 模式放宽为允许在工作区外的版本控制仓库中不经询问直接新建或编辑文件（与 `write` 写检出不变量冲突，不能直接把 `--mode auto` 当作强制写检出）。
- **原生会话存储与删除**（文档自述）：会话存于用户目录 `~/.gemini/antigravity-cli/conversations/`，`v1.5.15` 起默认不再自动截断 500 条以外的旧会话；`agy conversations clean <id> --yes` 支持非交互按 ID 连同子代理树一并删除并跳过活动会话，可直接服务于 [ADR-028](../decisions/028-macro-task-deletion.md)。
- **控制台图标**（元数据核对）：项目已锁定的 `@lobehub/icons-static-svg@1.95.1` 已自带 `icons/antigravity-color.svg`，无需升级前端依赖。

## 取了什么，没取什么

- **推翻 2026-10-27 的“不取消费者订阅驱动 `agy`”**：条款与 FAQ 的两条阻塞前提（消费者计划禁止第三方编排、违约风险波及整个 Google 账户）均已解除；在严守不修改二进制、不碰凭据、不做裸模型代理的前提下，由黑板调度原版 `agy` CLI 落入新条款明确允许的范围。
- **取：以 `agy acp` 作为 Track 0 实测的首选候选通道，单一路径接入（ADR-023 第 7 条）**，因为 `agy -p` 缺少按次挂载私有 MCP 与回合中引导能力，会同时丧失实时问询与 Router 快照查询服务。若 Track 0 证实 `agy acp` 无法挂载 `stdio` MCP 或无法取得可靠用量与拒绝码，再回退评估 `stream-json` 或分阶段边界。
- **暂不声明 `web`（只联网）档位**：文档未见能按次关闭全部本地文件与命令工具、仅保留联网工具的原生白名单；按 ADR-023 第 5、10 条，无法强制即不声明。
- **待开发者定与 Track 0 核实**：
  - 升级本机 `agy` CLI（当前 `1.4.8` → `>= 1.5.16`）后实测：`agy acp` 对 `stdio` `mcpServers`、token 用量、`AGY_ERROR`/拒绝码、流式事件（含 thinking 与工具名）与 `session/request_permission` 拦截边界；
  - `native_environment` 白名单下个人订阅读系统钥匙串（macOS 与 Linux D-Bus）的表现，以及无模型调用的登录/计费元数据读取方式；
  - `HarnessDeclaration.config_dir_env_var` 是否放宽为可选（`str | None`），避免为只认 `HOME` 的 `agy` 虚构环境变量；
  - 是否在本次同步落地 `schema 43 → 44` 并一并移除 `harness_health` 的硬编码 CHECK 约束（清掉待办项），以及 harness 标识名定为 `antigravity`（与 `install/skill_install.py` 现有键名一致）。

## 时效

以下任何一项变化，都会让这份记录过时：

- Antigravity 再次修改 Terms of Service 第 6 条或 FAQ 对第三方 harness / headless / ACP 的许可边界；
- `agy` CLI 推出支持 `--mcp-config` 或原生工具白名单的新版本，或改动 `agy acp` 的协议与权限行为；
- Track 0 在 `agy >= 1.5.16` 上完成真机实测并形成接入 ADR 后，本文中的未证实项将由探针与验收记录取代。
