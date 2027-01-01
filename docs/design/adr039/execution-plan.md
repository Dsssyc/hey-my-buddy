# ADR-039 执行计划

本计划将 [ADR-039](../../decisions/039-personal-mesh-and-unified-service.md) 拆分为 4 个顺序批次在分支 `socu/adr039-personal-mesh` 交付，每批均须通过独立验收与聚焦检查后再推进下一批，最终冻结 `CONTRACT_VERSION = "0.84.0"`、`SCHEMA_VERSION = 48` 并完成双平台升级回滚与实战联调。

## Batch 1：单进程统一基座、按尝试隔离、双库升级栅栏与 `schema 48`

- **进程内执行节点基座与跨侧装配**：重构 `buddy/node/daemon.py` 为可嵌入的 `NodeRuntime`（移除 `board-ipc`、`node-owner.lock` 独立守护外壳与 `local_node.py` 子进程启动）；新增 `cli/daemon.py` 作为统一守护进程组合入口，经窄注入接口将 `NodeRuntime` 与 `blackboard/service/daemon.py` 装配在同一进程内（守住 `tests/python/cli/test_repository_hygiene.py` 零新增跨侧导入），本地黑板通过同进程直接适配器访问本机 `NodeRuntime`，保留 `exec-ipc` 上的 `NodeExecutionSink` 与 ADR-031 独立执行子进程热重启续接能力。
- **按完整尝试键严格隔离本机与远端**：全链路废除进程级 `board_state is not None` 判定（覆盖 `buddy/node/daemon.py`、`supervisor.py`、`archive.py`、`fetch_input`、`cleanup_workspace`、`delete_sessions` 与 `_ExecutionSink`），统一以 `board_id == local_board_id` 区分本机与远端，远端 `NodeControl` 预分派 `724` 鉴权显式拒绝冒充 `local_board_id`，并补齐双黑板同 `attemptId` 隔离回归测试。
- **退役独立执行节点形态与双库停服/升级安全**：删除 `protocol/local_node.py`、`buddy/node/cli.py`（`node-init`/`node-run`/`node-rotate-key`）及 `ENTRY_MODULES['node']`；同步更新 `install/entrypoints.py`（`daemon -> hey_my_buddy.cli.daemon`、`SERVICE_ROLES`）、`cli/checks.py`、`protocol/transport.py` 及旧入口测试；`install/launcher.py:entry_modules(target)` 改为读取目标运行时自身携带的 `entrypoints.py`（保证 `0.84.0 → 0.83.2` 回滚准确启动旧守护进程）；`install/upgrade.py` 实现 `board.sqlite3` + 全账本 `local-node/node.sqlite3`（`stopped = 0 OR status IN ('sealing','cleaning')`）双库空闲栅栏、升级自 `0.83.2` 时调用前代运行时 `stop_local_node` 的一次性交接与 `upgrade.json` 全入口栅栏；统一 `service_control stop` 在存在未结本板或入站尝试时返回 `stopped: false` + `unresolvedInboundAttempts` 并继续保持监护与控制台存活。
- **可公布默认节点名、`schema 47 → 48` 与基础网格身份**：本机默认 `node_name` 改为非保留可公布名（`mac-<nodeId[:4]>` / `win-<nodeId[:4]>` / `linux-<nodeId[:4]>`），`executionTarget: "local"` 恒按 `is_local = 1` 解析，配对同名冲突自动生成不冲突本地 `alias`；新增独立迁移 `schema_47_48.py`（`execution_nodes.account_scope`、`peer_board_id` 与非空唯一索引）、扩充升级夹具并更新 `tools/export_board_sample.py`（显式保留 `account_scope`、强制置空 `peer_board_id`）；`resolve_c4_binary()` 自动探测私有 `bin/c4(.exe)`，联网 `relayId` 固定采用不可变 `hmb-node-<nodeId>`（允许 `clusterSecret` 留空自动生成 256-bit 随机值）。
- **Batch 1 验收门禁**：`test_repository_hygiene.py`、存储与升级链全量测试（`test_upgrade_fixture.py`、`test_schema_46_47.py`、新增 `test_schema_47_48.py`、`test_current_core.py`、`test_export_board_sample.py`）、执行/热重启/取消/双板同 `attemptId` 隔离测试与 `entry_modules` 跨版本回滚测试。

## Batch 2：三路 `c4` 聚合监管、零拷双路径配对、单向/双向撤销与 `node-owner-stop` 结算

- **三路 `c4` 运行时聚合监管与种子持久化**：升级 `protocol/c4_relay.py` 的 `C4RelaySupervisor` 支持单 `c4 relay` 挂载多 `cc.Runtime`、聚合监听全部 3 路 `connection_events()`、全就绪后发布 `relay.json`、单路注册丢失重注册与失败清理；持久化活跃同伴种子至按 `(bridge, clusterSecret)` 指纹分网隔离的私有 `network/known-peers.json`（上限 32 条，换网/`force-leave`/撤销同步清理）。
- **零拷去中心化配对与精简 CLI**：在 `protocol/` 新增零 pickle `NodePairing` CRM（`@cc.transfer(ENVELOPE_SPEC, ENVELOPE_SPEC)`，挂在 `hmb-pair-<nodeId>`）；实现 `hmb-mesh://` 一键导出/加入、同网 `hmb-pair-*` 自动发现与最小 `preview`、6 位 SAS 交互配对（`challengeHash` + `challengeSecret` + 串行状态机 + TTL 180s + 上限 16 + 双向可恢复提交并校验对方 `nodeBoardId`）、10 分钟单次 `hmb-pair://` 票据（原子绑定首兑者 + 60s 重放幂等）；提供精简 CLI 命令（`mesh-configure` / `mesh-link` / `mesh-join` / `mesh-invite` / `mesh-pair` / `mesh-requests` / `mesh-approve`）并彻底退役远端 `NodeControl.node_stop`。
- **入站元数据、体面撤销与 `node-owner-stop` 跨板结算**：私有 `node-config.json` 维护入站授权元数据（`token`、`peerNodeId`、`peerNodeName`、`pairedAt`、`state: active | draining-revoked`，绝不伪造出站 `execution_nodes` 行），撤销入站时若尚有未结尝试先进 `draining-revoked` 阻断新派发而放行查询/取消/领取；`local-node/node.sqlite3` 补充非敏感展示字段（`accepted_at`、`started_at`、`finished_at`、`display_harness`、`display_model`）；打通 `stopInitiator = "node-owner"` / `terminationReason = "node-owner-stop"` 绑定尝试键、`ledgerId` 与摘要的跨板原子结算为 `cancelled`（正常回执仍优先）。
- **Batch 2 验收门禁**：真实 `c4` 三节点双路径配对（6 位 SAS、拒绝、超时、半提交恢复、`hmb-pair://` 票据与重放/防抢兑）、三路单路掉线重注册、`draining-revoked` 排空、`node-owner-stop` 五场景结算回归测试，以及在 Windows 测试机经 Worker buddy 复跑单进程 3-CRM Named Pipe 探针。

## Batch 3：单源目录与启用态同步、`accountScope` 分组隔离与控制台后端读面

- **单源目录快照与显式刷新分离**：`NodeControl` 拆分为 `get_catalog_snapshot`（`@cc.read @cc.stream`，直读目标已提交权威目录与启用态，不触发探测、不推进 ADR-027 缺席计时）与 `refresh_harnesses`（进入目标板同一 `HarnessHealth`/`catalog_store` 刷新协调器）；`node_info` 返回覆盖全部可同步目录事实的规范 `catalogDigest`，本机有效变更合并触发 `node_changed`（镜像写入不回播），发起侧重连/通知/低频空闲核对自动拉齐。
- **跨板启用态透传与 `accountScope` 分组**：新增 `NodeControl.set_local_buddy_enabled`（严格按 `(harness, provider, model, effort)` 映射）；发起侧跨机启用态写入放在 SQLite 写事务与控制台全局锁之外执行（多节点部分成功明确回报、迟到回包不覆写新值、离线返回明确只读原因而本地偏好/别名/备注保持离线可编辑）；更新 `default_concurrency_group(db, node_id, ...)` 按 `account_scope` 分流并新增切换 `separate` 成员预览与拆分接口。
- **控制台后端实时读面**：解除 `console/reads.py` 对 `/_peers` 链路明细的屏蔽，提供覆盖拓扑遥测、同网发现节点、待审 SAS 配对与本机入站执行（含一键停止与撤销入站）的独立读面及命令端点。
- **Batch 3 验收门禁**：跨节点双向目录与启用态同步（零回环）、离线只读/偏好可改、ADR-027 不误退、`separate` 不串组与控制台后端 API 回归测试。

## Batch 4：冻结 `0.84.0` 契约、一级「节点」动态拓扑前端、并发/冷却减噪与双平台总验收

- **契约冻结与前端交付**：递增 `pyproject.toml` 与 `CONTRACT_VERSION` 至 `0.84.0` 并完善 `tests/python/protocol/test_contract_version.py`（固定 `NodePairing`、`NodeControl`、`NodeExecutionSink`、`BoardInput` 与新事实格式）；按已确认静态设计稿实现一级 `节点` 页签（`任务 | 节点 | Buddy | 设置`）、声明式 SVG 动态拓扑画布与右侧上下文检查器，并移除 `Settings` 下的旧 `ExecutionNodesSection` 与旧 `NodeActionDialog`；在 `ModelDrawer` 增加就地编辑并发上限，在并发/冷却子页默认折叠单模型未改动默认组；更新中英文 i18n、构建打包前端产物并同步更新 `AGENTS.md`、`docs/reference/` 与双语 `README`。
- **双平台总验收与实战部署**：跑通前端 `typecheck`、全量前端单测、新增节点画布 Playwright 浏览器几何/无障碍检查并 2x 无头截图人工读图核验；跑通全量 `uv run --frozen python -m hey_my_buddy.cli.checks` 及 `0.83.2 → 0.84.0`（含故障回滚）与 `0.84.0 → 0.84.1` 热换演练；推送前经 `Mastra` 做跨平台/CI 只读审查；最终升级本机 macOS 日常服务至 `0.84.0`，并经 Worker buddy 清理 Windows 开发机旧独立 `execution-node`、安装启动 `0.84.0` 统一服务（保持未组网状态，交由开发者人工走完完整组网体验）。
