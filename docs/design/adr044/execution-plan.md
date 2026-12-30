# ADR-044 执行计划：路由选择私有工具交付（`submit_decision`）与 ZCode MCP 就绪屏障

本计划衔接 [ADR-044](../../decisions/044-router-selection-submit-tool-and-zcode-mcp-readiness.md) 与实现阶段微任务，按零兼容外观、每波提交均可独立通过检查套件的原则划分为四波。

## 波次 1：ZCode MCP 就绪屏障、观察器前置与数据槽／包装兜底（可独立验收）

- **目标**：在不改动路由选择协议版本（仍为 v20）的前提下，落地 ADR-044 第 3 条末尾与第 9 条全部边界修补，并同步覆盖 ZCode 路由与 Worker 路径。
- **涉及文件**：
  - `src/hey_my_buddy/buddy/harnesses/session_receipts.py`：`snapshot_result_failed` 捕获 `(ValueError, KeyError, TypeError, IndexError)`，使畸形原生返回平稳退化为 `None`。
  - `src/hey_my_buddy/buddy/roles/snapshot_mcp.py` 与 `src/hey_my_buddy/buddy/roles/session_mcp.py`：在向 stdout 刷出 `tools/list` 响应后，于私有配置同目录原子写入固定内容 `mcp-ready.json`（重复 `tools/list` 幂等跳过）。
  - `src/hey_my_buddy/buddy/harnesses/zcode/native_run.py`：在 `_final_message_rounds` 与 `_micro_task_turn`（覆盖 `session/create` 与 `session/resume`）的 `_open_root` 之前统一安装轻量启动事实观察器（保留既有反向请求处理、不提前激活 Worker `RootTurnEvidence`）；`_checked_root_session` 确认 `session_id` 后、`_configure_root` 之前执行方案 Z1 就绪等待（受总截止、取消信号与 `10 s` 上限约束，持续 `connection.pump()` 等待 `mcp-ready.json`；若 `process/mcpTelemetry` `kind == "session_startup"` 先于标记到达且无明确失败状态，给予 `500 ms` 宽限等待落盘，明确失败或超时则中止）。
  - `src/hey_my_buddy/buddy/harnesses/zcode/tool_evidence.py`：`explains_tool_frame` 对已确认工具名、根身份、调用 ID 与事件类型的合法挂载工具调用，将其 `input` / `arguments` 参数槽按纯数据对待，不递归触发 `carries_tool_marker`（继续扫描外层与兄弟字段）。
  - `src/hey_my_buddy/buddy/harnesses/zcode/session_content.py`：复用 `snapshot_result_failed` 将 ZCode `success = true` 包装的签名错误投影为 `status = "failed"`。
- **验证**：`uv run --frozen python -m hey_my_buddy.cli.checks tests/python/buddy/harnesses/zcode tests/python/buddy/harnesses/test_snapshot_mounts.py tests/python/cli/test_repository_hygiene.py`。

## 波次 2：协议 21、单账本 `submit_decision`、统一选择投影、五家驱动与黑板终判

- **目标**：一次性无分叉落地 ADR-044 第 1–8 条核心契约与五家 harness 驱动改造，删除 `FastCorrection` 与纯文本终答分叉。
- **涉及文件**：
  - `src/hey_my_buddy/protocol/router_selection.py`：`VERSION = 21`，`MAX_NOTE = 4000`、`MAX_NOTE_BYTES = 16384`、`MAX_REF_BYTES = 4096`，`evidence.kind` 补齐 `"modelProfile"`；`validate_answer` 仅接受对象、单遍无短路安全收集全部错误（显式追踪 `candidate_valid`/`preferred_valid`/`domain_valid`，先按硬越界优先于格式错定主码再截断至 8 条）；派生对外 `submit_decision` `inputSchema`（省略 `maxLength`、描述与 `structured_schema.py` 隔离）。
  - `src/hey_my_buddy/protocol/tool_evidence.py`：保持版本 `4`，提供协议 21 成功选择发布的唯一已核验成功 `submit_decision` 根调用核对能力。
  - `src/hey_my_buddy/buddy/harnesses/session_receipts.py`：`verify_snapshot_reply` 核验后同时暴露已验签 `response` 供单账本提取错误主码与 `bound`。
  - `src/hey_my_buddy/buddy/roles/snapshot_mcp.py`：分离 `_MAX_REQUEST_BYTES = 512 KiB` 与 `_MAX_LEDGER_ROW_BYTES = 64 KiB`；路由挂载单独分派 `submit_decision`；单独占锁内复用持锁流读账本并原子完成 `decision-already-accepted` / `MAX_SUBMIT_ATTEMPTS = 4` / `submit-retries-exhausted` / 校验 / 预算内迭代裁减签名错误（永不丢 `code`/`bound`/`remainingRetries`）/ `< 1 KiB` 接受回执 / 追加账本与 `fsync`（不写 `submitted-decision.json`）；`verify_calls` 按 `receiptSeq` 归并提交结论并直接从已验签 `call["arguments"]` 投影决策与 `callId`，计算 `correctionCount = max(0, 实际校验提交数 - 1)`。
  - `src/hey_my_buddy/buddy/harnesses/snapshot_mount.py`：显式区分验签失败与合法零覆盖，向上返回已核验提交结论。
  - `src/hey_my_buddy/buddy/harnesses/run_contract.py` 与 `base.py`：`RunRequest.output_schema` 放宽为可选并施加边界互斥校验；`RunValue` 增加可选 `rejection_code`、`rejection_bound`、`call_id` 与 `schema_status = "unsubmitted"`。
  - `src/hey_my_buddy/buddy/roles/`（`run_observers.py`、`structured_call.py`、`run_execution.py`、`inline_run.py`、`router.py`、`texts/router_selection.txt`）：删除 `FastCorrection`、`structured_call.correction_code` 与选择纯文本纠偏路径；拆出独立 `NoToolObserver`（供 `MaintenanceCorrection` 继承）与无条件启用审阅工具检查的 `ReviewObserver`；统一 `_fast_result` / `_review_result` 选择投影（消除 `_fast_result` 只读 `raw` 缺陷，成功与拒收耗尽均透传 `correctionCount`）；取消 `router.py` 重复读取冻结快照做二次校验；更新提示词明确要求调用 `submit_decision` 交付（含 `buddyId = null` 弃选）。
  - 五家驱动：`codex/native_run.py`、`claude/config.py`、`claude/native_run.py`、`dsh/native_run.py`、`antigravity/native_run.py`、`zcode/native_run.py`——移除四家 `_json_package` 64 KiB 对 `RunValue.parsed` 的误用（统一走 `MAX_VALUE_BYTES = 512 KiB`）；Codex 省略 `outputSchema` 并解除 final `agentMessage` 交付依赖；Claude 省略 `--json-schema`、修正 `structuredOutputSource` 且不覆写 `correction_count`；DSH/Antigravity 空终段文本不丢值与完成证据；ZCode 空终段响应不记未知事件；五家统一在流结并完成 `verify_mounted_calls` 后构造 `RunValue`。
  - `src/hey_my_buddy/blackboard/routing/router_sequence.py` 与 `decision.py`：移除选择 `outputSchema`；`_publish_select` 将全部原生正常结束结算（含 `router-no-answer`）纳入 `_tool_evidence_problem` 与 `usage.toolCalls` 核验；显式钉死协议 21 + v4 + 唯一已核验成功 `submit_decision` 根调用；补齐协议 v20 历史回放与 v21 发布测试。
- **验证**：先跑受影响目录聚焦检查，验收前跑完 `tests/python/protocol`、`tests/python/buddy`、`tests/python/blackboard/routing` 与 `tests/python/cli/test_repository_hygiene.py`。

## 波次 3：控制台会话视图与参考文档同步

- **目标**：落地 ADR-044 第 10 条前端展示与参考文档对齐。
- **涉及文件**：
  - `apps/console/src/types.ts`：`Decision.evidence.kind` 补齐 `"statistics" | "summary" | "modelProfile"` 并保留 `"annotation"` 与 `"file"`。
  - `apps/console/src/session-view/rows.ts`、`SessionPanel.tsx` 及调用方：优先依据已核验接受的 `submit_decision` `callId` 与决策对象渲染结构化 `answer` 卡片，拒收尝试保持失败调用记录可见；同步更新控制台单测、Playwright 检查与 `src/hey_my_buddy/console/assets`。
  - `docs/reference/decision.md`（及受影响的参考文档）：更新路由选择协议 21、`submit_decision` 工具交付、单账本验签与 ZCode 就绪验证边界。
- **验证**：`npm --prefix apps/console run typecheck`、受影响 Vitest 与无头 Playwright 检查、无头截图视觉核验，以及 `tests/python/console` 与 `tests/python/cli/test_repository_hygiene.py`。

## 波次 4：受控原生探针、全量检查、Mastra 交叉审查与 `0.90.0` 发版装机

- **受控原生探针（付费／原生调用前逐次请开发者批准）**：
  1. ZCode CLI `0.18.0` 零模型调用探针：核查是否存在客户端已注册 MCP 工具读回 RPC，并验证方案 Z1 就绪屏障在冷启动与重连路径上的稳定性。
  2. 五家 harness 受控原生探针：覆盖缺必填字段、错误类型、未知字段、非法枚举、过长文本、超量引用及同回合随后合法提交，实测 `contentItems`/`is_error`/`rawInput` 回显、空终段文本流结与结束步延迟；若任一家本地拒收并发出无签名调用事件，按 ADR-044 第 5 条统一放宽对外 `inputSchema`（绝不豁免 `verify_calls`）。
- **收口与升版**：
  - 全量跑通 `uv run --frozen python -m hey_my_buddy.cli.checks` 与控制台 Playwright 套件。
  - 委派 `Mastra` 做一轮只读交叉审查并自主筛选收口。
  - 递增 `0.90.0`（`protocol/contracts.py`、`pyproject.toml`、`uv.lock`、`tests/python/protocol/contract_signatures.json`、`README.md`、`README.zh-CN.md`），记录验收报告至 `docs/acceptance/adr044/`，排空活跃执行与排队自主工作后装机并同步升级 Mesh 双端节点。
