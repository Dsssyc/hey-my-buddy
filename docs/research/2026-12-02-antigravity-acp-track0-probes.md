# Antigravity CLI 1.5.22 经 ACP 通道的 Track 0 原生探针实测

## 问题

续查同日[前置调查](2026-12-02-antigravity-terms-and-integration-survey.md)，在升级到本机最新 Antigravity CLI（`agy CLI 1.5.22`）后，用真实进程与经开发者授权的少量个人订阅原生调用，直接核对 `agy acp` 通道能否满足 [ADR-023](../decisions/023-harness-integration-principles.md) 与 [ADR-030](../decisions/030-harness-layer-scope.md) 要求的所有关键边界：无模型调用的目录/登录/计费元数据、空 `HOME` 隔离、`stdio` `mcpServers` 挂载与工具命名、流式事件与精确 token 用量、权限档位（`none`/`read`/`write`/`full`）真实强制力、回合中实时引导（steering）、中断清理、跨进程 `session/resume` 以及用户区会话删除。为即将起草的 Antigravity 接入 ADR 与执行计划定下事实门禁。

## 看了什么

- **本机安装的软件与实测实验**（2026-12-02，macOS ARM64，`agy CLI 1.5.22`，CLI 形态；全部探针在私有临时仓库中执行，未改动用户配置、未读取凭据文件，所有探针会话均已通过 `agy conversations clean --yes` 清理）：
  - **Track 0A（零模型调用）**：在黑板 `native_environment` 最小环境白名单（仅保留 `HOME`、`LANG`、`LC_ALL`、`LOGNAME`、`PATH`、`TERM`、`TMPDIR`、`USER`）与空私有 `HOME` 下分别运行 `agy --version`、`agy models`、`agy usage`、`agy -p /usage` 及 `agy acp` 握手（`initialize`、`session/new` 含 `stdio` `mcpServers`、`session/close`）；
  - **Track 0B（获开发者批准的个人订阅探针，使用低推理档 `gemini-4-hydrogen` / `low` 与一次 `high` 推理档）**：单回合原生工具（`read_file`、`run_command` 含环境变量透传、`write_file`）与标准 `stdio` MCP 工具调用；权限矩阵（`default`、`accept-edits`、`auto`、`--sandbox`、`--dangerously-skip-permissions` 与选择性 `session/request_permission` 策略，并运行与 [2026-10-09 权限记录](2026-10-09-native-harness-permissions.md) 同口径的 7 项隔离探针）；回合中发送第二条 `session/prompt` 的时间戳与用量拆解；`session/cancel` 对后台 `sleep` 子进程的停止证据与新进程 `session/resume`；非法模型 ID 的错误码；以及 `agy conversations clean --yes <ids>` 删除实测。
- **厂商的公开文档**（2026-12-02 复核原文）：[Terminal sandbox](https://antigravity.google/docs/sandbox)、[Agent permissions](https://antigravity.google/docs/permissions) 与 [Choose an execution mode](https://antigravity.google/docs/cli/modes)，用于对照 `accept-edits`、`auto`、`default` 与 `plan` 四种模式的自述与实测差异。没有读任何外部项目的源码。

## 看到的事实

**环境、登录、目录与空 `HOME` 隔离（实测，零模型调用）**

- 在 `native_environment` 最小白名单下，`agy` CLI 通过 macOS 系统钥匙串静默完成个人订阅认证：`agy models` 返回完整账号模型列表（退出码 `0`），`agy acp` 的 `session/new` 正常创建会话并返回 20 个账号可用模型（同时覆盖 Gemini 4 系列、Orchestrator 与 Claude 5.5 系列，证实 `v1.5.1` 之后不再受 IDE 模型白名单限制）及三项 `configOptions`：`model`、`thought_level`（`low`/`medium`/`high`/`xhigh`）与 `mode`（`default`/`accept-edits`/`auto`/`plan`）。
- 在空私有 `HOME` 下，`agy models` 以退出码 `1` 失败，`agy acp` 的 `session/new` 返回 JSON-RPC 错误 `{"code": -32000, "message": "Authentication required"}`。这证实测试框架替换私有 `HOME` 即可彻底隔离用户登录态，无需额外的 `config_dir_env_var`。
- `session/new` 的返回值自带 `_meta.antigravity.tier`（实测形如 `{"name": "Google AI Ultra", "id": "g1-ultra-tier", "upgradeUri": ""}`），无需读取任何凭据文件即可向目录层上报准确的订阅档位与 `subscription` 计费事实。`agy -p /usage` 与 `agy usage` 仅输出本地提示/配额摘要，而 `agy acp` 的 `initialize` + `session/new` + `session/close` 单条路径即可一次性完成登录核验、模型/档位目录发现与计费标签读取。
- 在 `session/set_config_option` 传入未知模型 ID 时，`agy acp` 返回标准 JSON-RPC 参数错误 `{"code": -32602, "message": "Unknown model ID: ..."}`。

**`stdio` MCP 挂载与工具命名（实测）**

- `agy acp` 在 `session/new` 的 `mcpServers` 中原生拉起黑板提供的 `stdio` MCP 子进程。握手期 `agy` 会先发一个扩展探针 `server/discover`，标准 MCP 服务返回 JSON-RPC `-32601 Method not found` 后 `agy` 正常继续 `initialize` 与 `tools/list`，并顺利调用挂载的工具。
- **与三家现有 `stdio` MCP harness 的关键命名差异**：`agy acp` 向模型和 `session/update` 暴露的 MCP 工具名为**单下划线** `mcp_<server>_<tool>`（例如 `mcp_hey_my_buddy_probe_hey_my_buddy_probe_ping`），而不是 Claude Code、ZCode 与 DSH 使用的双下划线 `mcp__<server>__<tool>`。黑板侧的快照挂载校验（`snapshot_mount.py`、`snapshot_mcp.py`）、回合中问询挂载（`in_turn_inquiry.py`）和完成工具 schema 匹配（`run_execution.py`）必须按 harness 显式参数化分隔符，不做双读回退。

**流式事件、推理块、用量与回合开始信号（实测）**

- `session/update` 实时推送 `tool_call`（`in_progress`）与 `tool_call_update`（`pending`/`in_progress`/`completed`/`failed`），2026-12-03 复核原始线帧确认：规范工具名位于 `name`（`read_file`、`write_file`、`edit_file`、`run_command`、`mcp_<server>_<tool>`），`title` 为人类可读摘要（如 `File hello.txt`、`echo hi`、`Run mcp_<server>_<tool>`）；`session/request_permission` 的 `params.toolCall` 携带相同 `name` 与 `title`；`rawInput` 对文件与命令工具使用大驼峰 `Path` 与 `CommandLine`，而 `locations[*].path` 使用小写 `path`；`models.availableModels` 条目的键名为 `modelId` 与 `name`（无 `id` 键）。文本回复通过 `agent_message_chunk` 流式推送；`thought_level=high` 时实时推送 `agent_thought_chunk`（`low` 档下仍计入 `thoughtTokens` 但可能不发 `agent_thought_chunk`）。此外 2026-12-03 实测确认，每次零提示词 `session/new` 即在用户会话库落盘一条约 416 KB 的 `(untitled)` 会话，且 `session/close` 不会删除它，因此目录发现与临时 Router 回合在确认退出后需调用 `agy conversations clean --yes <id>` 清理。
- **必须规避的假开始信号**：`session/prompt` 刚发出就会收到 `usage_update`（`used: 0`）与 `session_info_update`；判定模型已真正开始输出时，必须忽略 `used == 0` 的 `usage_update` 与 `session_info_update`，仅认真实内容块、工具事件或正数用量。
- `session/prompt` 的最终响应直接在线协议上返回精确的本回合 token 用量：`usage: {inputTokens, outputTokens, cachedReadTokens, cachedWriteTokens, thoughtTokens, totalTokens}`。对照本地 `transcript.jsonl` 核实：`inputTokens + cachedReadTokens + outputTokens == totalTokens`，即 `inputBasis` 为 `excludes-cached`，且缓存读写分开给出，无需再从用户会话库反读用量。
- 在 `run_command` 中注入自定义环境变量（如 `HMB_PROBE_TEST`）可原样透传给子命令，满足未来凭据文件环境变量透传前提。

**权限档位与沙箱边界（实测，macOS Seatbelt）**

- **`default` 模式（无 `--dangerously-skip-permissions`）+ 选择性 `PermissionPolicy`**：工作区内 `read_file` 免询问直接通过；工作区内 `write_file`、任意 `run_command` 与挂载的 `stdio` MCP 工具均触发 `session/request_permission`。当策略仅放行黑板挂载的 `mcp_<server>_<tool>`、拒绝其余一切时，`write_file` 与 `run_command` 均被拦截失败，文件未创建，挂载 MCP 正常调用成功。由此证实：**`read` 为 `enforced`**（文档自述用户自己的 `~/.gemini/antigravity-cli/settings.json` 中显式 `permissions.allow` 或 `always-proceed` 规则会覆盖模式默认值，按 ADR-030 黑板不改写用户配置，此边界需在文档中明示）；因为 `read_file` 在工作区内默认免询问放行，**`none` 为 `convention`**（与 Codex 相同，放行挂载的只读快照 MCP 并由黑板事后校验工具证据）。
- **`plan` 模式（厂商文档自述）**：仅在提示词前拼接 `/plan` 指令，不构成权限强制边界，不用于 `read` 或 `none`。
- **`--sandbox` 组合矩阵（macOS 实测）**：
  - `--sandbox` + `mode=default` 或 `mode=accept-edits`（即使在 `PermissionPolicy` 中放行 `run_command`）：`write_file` 可写工作区、工作区外 `write_file` 触发询问并可拒绝，但 **`run_command` 在 Seatbelt 下无法写入工作区本身**（`PermissionError: Operation not permitted: 'in_checkout.txt'`），仅允许写临时目录与本机 Unix socket/回环端口，外网 HTTPS 被本地代理（`HTTP_PROXY=http://127.0.0.1:<port>`）以 `403 Forbidden` 阻断。这使 `accept-edits` / `default` + `--sandbox` 无法承载需要运行测试、构建或 git 写入的普通 `write` Worker。
  - `--sandbox` + `mode=auto` + 仅放行挂载 MCP 的 `PermissionPolicy`：`run_command` 在 Seatbelt 下**可写工作区**（`write_checkout: ok`）、**工作区外写盘被阻断**（`write_outside: PermissionError`）、**外网 HTTPS 被本地代理阻断**（`403 Forbidden`）、POSIX 共享内存被阻断、临时目录/Unix socket/本机回环端口可用；**但** `write_file` 运行在宿主进程内且在 `auto` 模式下免询问放行了临时目录与工作区外其他 git 仓库的写入（符合 `v1.5.16` 变更日志与文档说明），且在无 OS 沙箱的平台上 `auto` 模式不可用。
  - `--sandbox` + `--dangerously-skip-permissions`：`run_command` 同上受 Seatbelt 约束，但 `write_file` 可无询问写工作区外任意路径。
  - 因此按 ADR-023 第 10 条，**`write` 不能宣称 `enforced`，必须诚实声明为 `convention`**；启动时仍采用 `--sandbox` + `mode=auto`（当 `session/new` 提供 `auto` 时）+ 仅放行挂载 MCP 的严格 `PermissionPolicy`，在诚实声明的同时给 `run_command` 与非特例越界提供最大程度的原生防护。
- **`full`（`--dangerously-skip-permissions`，不加 `--sandbox`）**：工作区写、工作区外写、临时目录、Unix socket、POSIX 共享内存、本机回环端口全部可用，为 **`enforced`**。
- **`web`**：未见按次关闭全部本地文件与命令工具、仅保留联网工具的原生白名单，按 ADR-023 第 5、10 条**不声明 `web`**。

**回合中实时引导、取消停止证据、跨进程续跑与用户区会话清理（实测）**

- **回合中实时引导（`inquiry_delivery = "realtime"`）**：在首个 `session/prompt`（`id=5`）正执行 `run_command`（`sleep 6`）期间发送第二条 `session/prompt`（`id=6`），`agy acp` 在收到 `id=6` 的同一毫秒立刻以 `stopReason: "end_turn"` 与截至当时的部分用量（`16580` tokens）结束 `id=5` 的 RPC 挂起，同时**不中断正在运行的 `run_command`**，待命令结束后在同一回合中将 `id=6` 的内容送入下一步模型调用，随后模型立刻调用了挂载的 MCP 工具并由 `id=6` 返回后半段增量用量（`33949` tokens）。驱动层只需在活跃回合内把被接管的 `session/prompt` 用量累加到当次执行总用量，即可原生实现与 Codex/Claude 同级别的 `realtime` 问询。
- **取消与子进程清理**：在执行 `sleep 45` 期间发送 `session/cancel` 通知后，`agy acp` 立刻终止了 `sleep 45` 子进程（`pgrep` 确认无存活）并返回 `stopReason: "cancelled"` 与精确的部分 `usage`。
- **跨进程 `session/resume`**：关闭前一个 `agy acp` 进程后，在新进程中调用 `session/resume`（携带 `sessionId`、`cwd` 与 `mcpServers`）成功恢复被取消的会话，新回合能准确复述上一回合被取消的命令。由此证实 `native_resume = True`、`interrupted_resume = True`。
- **用户区会话删除**：`agy conversations clean --yes <id...>` 成功删除指定的测试会话及关联磁盘文件（退出码 `0`）。需特别注意其 Go `flag` 解析器遇到首个位置参数即停止解析选项，因此 **`--yes` 必须放在会话 ID 之前**，放在后面会被误当成会话 ID 报错。

## 取了什么，没取什么

- **取：单一路径接入 `agy acp`**（落入即将起草的 Antigravity 接入 ADR，对应 ADR-023 第 7 条），一套连接同时承载目录与计费发现、Worker/Router 回合、`stdio` MCP 挂载、权限策略、实时问询与取消续跑。不接入 `agy -p` / `stream-json`。
- **取：诚实的权限声明矩阵**——`none: convention`、`read: enforced`、`write: convention`（仍启用 `--sandbox` + `mode=auto` + 严格 `PermissionPolicy`）、`full: enforced`，不声明 `web`；`permissions_verified_version = "1.5.22"`；`router_snapshot_query = True`。
- **取：`inquiry_delivery = "realtime"`、`native_resume = True`、`interrupted_resume = True`、`session_storage_owner = "harness-user-store"`**，并把 `worker_sessions.py` 从硬编码 Codex 推广到所有 `harness-user-store` harness，由 `agy conversations clean --yes <ids>` 承担 ADR-028 会话删除。
- **取：放宽 `HarnessDeclaration.config_dir_env_var` 为 `str | None`**（`antigravity` 为 `None`），并显式参数化 `stdio` MCP 工具名分隔符（`antigravity` 用 `_`，其余三家保持 `__`），不写双格式猜测回退。
- **没取：用 `mode=accept-edits` + `--sandbox` 宣称 `write: enforced`**，因为实测 `run_command` 在该组合下无法写入工作区本身，而 `mode=auto` 下 `write_file` 会免询问写入外部 VCS 仓库。
- **没取：解析 `~/.gemini/antigravity-cli` 私有 SQLite 或 `transcript.jsonl` 读用量**，因为 `agy acp` 已在 `session/prompt` 响应上直接给出精确的 `inputTokens`/`cachedReadTokens`/`cachedWriteTokens`/`outputTokens`/`thoughtTokens`；同时不覆写用户的 `settings.json`（守 ADR-030）。

## 时效

以下任何一项变化，都会让这份记录过时：

- `agy` CLI 后续版本改变 `--sandbox` 在 `accept-edits`/`auto` 下的工作区挂载策略、收紧 `auto` 模式对工作区外 VCS 仓库 `write_file` 的自动放行，或新增原生工具白名单使 `none`/`web`/`write` 具备可强制边界；
- `agy acp` 改变 MCP 工具命名规则（如改为双下划线 `mcp__`）、`session/prompt` 并发引导语义、`usage` 计数口径或 `_meta.antigravity.tier` 字段；
- 在 Windows（及无 OS 沙箱环境）上完成 Phase 4 实测后，需补充对应平台的权限与发现验证事实。
