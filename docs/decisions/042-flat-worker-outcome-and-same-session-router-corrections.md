# ADR-042：Worker 扁平三字段输出契约与路由同会话格式纠错

## 状态

已接受（开发者于 2026-12-25 审定方案与措辞；先于源码完成实现、本地验证、跨版本升级演练与 Mastra 独立审查后再递增 `0.88.0` 契约与包版本并部署）。本决定修订 [ADR-035](035-router-snapshot-queries-and-correction.md) 第 8 条（将 ZCode 与 DSH 纳入同会话格式纠错），更新 Worker 回合输出与请求契约，衔接 [ADR-007](007-neutral-core-and-single-current-contract.md)、[ADR-021](021-router-buddy-planes-and-routing-evidence.md)、[ADR-023](023-harness-integration-principles.md)、[ADR-025](025-harness-run-module.md)、[ADR-029](029-console-frontend-foundation.md) 与 [ADR-031](031-one-process-per-execution.md)。

## 背景

- **Worker v2 六字段输出契约存在明显“零消费冗余”与八股凑词负担。** 实查当前源码与日常黑板最近 244 个真实 Worker 回合：`decisions`（94.3% 非空，中位 374 B / p90 1.25 KiB）与模型自报的 `artifacts`（61.9% 非空，813 条自由字符串对 6 条对象）在状态机、续跑 `lastCheckpoint`、默认 `get` 与控制台前端均零消费，真实交付证据原本由黑板封存的 `sealedArtifacts` 承载；`attention` 下的五字段嵌套 `request`（`summary`、`attempted`、`neededWork`、`expectedArtifacts`、`acceptance`）与顶层 `summary` 重复，逼着模型乃至控制器自身在权限拒绝等简单场景下硬凑四段套话，并迫使原生 Schema 通道重复书写两份庞大的 `anyOf` 分支；非 Git / 纯文件夹（`checkout: "none"`）与 `.gitignore` 忽略产出场景下，旧 `artifacts` 数组同样不提供存在性或内容校验，真实可见性本就依赖 `summary` 与黑板固定的执行结果文件。
- **快速路由在无原生 JSON Schema 通道上因“围栏拒收 + 跨会话冷启重跑”产生严重延迟放大。** 日常黑板最近 11 次 ZCode 快速路由中有 9 次触发 `correctionCount = 1`（均为首轮回复带 Markdown 代码围栏或前置说明导致 `invalid-json`）；因 ZCode 与 DSH 仍声明 `same_session_corrections = False`，格式纠错关闭原会话、开启失忆新会话并附带最多 4,000 字符截断的旧答案，诱发模型误判截断并重复工具查询与深度推理（单次快速路由实测拉长至 477.2 秒、输出 38,481 tokens）。同时，长任务预览截断时未直接给出预览码点偏移量导致多余 `query_task` 往返，`query_details` 不带 `include` 易触及单页 32 条上限引起多轮串行翻页。

## 决定

### 一、Worker 输出契约 v3：扁平三字段与单一当前请求形式（`TURN_OUTPUT_VERSION = 3`）

1. **收敛新回合输出为三个顶层字段：`disposition`、`summary`、`needed`。**
   - `disposition`：普通 Worker 为 `"completed" | "attention"`；拥有委派权的 Lead 增加 `"waiting"`。
   - `summary`：必填非空且无 NUL 的 Markdown 报告，整份规范化 JSON 仍受 `64 KiB` UTF-8 上限约束。`worker.txt` 明确要求 `summary` 写明完成内容、交付路径（文件任务优先相对执行目录，覆盖 Git 跟踪、`.gitignore` 忽略与 `checkout: "none"` 纯文件夹产出）、关键取舍、验证结果与未验证/剩余事项；`attention` 时同时交代已尝试操作与受阻原因。
   - `needed`：`string | null`。`completed` 与 `waiting` 必须为 `null`；`attention` 必须为非空且无 NUL 的字符串，只陈述需要 Host 拍板、授权或介入的具体事项。移除 `remaining`、`decisions`、模型自报的 `artifacts` 及五字段嵌套 `request`。
   - **按通道保留最优约束**：MCP 完工工具（`worker_services.py`：ZCode、DSH、Antigravity）使用扁平三字段 `{disposition, summary, needed: ["string", "null"]}`，非法组合在当轮通过签名拒绝回执即时修正；原生 Schema 终答通道（`schema_worker.py`：Codex、Claude）保留极简三字段双分支 `anyOf`（`completed/waiting -> needed: null`，`attention -> needed: string`），在采样阶段阻止不可重试的终答组合错误；`protocol/turn_output.py` 作为唯一共享边界校验器对所有通道施加同一套 v3 语义规则，控制器生成的 `attention_outcome` 将被拒操作与尝试经过写入 `summary`、将待决动作写入 `needed`。
2. **统一 `workflow_requests` 活跃形态、续跑 `lastCheckpoint` 与控制台展示（schema 51 → 52）。**
   - `workflow_requests` 仍承载 Worker 请求与系统边界请求两类记录：Worker 请求在 `summary` 列保存 `needed` 行动文本，其 `payload_json` 不再重复存储 `summary` 与旧五字段（`attempted`、`neededWork`、`expectedArtifacts`、`acceptance`）；系统边界请求（路由失败、工作区越界等）保持既有的 `reason_code`、`decision_id` 与结构化载荷不变。
   - 新增显式迁移步 `schema_51_52.py`：仅对既有 Worker 请求行（按非空 `summary` 识别）执行一次性数据收敛，将旧请求摘要与 `neededWork`（兼容多条列表）及独有上下文合并为单一清晰行动文本写入 `summary` 并清理冗余旧五字段，不改动任何请求 ID、状态、响应绑定、回答历史或系统边界请求；所有运行时读路径（`_record_request`、`_request_view`、`requestSummary`、`maintenance_data.py` 与控制台 `parse.ts` / `types.ts`）只认新形态，不留旧五字段双读法。
   - 历史已封存的 `turn-output.json`、执行回执与签名证据绝不改写：`protocol/turn_output.py` 按封存版本分派重验（冻结 v1 `assistance` 与 v2 六字段规则，新写入与预检只接受 v3）；续跑构建 `lastCheckpoint` 时携带 `disposition`、`summary`（及非空 `needed`），若前轮为已封存的 v1/v2 且含非空 `remaining`，一次性将其投影并入检查点摘要文本；越界恢复后若从已封存的旧 `attention` 回合重建请求，先按封存版本投影为当前行动文本再写入。
   - 控制台 [TurnPane.tsx](../../apps/console/src/task-detail/TurnPane.tsx) 改为对所有已返回回合（含 Git 的 `attention` 回合）展示完整 `summary`，不再在 Git `attention` 回合隐藏报告；[DecisionPane.tsx](../../apps/console/src/task-detail/DecisionPane.tsx) 聚焦展示 `needed` 行动要求与系统边界信息，移除旧五字段与 `remaining` 展示及死翻译键。

### 二、快速路由提速：ZCode／DSH 同会话纠错、显式禁围栏与精准查询（修订 ADR-035 第 8 条）

3. **ZCode 与 DSH 启用真实同会话格式纠错（`same_session_corrections = True`）。**
   - **ZCode**（`buddy/harnesses/zcode/native_run.py`）：将会话创建、配置、订阅与快照挂载移出纠错循环，在同一会话上以新 `inputId` 顺序续发纠错提示（确保前一轮的 `turn.completed` 与 `state.updated(prompt_completed)` 均到达后再发下一轮）；`NoToolProtocol` 保持订阅事件序 `last_seq` 单调递增不归零，仅重置单轮状态字段（`turn_id`、`input_id`、`completed`、`settled`、`raw_answer`）；每轮按消息基线做增量 token 用量采集，避免同一会话累计值重复叠加；每个新确认的 `turn.started` 登记为工具证据根，取消或终态后统一关闭会话并排空 EOF。
   - **DSH**（`buddy/harnesses/dsh/native_run.py`、`dsh/session_content.py`）：将 `_open_session` 与 `_configure` 移出纠错循环，在同一 ACP 会话上顺序调用 `_prompt_and_observe`，每轮重置末段缓冲、`raw_bytes` 与 `prompt_stop_reason`；**将 `tools.close_root(session_id)` 后移至纠错循环彻底结束之后**，防止纠错轮合法快照查询被标记为迟到（`late`）；`DshSessionProjector` 改为按 `(session_id, prompt_id)` 区分多轮用户输入与回显边界，避免第二轮纠错提示被跳过或并入首轮文本段。
   - 两家驱动均支持初始轮加最多 2 轮同会话纠错（覆盖快速路由、可纠错审阅与维护面 `MaintenanceCorrection`），且绝不清空已签发快照账本或升级未确认停止为成功；仅无原生会话续跑能力的 Claude 保持 `same_session_corrections = False`。
4. **保持严格 JSON 边界，补齐显式禁围栏提示词与精准纠错措辞。**
   - `structured_call.py` 的 `structured_prompt` 明确要求直接返回裸 JSON 值、禁止 Markdown 代码围栏与前后缀解释；`run_observers.py` 修正易引起歧义的纠错后缀，同会话纠错明确要求保留原有判断、仅修正 JSON 格式且不重复查询快照。解析边界继续维持严格校验，不做宽容剥围栏或放宽硬边界。
5. **长任务截断提供显式 `taskNextOffset`，维持 16 KiB 分页上限并收紧 `query_details` 用法。**
   - `router_sequence.py` 在 `taskTruncated: true` 时直接计算并附带 `taskNextOffset = len(preview)`（实际预览字符串的 Unicode 码点长度），同步更新 `router.py` 投影白名单与 `snapshot_query.py` 的 `query_task` 工具说明，消除模型自数预览长度引发的多余查询。
   - 维持 `MAX_QUERY_RESULT_BYTES = 16 KiB` 不直接放大（规避 ZCode CLI 0.18.0 单次 50,000 字节等 harness 截断导致签名回执与覆盖率作废的风险），而在 `router_selection.txt` 中明确先用 `query_compare` 缩小候选，再携带精确 `include` 字段调用 `query_details`，避开全字段展开触发 32 条分页上限。

## 考虑过的方案

- **保留四字段（含 `remaining: string[]`），仅删除 `decisions`、`artifacts` 并压扁 `request`。** 最强理由是 `remaining` 在历史 75% 回合中非空，在 `TurnPane` 与续跑 `lastCheckpoint` 里能把未验证项从正文中独立拎出。未采用：经核查黑板没有任何状态机分支依赖 `remaining`，独立数组仍要求模型把“做了什么”与“没做什么”拆写两处；将未验证/剩余事项收进 Markdown `summary` 后结构更精简，且通过对旧 v1/v2 封存做一次性检查点投影即可无损衔接跨版本续跑。
- **为非 Git / `.gitignore` 产出增设结构化 `paths: string[]` 字段。** 最强理由是为未受 Git 管理的目录提供固定路径槽位。未采用：黑板并不替 `checkout: "none"` 或忽略文件校验或复制路径，模型自填的路径数组既无机械验证也易与正文重复；通过提示词要求在 `summary` 中显式写出相对路径即可满足审阅与续跑需求，且不引入新的伪结构化负担。
- **Codex／Claude 也完全移除 `anyOf`，改用全扁平 `needed: ["string", "null"]`。** 最强理由是五家 harness 共用同一份字面 Schema。未采用：原生 Schema 通道没有 MCP 同轮退回纠错机会，去掉 `anyOf` 后采样层不再阻止 `completed + 非空 needed` 或 `attention + null`，一旦出错会直接令整轮执行失败；三字段双分支 `anyOf` 体积微乎其微，保留它在零成本下锁死了终答合法性。
- **在解析层自动剥离 `` ```json ... ``` `` 围栏，或直接放大 `snapshot_query.py` 的 `_PAGE_BUDGET`。** 最强理由是前者能零轮次消化围栏、后者能直接减少分页次数。未采用：解析层宽容剥围栏会在边界引入两套输入形态且无法覆盖带前置说明的回复，用“显式禁围栏 + 同会话秒级纠错”更干净通用；单次工具返回预算受 `snapshot_mcp.py` 签名外壳与各 harness 截断阈值共同约束，且 `query_details` 翻页主因是全字段展开触碰 32 条上限，直接放宽字节上限弊大于利。

## 影响

- **收益。** Worker 输出契约与提示词大幅减负，消除零消费字段与八股凑词，修复 Git `attention` 回合在控制台隐藏报告的体验缺陷，保持非 Git 与忽略文件场景下的信息完整性；ZCode 与 DSH 路由纠错不再冷启重跑、不再丢快照记忆与误触发长思考，长任务续读消除偏移误判，路由详情查询减少无效全字段翻页。
- **代价。** 变更 Worker 回合输出契约（`TURN_OUTPUT_VERSION` 2 → 3）、SQLite 存储形态（`SCHEMA_VERSION` 51 → 52）与 `CONTRACT_VERSION`（`0.87.0` → `0.88.0`），升级安装前需排空活跃执行并同步更新 Mesh 双端节点；ZCode 与 DSH 原生驱动及对应模拟测试需适配单会话多轮生命周期；现有未实测的五家真实 CLI 交付与提速幅度仍须在实现后以实跑数据确认。
- **冲突核查结论。** 与长期协作约定及既有 ADR 无隐含冲突：显式修订 ADR-035 第 8 条，严守 ADR-007（0.x 无兼容外观与边界单一校验）、ADR-021（独立单步迁移链与升级下限不变）、ADR-025（AST 跨侧导入门禁）、ADR-029（控制台信息层级与清晰度）与 ADR-031（历史封存永不改写与跨契约停服围栏）。
- **验证边界。** 本决定仅在开发者确认后落盘为文档，尚未修改源码、递增 `0.88.0` 或安装至日常环境；后续须完成全量 Python／前端检查、跨 v1/v2/v3 混合样本真实升级演练、五家通道边界验证、无头控制台视觉复核及 Mastra 独立交叉审查后，方可装机发版。
