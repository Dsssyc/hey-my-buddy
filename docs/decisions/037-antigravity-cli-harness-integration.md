# ADR-037：接入 Google Antigravity CLI（`antigravity`）作为第五个 coding harness

## 状态

已接受，待实施：2026-12-03 由开发者确认全部核心条款与三项细节定夺（提供方名 `antigravity`、无 OS 沙箱环境下的 `write` 档策略与固定推理档模型表示）。本决定依据 [ADR-023](023-harness-integration-principles.md)、[ADR-024](024-console-session-view.md)、[ADR-025](025-harness-run-module.md)、[ADR-028](028-macro-task-deletion.md)、[ADR-030](030-harness-layer-scope.md)、[ADR-031](031-one-process-per-execution.md) 与 [ADR-035](035-router-snapshot-queries-and-correction.md)，并建立在两份 2026-12-02 调研记录之上：[条款更新与 CLI 接入前置调查](../research/2026-12-02-antigravity-terms-and-integration-survey.md)与 [`agy CLI 1.5.22` ACP 通道 Track 0 原生探针实测](../research/2026-12-02-antigravity-acp-track0-probes.md)。本次将 `CONTRACT_VERSION` 升至 `0.79.0`、存储表结构升至 `SCHEMA_VERSION = 44`，首批覆盖 Worker 与实测达标的 Router 档位（`none` / `read`），不包含 Lead 专项实测与 Antigravity Host 指南。

## 背景

- **条款障碍已解除。** 2026-10-27 调研时，Antigravity 消费者订阅条款尚未允许将 `agy` 接入第三方编排工具。2026-12-01 前后 Google 更新了服务条款第 6 条与 FAQ，明文允许通过受支持接口（包括 ACP 包装、由其他 harness 作为工具或子代理调用以及 headless 模式 `agy -p`）运行未经修改的 Antigravity CLI，覆盖个人免费版、Google AI Pro 与 Google AI Ultra 订阅；同时继续禁止提取 OAuth 凭据在官方运行时外直调、修改运行时或将其改装为外部 agent loop 的裸模型代理，以及跨用户共享/池化/转售订阅。
- **Track 0 真机实测锁定唯一通道与真实边界。** 在升级至 `agy CLI 1.5.22`（macOS ARM64）后，前置探针证实 `agy acp` 单通道一次性满足黑板全部核心要求：在 `native_environment` 白名单下静默使用系统钥匙串认证；空私有 `HOME` 下以 `-32000 Authentication required` 彻底隔离；`session/new` 原生拉起黑板 `stdio` `mcpServers`、返回完整账号模型目录（含 Gemini 4、Orchestrator 与 Claude 5.5）及 `_meta.antigravity.tier` 计费元数据；`session/prompt` 响应直接返回精确分项 token 用量（含 `cachedReadTokens` / `cachedWriteTokens`）且并发 `session/prompt` 原生实现不中断运行中命令的实时引导；`session/cancel` 立刻清理子进程，跨进程 `session/resume` 准确续接，`agy conversations clean --yes <ids>` 干净清理用户区会话。同时实测也揭示三处必须正面落进契约的原生特性：`agy acp` 暴露的 MCP 工具名为单下划线 `mcp_<server>_<tool>`（不同于另三家的双下划线 `mcp__<server>__<tool>`）；`--sandbox` 配 `accept-edits`/`default` 时 Seatbelt 把工作区挂为只读，而 `--sandbox` 配 `auto` 时 `write_file` 会免询问写入临时目录和工作区外其他 Git 仓库；`agy` 只认 `HOME`、没有独立配置目录环境变量。
- **既有架构债务顺手收口。** 随着第五家 harness 加入，三处原本按四家或仅按 Codex 写死的底座需要一次性改干净：[待办](../design/backlog.md)中记录的 `harness_health` 硬编码四名 CHECK 约束、`blackboard/tasks/worker_sessions.py` 写死 `adapter='codex'` 的用户区会话库存，以及 `buddy/harnesses/dsh/acp/` 可与 `antigravity` 共用的通用 ACP v1 客户端与连接层。

## 决定

### 一、标识、发现与单一原生通道

1. **标识名、显示名与 CLI 发现。** 新 harness 的标识名为 `antigravity`（与 `install/skill_install.py` 既有键名一致），显示名为 `Antigravity`，CLI 可执行文件名为 `agy`。`Antigravity.app`（macOS 2.37.0 实测）不自带 `agy` CLI，因此 `DISCOVERY_SPECS["antigravity"].apps` 全平台为 `None`；Windows 常用扫描目录（`harness_locations._common_dirs`）补充 `%LOCALAPPDATA%\agy\bin` 以覆盖官方 Windows 安装路径。
2. **单一路径接入 `agy acp`（守 ADR-023 第 7 条）。** 目录发现、计费标签读取、Worker 回合、Router 快速/审阅回合与维护面回合全部走 `agy acp`（ACP v1 over stdio），不接 `agy -p` / `stream-json`，不为任何角色另设第二条执行通道。
3. **共用 ACP v1 底层连接模块。** 将 `buddy/harnesses/dsh/acp/` 中协议无关的进程启动、NDJSON JSON-RPC 2.0 连接、权限策略基类与保守停止证据抽至 `buddy/harnesses/acp/`，由 `dsh` 与 `antigravity` 共同复用，同时删除旧的 `dsh/acp/` 路径不留兼容转发；连接层补齐并发请求发起/等待原语（供 Antigravity 实时引导使用）与 `CommandLine` / `Path` 字段的权限操作摘要提取。

### 二、静态能力声明、权限矩阵与模型目录

4. **`HARNESS_DECLARATIONS["antigravity"]` 的静态声明。**
   - `capabilities`: `("antigravity", "inquiry", "workspace", "cancel", "artifacts", "deadline", "native-session")`
   - `permission_levels`: `{"none": "convention", "read": "enforced", "write": "convention", "full": "enforced"}`；**不声明 `web`**（无原生工具白名单可关闭本地文件与命令工具而只留联网，按 ADR-023 第 5、10 条无法强制即不声明）。
   - `permissions_verified_version`: `"1.5.22"`；`router_snapshot_query`: `True`。
   - `input_limit`: `InputLimit.unknown(form="cli-acp", scope="session-prompt-text", source="antigravity-cli-docs")`；`model_start_unseen`: `None`（实测实时流式推送内容与工具事件；驱动层须忽略回合开头 `used == 0` 的 `usage_update` 与 `session_info_update`，仅认真实内容块、工具调用或正数用量作为 `model_responded` 事实）。
   - `inquiry_delivery`: `"realtime"`；`config_dir_env_var`: `None`。
   - `native_resume`: `True`、`interrupted_resume`: `True`、`native_resume_permission_change`: `True`、`same_session_corrections`: `True`。
   - `model_discovery`: `True`；`session_storage_owner`: `"harness-user-store"`；`storage_mismatch_resume_reason`: `"native-storage-changed"`。
   - `web_allows_mcp`: `False`；`session_tool_carrier`: `"stdio-mcp"`；新增显式 `mcp_tool_separator: Literal["__", "_"]` 声明，`antigravity` 声明为 `"_"`，其余使用 `stdio-mcp` 的 harness 声明为 `"__"`。
5. **各权限档位的原生映射与诚实边界。**
   - **`none`（`convention`）**：不传 `--dangerously-skip-permissions`，切换 `mode = "default"`，`PermissionPolicy` 仅放行本次挂载的 `mcp_hey_my_buddy_snapshot_*` 工具、拒绝其余全部权限请求；因 `read_file` 在工作区内默认免询问放行，声明为 `convention`，由黑板依据版本 4 工具证据与签名应答账本事后终判（同 Codex）。
   - **`read`（`enforced`）**：不传 `--dangerously-skip-permissions`，切换 `mode = "default"`，`PermissionPolicy` 仅放行本次挂载的黑板会话/快照 MCP 工具、拒绝全部 `write_file`/`edit_file`/`run_command`/外部 MCP/URL 请求。文档明示：按 ADR-030 黑板不改写用户的 `~/.gemini/antigravity-cli/settings.json`，用户显式配置的 `permissions.allow` 或 `always-proceed` 规则依 `agy` 优先级生效。
   - **`write`（`convention`）**：统一单次以 `--sandbox` 启动；当 `session/new` 返回的 `mode` 选项包含 `"auto"` 时切换 `mode = "auto"`，`PermissionPolicy` 仅放行本次挂载的黑板会话 MCP、拒绝一切升级提示（确保 `run_command` 落在 OS 沙箱内并阻断外盘写与默认外网，而因 `write_file` 在 `auto` 下免询问写入外部 VCS 仓库与临时目录，声明为 `convention`）。当宿主环境不提供 OS 沙箱导致 `session/new` 不包含 `"auto"` 时，在同一会话内退回 `mode = "accept-edits"`（不因无沙箱二次重拉进程），由 `PermissionPolicy` 放行 `run_command`、工作区内文件写入与挂载 MCP、拒绝工作区外 `write_file`/`edit_file`/`multi_edit_file` 与外部 MCP，并在 `EffectivePolicy` 中如实记录 `mode = "accept-edits"` 与 `sandboxAvailable = False`。
   - **`full`（`enforced`）**：以 `--dangerously-skip-permissions` 启动（不加 `--sandbox`），放行全部权限请求。
6. **提供方名、目录发现与计费标签。** 目录发现通过单次零模型调用的 `initialize` + `session/new` + `session/close` 完成，不额外启动 `agy models`；因为实测每次 `session/new` 都会在用户的 `~/.gemini/antigravity/conversations/` 留下空白对话且 `session/close` 不删除它，目录发现及非持久回合的 Router/维护调用在确认子进程停止后调用 `agy conversations clean --yes -- <id>` 清理该临时对话（清理子进程停止未确认时仍按未确认停止失败）。当 `session/new` 因未登录返回 `-32000 Authentication required` 时，`catalog_store.record` 在同事务将对应 `harness_health` 降级为 `login-required` 并清掉旧计费标签。所有经 Antigravity 账号暴露的模型（包含 Gemini 4、Orchestrator 与 Claude 5.5）共用同一套 Antigravity 订阅额度与统一端点，提供方名统一记为 **`antigravity`**。每个模型的支持推理档从 `configOptions["model"]` 的基础模型 ID 与 `models.availableModels` 的 `"{model}-{effort}"` 组合直接推导；像三个 `Orchestrator` 这类无推理档后缀的固定档模型，统一标为 `efforts = ["default"]`（与 Claude Code 口径一致），运行回合时只调用 `session/set_config_option("model", ...)` 而不发送 `thought_level`。计费标签由 `protocol/billing.py` 的 `antigravity_tier()` 从 `session/new` 的 `_meta.antigravity.tier` 读取：仅对已确认的 Google 消费者订阅档（`Free` / `Google AI Pro` / `Google AI Ultra` 及其 `id`）标为 `subscription`（来源 `antigravity/acp-session-meta`），其余保持 `unknown`。

### 三、回合语义、MCP 命名、中断恢复与会话删除

7. **单下划线 `stdio` MCP 工具命名参数化。** `snapshot_mount.py`、`snapshot_mcp.py`、`in_turn_inquiry.py` 与 `run_execution.py` 统一按 `HarnessDeclaration.mcp_tool_separator` 构造并校验限定工具名（`f"mcp{sep}{server}{sep}{tool}"`），`antigravity` 只认 `mcp_<server>_<tool>`，其余三家只认 `mcp__<server>__<tool>`，不做双格式猜测或回退。
8. **实时问询与精确分项用量。** Worker 回合运行中收到 Host 问询时，通过同一 ACP 连接发出新的 `session/prompt` 实施实时引导；`agy acp` 立刻以 `end_turn` 结束被接管的旧 `session/prompt` RPC 并在当前命令完成后将问询注入同一回合。驱动层将当次执行内所有已结算 `session/prompt` 响应的 `usage` 累加，按 `inputBasis = "excludes-cached"` 归一化为黑板 `UsagePackage`（保留独立的 `cacheReadTokens` 与 `cacheWriteTokens`，不解析用户私有 SQLite 或 `transcript.jsonl`）。
9. **中断原生事实与跨进程续接。** 驱动层在每次 `session/new` 或 `session/resume` 绑定会话后，将经过身份与 `cwd`/`buddy` 校验的绑定记录和私有检查点写入 `native_root` 与 `attempt_root`；`blackboard/tasks/workflow.py:interrupted_native_facts` 为 `antigravity` 增加专属分支，仅凭停止确认后的私有检查点与会话绑定恢复 `resumable = True`，绝不落入 DSH 分支。
10. **泛化用户区会话库存与删除（守 ADR-028）。** `blackboard/tasks/worker_sessions.py` 取消硬编码 `adapter='codex'`，按 `HARNESS_DECLARATIONS` 中所有 `session_storage_owner == "harness-user-store"` 的 harness（当前为 `codex` 与 `antigravity`）统一检索、校验引用与生成删除清单，主键改按 `(harness, taskId, sessionId)` 隔离；`worker.sessions` 接口响应携带各条记录自带的 `harness` 与聚合列表。`antigravity` 的 `run_delete_sessions` 调用 `agy conversations clean --yes -- <id...>`（严格把 `--yes --` 置于全部会话 ID 之前，并按 Windows UTF-16 命令行长度上限分批，避免大规模删除超限）。

### 四、底座放宽、存储迁移与控制台

11. **放宽 `config_dir_env_var` 为可选（`str | None`）。** `HarnessDeclaration.config_dir_env_var` 改为 `str | None`（`antigravity` 为 `None`），`discovery.native_environment` 与 `test_harness_conformance.py` 过滤 `None` 并明确校验 `HOME` 在检查运行器与测试夹具中均落在私有目录内，不为只认 `HOME` 的 harness 虚构假环境变量。开发态假 CLI 覆盖变量 `HMB_ANTIGRAVITY_CLI` 同步纳入 `install/launcher.py` 与测试夹具白名单。
12. **存储升级 `schema 43 -> 44` 与契约 `0.79.0`。** 新增只依赖标准库的迁移步骤 `blackboard/store/schema_43_44.py`：在事务内重建 `harness_health` 表，移除 `CHECK (harness IN ('dsh','zcode','codex','claude'))`，保留主键与 `status` CHECK，并显式保留原表全部 `rowid` 与列值，不预种 `antigravity` 健康行；`harness` 合法性继续由所有边界入口（`harness_health._name`、`protocol/requests.py`、`protocol/schemas.py`）对照 `HARNESS_NAMES` 校验，并从 [backlog.md](../design/backlog.md) 删除该待办。同步将 `CONTRACT_VERSION` 升至 `"0.79.0"` 并更新 `contract_signatures.json` 与版本文件。
13. **控制台完整接入。** 在 `apps/console/` 中以 `@lobehub/icons-static-svg` 已锁定的 `icons/antigravity-color.svg` 接入 `HarnessLogo.tsx`，并同步更新 `buddy-display.ts`、`api.ts`（`HARNESS_ORDER`）、`task-detail/input-failure.ts`（名称类型与校验白名单）、中英 i18n 错误文案与单测，重新构建并提交 `src/hey_my_buddy/console/assets`。

## 考虑过的方案

- **以 `agy -p --output-format stream-json` 作为接入通道。** 它的最强论据是 2026-10-28 实测已证明它直接输出 `usage`、`structured_output` 与 `AGY_ERROR` JSON，且无须处理 ACP 状态机。没取：CLI 缺少按次挂载私有 MCP 的参数（若改写工作区或用户 `mcp_config.json` 会直接违背 ADR-030 与检出所有权），也无法在回合中进行实时引导，会导致 Worker 实时问询与 Router 冻结快照查询一并失效；而 Track 0 已证实 `agy acp` 同样直接在线协议上提供精确分项 `usage`、`stdio` MCP 挂载与实时引导，单通道即可无损覆盖全部角色。
- **用 `agy acp --sandbox` 配 `mode=accept-edits` 宣称 `write: enforced`。** 它的最强论据是 `accept-edits` 下 `write_file` 不会免询问写入工作区外，表面上能同时卡住文件工具和 shell 命令。没取：Track 0 在 `agy CLI 1.5.22`（macOS）实测证实，`--sandbox` 配 `accept-edits` 或 `default` 时，即使 `PermissionPolicy` 放行 `run_command`，Seatbelt 仍将工作区挂载为只读（`in_checkout.txt` 报 `PermissionError`），编码 Worker 连跑测试、构建和 git 提交都无法完成；而允许命令写工作区的 `auto` 模式又放行了工作区外 VCS 仓库的 `write_file`。按 ADR-023 第 10 条，不能为了凑 `enforced` 牺牲真实可用性或隐瞒越界缺口，因此诚实声明 `write: convention` 并继续启用最大原生防护。
- **将提供方名记为 `"google"` 或按模型家族拆成 `"google"` 与 `"anthropic"`。** 它的最强论据是按模型原生厂商归类看起来直观。没取：Antigravity 中所有模型（包括 Claude 5.5）均经同一 Antigravity 账号配额与统一后端计费与限流；拆成 `"anthropic"` 会与直连 Claude Code 的额度冷却与计费事实混淆，而记为 `"google"` 也会与未来直连 Gemini API 冲突。统一记为 `"antigravity"` 最忠实反映真实配额与计费归属（ADR-030 第 5 条）。
- **为 `antigravity` 虚构一个配置目录环境变量，或把 `harness_health` CHECK 扩成五家名字继续写死。** 它的最强论据是改动面最小，无需改 `HarnessDeclaration` 字段类型或写表结构边界测试。没取：虚构不存在的环境变量违背 0.x 不留假机制与 ADR-030 原则；继续在表结构里硬编码五家名字只是把既定待办拖到第六家，借本次必然发生的 `0.79.0` 契约与表结构升级一次清干净最省长期代价。

## 影响

- **收益。** 用户可直接把个人订阅（Free / Pro / Ultra）下的 `agy` CLI 纳入黑板，作为具备实时问询、跨进程中断续接、精确缓存读写用量、Router 冻结快照查询与 ADR-028 会话删除能力的完整 Worker/Router harness；同时清掉了 `harness_health` 硬编码 CHECK 与 `worker_sessions.py` 单 harness 耦合两项历史债务，并沉淀出 `buddy/harnesses/acp/` 公共 ACP 底座。
- **代价。** `CONTRACT_VERSION` 升至 `0.79.0` 且 `SCHEMA_VERSION` 升至 `44`，安装时需要黑板处于空闲状态并自动备份升级；`write` 档在 `agy CLI 1.5.22` 下仍只是 `convention`（`write_file` 可在 `auto` 模式下触达工作区外其他 VCS 仓库，且无 OS 沙箱主机上退回 `accept-edits` 并如实标注）；`read` 档在用户自己配置了 `permissions.allow` / `always-proceed` 时服从用户配置（ADR-030 既有代价）；Worker 会话会落在用户的 Antigravity 会话库中，直到随宏任务删除调用 `agy conversations clean --yes` 清理；MCP 工具分隔符参数化与 ACP 并发引导增加了少量协议边界代码。
- **验证边界。** 当前 Track 0 实测仅在 macOS ARM64 的 `agy CLI 1.5.22` 个人订阅下完成；Windows 11（含 `%LOCALAPPDATA%\agy\bin\agy.exe` 发现、AppContainer 沙箱或无沙箱降级与停止证据）以及 Linux（含 D-Bus 钥匙串在 `native_environment` 下的行为）留待阶段 4 与后续实机探针逐一核实并在文档中照实标注验证边界。
