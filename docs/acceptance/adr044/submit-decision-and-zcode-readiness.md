# ADR-044 验收记录：路由选择 `submit_decision` 私有工具交付与 ZCode MCP 就绪屏障

2026-12-30（macOS ARM64，CPython 3.12，Node 24）。本记录核验 [ADR-044](../../decisions/044-router-selection-submit-tool-and-zcode-mcp-readiness.md) 的完整实现（协议版本 `21`、`CONTRACT_VERSION = 0.90.0`、SQLite 维持 `SCHEMA_VERSION = 53`、`ToolEventEvidence` 维持版本 `4`），覆盖 ZCode CLI `0.18.0` 零模型调用启动探针、一轮独立只读交叉审查及修复、五家 harness 的受控原生探针回归，以及随 `0.90.0` 一并升级的 `c-two[fastdb]==0.13.0rc9` 与 `c4 0.9.0-rc.9` 兼容性验证。

## 核验的提交链

- `1e8d4ef6c`：落盘 ADR-044 决策、执行计划与文档索引，移除已进入实施的积压项。
- `f7e2f3935`（波次 1）：实现 ZCode MCP 启动遥测观察器前置（路由与 Worker 统一前置）、`mcp-ready.json` 就绪屏障（含 `0.5 s` 短宽限兼容外部 MCP 先行到达 `session_startup`）、参数槽数据隔离守卫与 `snapshot_result_failed` 畸形包装降级。
- `5982b06c5`（波次 2）：将路由选择协议升至 `VERSION = 21`，在 `SnapshotService` 单账本（`snapshot-queries.jsonl`）上实现原子 `submit_decision` 提交与签名纠偏（首交 + 最多 3 次纠偏）、放宽 `RunRequest.output_schema` 为路由选择可选、统一五家驱动空终段与 `MAX_VALUE_BYTES` 投影，并加固黑板 `_publish_select` 对所有正常结束路径（含 `router-no-answer`）的工具证据核验。
- `06f02df61`（波次 3）：控制台会话视图接入已核验的 `acceptedDecision` / `decisionCallId` 结构化决策卡渲染、补全双语路由错码与 `modelProfile` 类型、更新 [decision.md](../../reference/decision.md) 并重编前端静态资产。
- `5649da612`：对齐工作流、预览与恢复夹具至协议 `21` 并修正术语表用词。
- `623db1ef8`：完成独立只读交叉审查筛出的 6 项真实产品边界缺陷修复与回归测试（见下文）。
- `2494c318b`：根据首轮五家原生探针实测触发 ADR-044 第 5 条预案，将五家对外暴露的 `submit_decision` `inputSchema` 统一放宽为 `{"type": "object", "properties": {}, "additionalProperties": true}`（保持 `SnapshotService` 严格校验与 `verify_calls()` 零豁免），并新增 Antigravity CLI `1.6.2+` / `1.6.6` 延迟 MCP 包装（`name = "call_mcp_tool"`、`title = "MCP Tool <tool>"`、`rawInput = {"ServerName", "ToolName", "Arguments"}`）的精确 `(ServerName, ToolName)` 解包与控制台会话兼容。

## ZCode CLI `0.18.0` 零模型调用启动与工具回读探针

2026-12-30 在 macOS ARM64 隔离私有根上对本机 ZCode CLI `0.18.0` 执行零模型调用探针（不发送任何模型回合请求，不修改日常配置与黑板）：

- **冷启动就绪屏障（方案 Z1）：** 连续 `3 / 3` 次冷启动中，`session/create` 均在 `hey_my_buddy_snapshot` 写出 `mcp-ready.json` 之前返回（`markerReadyBeforeWait = false`）；方案 Z1 通过 `connection.pump()` 捕获到 `mcp-ready.json` 在 `session/create` 返回后 `15.0 ms`、`58.5 ms`、`68.9 ms` 落盘，随后进入 `_configure_root`，`3 / 3` 全部干净通过，进程组与私有根清场确认。
- **客户端工具清单回读 RPC 探查：** 在同一 `app-server` 连接上依次探测 `session/get`、`session/snapshot`、`mcp/listTools`、`session/tools`、`runtime/mcp` 与 `mcp/status` 6 个候选方法，全部返回 JSON-RPC `-32601 Method not found`。由此证实 ZCode CLI `0.18.0` 不提供客户端侧已注册 MCP 工具列表回读 RPC，故 [decision.md](../../reference/decision.md) 中如实保留“服务端 `mcp-ready.json` 标记与随后的三次顺序配置 RPC 消除核心启动竞态，但服务端标记本身不构成客户端注册完成的严格协议证明”的验证边界。

## 独立只读交叉审查与修复收敛

在完成波次 1–3 与全量模型无关回归后，委派独立只读审查对差异与受控原生探针脚本作一轮交叉审查（零产品 P0）：

- **采纳并修复的 6 项真实边界问题（提交 `623db1ef8`）：** （1）`protocol/tool_evidence.py` 改为精确匹配各 harness 完整限定名而非后缀匹配，杜绝伪造同名后缀绕过；（2）`blackboard/routing/decision.py` 将缺省／空白／畸形失败码归一化为 `router-no-answer` 前置于工具证据与 `usage.toolCalls` 核验之前，同时保持 `router-tools-forbidden` 优先级高于缺失 `decisionCallId`；（3）`buddy/harnesses/zcode/tool_evidence.py` 在 `explains_terminal_metadata` 内补齐外层消息标记检查以与 EOF 排空口径一致，并统一 `_streamed_tool` 与 `ZcodeSessionProjector` 对 `"input"` / `"arguments"` 参数槽的提取；（4）`buddy/roles/snapshot_mcp.py` 为 `decision-already-accepted` 补齐 `"remainingRetries": 0` 并将单条接受回执整帧压至 `< 1,024` 字节（实测包装后 `870` 字节、典型 RPC `905` 字节，保持 `argsDigest` 单一真源位于 `receipt` 内）；（5）`apps/console/src/session-view/rows.ts` 与 `SessionPanel.tsx` 传入会话 `state`，确保未核验 `rawOutput` 回退仅在 `"running"` 态生效、绝不在 `"ended"` 态冒充已接受决策；（6）补齐所有对应回归测试并重建控制台静态资产。
- **探针脚本修正：** 同步修正脚本中的账本文件名校验、`router.txt` 非受信任数据说明、会话通知时间戳与环境清洗项，并先通过零模型调用干跑验证后再启动受控原生探针。

## 五家 Harness 受控原生探针（v2 暴露问题 → 修复 → v3 全通）

探针均在开发者明确批准下于 macOS ARM64 隔离私有根上执行，直接驱动各家真实生产路由模块（`fast` / `none` 档、`hey_my_buddy_snapshot` 私有服务），要求模型在单回合内依次执行：（第 1 次）故意缺少必填 `taskType` 且带未声明额外键 `extraProbe`；（第 2 次）故意传入越界 `buddyId` 与非法 `domainNodeId`；（第 3 次）传入包含 `evidence.kind = "modelProfile"` 的合法决策并在收到接受回执后立即结束回合。每次调用独立核对 `shutdownConfirmed`、私有根清场、单账本 `receiptSeq` 顺序、HMAC 双向配对与 `toolProblem == null`。

### 首轮探针（v2）实测与触发的架构收敛

- **Codex CLI `0.180.0-alpha.5.1`、Claude Code CLI `2.1.358` 与 DSH CLI `0.3.0-rc.4`（握手报 `0.0.1`）：** 3 / 3 全部通过（`correctionCount = 2`、双向验签通过、`toolProblem = null`、流结与进程停止均确认）。
- **ZCode CLI `0.18.0` 触发 ADR-044 第 5 条预案：** 第 1 次缺字段调用在抵达 `snapshot_mcp` 前被 ZCode 客户端 `validateInitialModelToolInput` 本地拦截，抛出 `TOOL_EXECUTION_FAILED: Tool input failed inputSchema validation` 并向流中写入无签名失败调用事件（`ledgerRowCount = 0`、`verified = 0/1`），按零豁免规则被准确判为 `router-tools-forbidden`。
- **Antigravity CLI `1.6.2` 暴露延迟 MCP 包装形态：** `agy acp` 对延迟加载的 stdio MCP 工具以 `name = "call_mcp_tool"`、`title = "MCP Tool submit_decision"`、`rawInput = {"ServerName": "hey_my_buddy_snapshot", "ToolName": "submit_decision", "Arguments": {...}}` 上报，原驱动仅识别直连名 `mcp_hey_my_buddy_snapshot_submit_decision`，因而被 `AntigravityPermissionPolicy` 与工具证据拦截。
- **修复落盘（提交 `2494c318b`）：** 按 ADR-044 第 5 条决定统一放宽五家对外 `submit_decision` `inputSchema` 为 `{"type": "object", "properties": {}, "additionalProperties": true}`，将完整字段与枚举说明内嵌于工具描述并由 `SnapshotService` 承担全部严格校验与签名纠偏（零削弱 `verify_calls()`）；在 `antigravity/protocol.py` 新增 `resolve_mcp_tool` 精确匹配 `(ServerName, ToolName)` 并贯穿权限策略、工具证据、根回合证据、活动投影与控制台 `rows.ts`（同时复测升级后的 Antigravity CLI `1.6.6`，确认 `1.6.6` 仍保持 `call_mcp_tool` 包装行为）。

### 终轮探针（v3，2026-12-30）五家 5 / 5 全量实测结果

| Harness（CLI 版本） | 总耗时 | 接受后结束步耗时 | 结束步助手文本 | 单账本记录（`submit_decision` 序列） | `correctionCount` | 已核验调用 / 总调用 | `streamComplete` / `toolProblem` / 进程清场 |
| --- | ---: | ---: | --- | --- | ---: | ---: | --- |
| DSH CLI `0.3.0-rc.4`（握手报 `0.0.1`） | `8.44 s` | `1.05 s` | 1 句简短结束语（37 字符） | `3` 行：`answer-shape` → `router-out-of-bounds` → `accepted` | `2` | `3 / 3` | `true` / `null` / 全部确认 |
| Codex CLI `0.180.0-alpha.5.1` | `24.66 s` | `2.03 s` | 空（0 字符） | `3` 行：`answer-shape` → `router-out-of-bounds` → `accepted` | `2` | `3 / 6`（含 3 条受许 code-mode `exec` 调度） | `true` / `null` / 全部确认 |
| Claude Code CLI `2.1.358` | `29.44 s` | `1.26 s` | 1 句简短结束语（47 字符） | `3` 行：`router-out-of-bounds` → `router-out-of-bounds` → `accepted` | `2` | `3 / 3` | `true` / `null` / 全部确认 |
| ZCode CLI `0.18.0` | `34.39 s` | `5.69 s` | 空（0 字符） | `4` 行（1 条 `query_*` + 3 条 `submit_decision`：`router-out-of-bounds` → `router-out-of-bounds` → `accepted`） | `2` | `4 / 4` | `true` / `null` / 全部确认 |
| Antigravity CLI `1.6.6` | `53.24 s` | `18.07 s` | 空白（1 空格，`emptyClosingText = true`） | `3` 行：`answer-shape` → `router-out-of-bounds` → `accepted` | `2` | `3 / 3` | `true` / `null` / 全部确认 |

全部 5 家均产出合法 `modelProfile` + `statistics` 决策、记录真实 `tokenUsage`、零无签名本地 Schema 泄漏（`noUnsignedLocalSchemaLeak = true`）、零残留进程与私有目录。

### `0.90.0` 首次实战路由跟进：非必填类型声明修复与 ZCode 复测

2026-12-30 `0.90.0` 首次实战路由中，空 `properties: {}` 的 `submit_decision` Schema 导致 ZCode 侧工具解析器将未声明数组参数 `evidence` 连续 4 次字符串化（详见 [0.90.0 安装记录](../installs/0.90.0.md)）。随即把 `submit_decision_schema` 调整为**仅声明非必填基础类型提示**（声明 `buddyId`／`domainNodeId` 为 `["string", "null"]`、`taskType`／`note` 为 `"string"`、`evidence` 为 `"array"` 及 `{kind, ref}` 字符串属性、`preferredBuddyId` 仅探索时声明；保持无 `required`、无 `enum`、无长度／条数上限且顶层与项内 `additionalProperties: true`）。在 macOS ARM64 隔离私有根上对 ZCode CLI `0.18.0` 复跑同套三步原生探针一次通过：总耗时 `19.96 s`（接受后结束步 `2.06 s`），第 1 次缺 `taskType` 加多余键 `extraProbe` 穿透本地校验抵达 `SnapshotService`（零无签名泄漏、零 `"additionalProperties"` 幻觉键），`evidence` 正确按 JSON 数组传输，`3` 条账本记录与 `correctionCount = 2` 全部双向验签通过，`toolProblem = null`，进程与私有根清场确认（已在源码验证，待下一小版本安装生效）。

## `c-two 0.13.0rc9` 与 `c4 0.9.0-rc.9` 兼容性与模型无关套件验证

- **真实 `c4 0.9.0-rc.9` 二进制验证：** 下载并校验官方 `c4-aarch64-apple-darwin`（`16,095,936` 字节，SHA-256 `1bd8e5c215ec85df72e69c3f62d929ac89e58450036318cf333868ed652a3ff2`）与 `c4-x86_64-pc-windows-msvc.exe`（`22,227,456` 字节，SHA-256 `ea96fc863cf5bc6c0780906552eea4c1c89935c265a7b239200e618a76335f71`），在 `c-two[fastdb]==0.13.0rc9` 与真实 `c4 0.9.0-rc.9` 下跑通 `protocol.test_c4_relay`（`29.3 s`）与 `blackboard.service.test_mesh_real_c4`（`20.8 s`），零跳过通过；确认 `contract_signatures.json` 仅因 `CONTRACT_VERSION` 升至 `0.90.0` 而更新 4 个 `Node*` 描述符摘要，其余 AST、Payload 与事实摘要未变。
- **全量离线与浏览器检查：** 在提交 `0.90.0` 之前执行全量 `uv run --frozen python -m hey_my_buddy.cli.checks --jobs 6`（真实 `c4 0.9.0-rc.9` 在 `PATH` 内）与全量无头 Chromium Playwright 套件 `npm --prefix apps/console run test:browser`（`1,258 / 1,258` 通过）；连同随 `0.90.0` 合并的 3 项远端派发／取消／退避修复（`d420e50f3`、`aaaf3abfc`）合计 `478 / 478` 份 Python 测试文件（`6,563` 项运行、`36` 项平台跳过，真实 `c4 0.9.0-rc.9` 零跳过）与前端套件（`tsc --noEmit`、`134` 份 Vitest 共 `1,627` 项及生产静态资产字节一致校验）全绿，双机与公共桥接器实装及首次实战路由观察记入 [0.90.0 安装记录](../installs/0.90.0.md)。

## 验证的边界

- 本验收记录覆盖 macOS ARM64 下的五家 CLI 快速路由（`fast` / `none` 档）`submit_decision` 完整原生闭环、ZCode CLI `0.18.0` 零模型调用启动探针与无工具回读 RPC 结论、全量模型无关单元／集成回归与真实 `c4 0.9.0-rc.9` 闭环；
- 仍未通过实机原生模型回合验证的边界：五家 CLI 在审阅路由（`review` / `read` 档）下的 `submit_decision` 实机模型回合（已由模型无关集成测试覆盖，未另跑付费原生回合）、逼近 `512 KiB` 上限的超大合法参数原生回显，以及 Windows 11 与 Linux 上的五家原生 CLI 路由回合；此外 ZCode CLI `0.18.0` 的 `mcp-ready.json` 属服务端落盘屏障，不构成客户端工具注册完成的严格协议证明。
