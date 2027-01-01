# ADR-041 执行计划（`0.87.0` 预备实现，交叉审查前暂不升版）

本计划对应 [ADR-041](../../decisions/041-directed-mesh-pairing-and-c4-rc8.md)。按开发者要求，先完成全部代码、测试、控制台打包资源与文档，经独立验证及 Mastra 只读交叉审查收口后，再统一执行 `0.87.0` 版本号与契约签名更新、`sin` 桥接器 `rc8` 升级及双机安装。

## 关键约束

- **暂不升版与暂不更新契约签名**：`pyproject.toml` 保持 `version = "0.86.12"`、`protocol/contracts.py` 保持 `CONTRACT_VERSION = "0.86.0"`、`tests/python/protocol/contract_signatures.json` 与双语 `README` 中的 wheel 版本暂不修改（仅更新依赖 `c-two[fastdb]==0.13.0rc8` 与 `uv.lock`）。升版前 `tests/python/protocol/test_contract_version.py` 预期仅在 `BuddyControl` / `NodePairing` 签名门禁处作为刻意保护栓失败，待审查后升至 `0.87.0` 时一次对齐。
- **零 0.x 兼容冗余**：`hmb-pair://` 要求 `direction` 字段；`mesh_pair` 删除 `bidirectional` 参数；`claim_invite` 移除旧 `bidirectional` 布尔字段，统一用 `direction` 与恒定 `reverseToken` + 条件响应 `token`。
- **不碰日常运行环境**：所有测试均在私有根下执行；`c4 0.9.0-rc.8` 实测使用被忽略的 `tmp/c4-rc8/` 二进制，不覆盖日常 `~/.local/share/hey-my-buddy/bin/c4`。

## 批次划分

### Batch 1：后端协议、配对状态机、撤权同步、`c-two 0.13.0rc8` 与 `c4 0.9.0-rc.8`

- **依赖与 `c4` 清单：**
  - `pyproject.toml`：`c-two[fastdb]==0.13.0rc8` 并刷新 `uv.lock`；
  - `src/hey_my_buddy/protocol/c4-manifest.json`：更新为 `0.9.0-rc.8` 及六平台字节数与 SHA-256；
  - `src/hey_my_buddy/protocol/c4_relay.py`：从 `_MANIFEST["minimumVersion"]` 动态解析 `_MINIMUM` 并同步错误提示文案。
- **协议与请求模型：**
  - `src/hey_my_buddy/protocol/mesh_link.py`：`validate_invite` 强制校验 `direction` 为 `"one-way"` 或 `"bidirectional"`；
  - `src/hey_my_buddy/protocol/node_control.py`：`PAIRING_FACT_SCHEMAS["claim_invite"]` 请求改为含 `direction` 且恒含 `reverseToken`／`reverseRelayRoute`／`reverseInputRoute`，响应 `token` 为可选字段（仅 `bidirectional` 携带）；
  - `src/hey_my_buddy/protocol/contracts.py`、`protocol/requests.py`、`cli/main.py`、`console/server.py`：新增 `mesh_invite_revoke`（CLI `mesh-invite-revoke`、`MeshInviteRevokeRequest`、`CONSOLE_OPERATIONS` & `CONSOLE_NETWORK_OPERATIONS`）；`MeshInviteRequest` 新增 `direction: Literal["one-way", "bidirectional"] = "one-way"`；`MeshPairRequest` 移除 `bidirectional`。
- **配对与撤权状态机：**
  - `src/hey_my_buddy/blackboard/service/mesh_pairing.py`、`daemon.py`、`service.py`：
    - `invite(bridge_id=None, direction="one-way")` 写入 `direction`、替换同桥既有未兑现邀请、绝不落盘明文 secret、返回 `{link, inviteId, bridgeId, direction, expiresAt}`；
    - 新增 `active_invites()`（脱敏元数据）与 `revoke_invite(invite_id)`（幂等作废未兑现邀请）；
    - `_claim_invite` 与 `_pair_invitation`/`_pair_on_bridge` 实现 `one-way = 发起方 → 加入方` 与 `bidirectional = 双向`，按需核对出/入站冲突以支持同桥单向无缝升双向；
    - `daemon._verify_pairing_node` 先 `allow_peer` 并对新入网节点的瞬时 `C4_UNAVAILABLE` 做有界短重试（鉴权/身份错立拒）；
    - 修复 `service.inbound_revoke`：仅当同桥已无该 `peerNodeId` 活跃出站节点时才调用 `forget_peer`。
- **30 秒鉴权撤权同步与读面：**
  - `src/hey_my_buddy/blackboard/service/execution_scheduler.py`：识别 `724 / AdmissionDenied / NODE_AUTH_FAILED / FORBIDDEN`，登记/清理每节点 `authRevoked` 态，消除 1 秒重试风暴并清理对应 `catalog-sync:<nodeId>` 噪声；
  - `src/hey_my_buddy/console/reads.py`：`nodes_live` 增加 `activeInvites` 与 `authRevokedNodeIds`。
- **Python 测试覆盖：** 更新并补充 `test_mesh_link.py`、`test_node_control_contract.py`、`test_mesh_pairing_state.py`、`test_node_network_pairing.py`、`test_multi_bridge.py`、`test_mesh_real_c4.py`、`test_c4_relay.py`、`test_c4_install.py`、`test_cli.py`、`test_console_nodes_live.py`、`test_console_bridge_errors.py`、`test_console.py`、`test_execution_scheduler`（鉴权撤权检测）等。

### Batch 2：控制台 `#mesh` 界面、倒计时作废、只读预览、方向/撤权展示与文档

- **前端类型与状态：** `apps/console/src/nodes/types.ts`、`use-mesh-sharing.ts`、`topology.ts`（接入 `activeInvites`、`authRevokedNodeIds`、`mesh_invite_revoke`、`sessionStorage` 同页缓存与服务端驱动 `MM:SS` 倒计时）。
- **组件与样式：** `NodesView.tsx`、`NodeInspector.tsx`、`LocalInspector.tsx`、`BridgeInspector.tsx`、`PeerInspectors.tsx`、`MeshCanvas.tsx`、`nodes.css` 及中英 i18n `zh/nodes.ts`、`en/nodes.ts`：
  - 顶栏三按钮收口为 `添加桥接`（未配置 `配置桥接`）／`加入 Mesh`／`接入设备`，全页统一术语为 `组网链接`；
  - 发起方增加 `仅向对方派发`（默认）／`双向互派` 切换、按钮瘦身为 `生成组网链接`、10 分钟单次有效外置 `text-hand` 琥珀橙提示、活跃态显示实时 `MM:SS` 倒计时与真实后端 `关闭链接`；
  - 加入方移除方向选择器，粘贴 `hmb-pair://` 后只读预览发起方与方向并提交 `{ target }`；
  - 远端节点详情展示推导出的 `协作方向`，对 `authRevokedNodeIds` 展示「对端已撤销授权」警示与解绑入口；入站设备按钮改称 `撤销入站` 并写清仅断入站语义。
- **前端测试、合成预览与文档：** 更新 `nodes.test.tsx`、`execution-nodes.check.ts`、`design-rules.check.ts`、`tests/probes/macro_task_console_preview.py`，重建 `src/hey_my_buddy/console/assets/`，补充 2x 无头像素截图自审，并同步更新 `docs/reference/console.md`、`docs/reference/operations.md` 与 `skills/hey-my-buddy/references/operations.md`。

### Batch 3：并入 ADR-022 2026-12-24 修订（方案 B1：退役 `expected-duration` 提醒、时间线橙色超时标线与 SQL `schema 50 → 51`）

- **黑板提醒与存储清理（`schema 50 → 51`）：**
  - `src/hey_my_buddy/blackboard/tasks/reminders.py`：移除 `expected-duration` 扫描、倍数计算、`next_expected`、`view().expectedMultiple` 与 `status().overdue`；仅对 `CODING_HARNESSES` 计算 `native-silence`，`deadlines` 为空时返回 `None`；
  - `src/hey_my_buddy/blackboard/store/db.py`、`schema_50_51.py`、`upgrade.py`、`blackboard/tasks/macro_task_deletion.py`：`SCHEMA_VERSION = 51`，重建 `attempt_reminders` 清除 `expected-duration` 行并删去 `kind`、`expected_multiple`、`task_id`、`delivered_at` 及 `attempt_reminders_expected_idx`，`silence_started_at` 改为非空且无条件唯一，保留 `sqlite_sequence` 高水位、已有 `native-silence` 记录与历史 `events` 表原文；同步更新 `AGENTS.md` 升级链说明（50 已在真实黑板运行、51 待安装）；
  - 保留 `expectedSeconds` 提交校验、Router 协议 20 与 `blackboard/routing/evidence.py::_loads()` 的 `load.wait.overdue` 排队估算。
- **控制台与合成预览：**
  - `apps/console/src/macro-task-types.ts`、`types.ts`、`task-detail/{types,parse,Header,TurnPane}.*`、`i18n/{zh,en}/shell.ts`：移除执行提醒 `overdue` 字段与“已超过预期”徽标；
  - `apps/console/src/timeline/Tracks.tsx`：移除由 `startAt + expectedSeconds` 自行绘制的橙色 `expected-mark`（保留中性预期时长读数与静默尾段 `silent-tail`）；
  - `tests/probes/macro_task_console_preview.py`：移除执行提醒 `overdue` 字段与 overrun 夹具断言；重建 `src/hey_my_buddy/console/assets/` 并核查 4 张 README 时间线图是否受影响。
- **测试、参考文档与样本迁移演练：**
  - 更新受影响 Python 提醒/消息/删除/升级链测试（新增 `test_schema_50_51.py`，更新 `test_upgrade_fixture.py`、`test_current_core.py` 等）、前端单测、无头 Playwright 测试与参考文档（`docs/reference/{host,workflow,usage,cli,console,macro-tasks,architecture}.md`）；
  - 在真实日常黑板的隔离导出样本上执行 `schema 50 → 51` 升级与故障回滚演练，并由 Mastra 对 Batch 3 增量做一轮只读交叉审查。

### 收口与交叉审查

1. 独立验收 Batch 1、Batch 2 & Batch 3 差异，跑通完整 Python 检查（含真实 `c4 0.9.0-rc.8`）、前端 `typecheck`、单测、无头 Playwright 与 2x 截图核验及隔离样本 `50 → 51` 升级回滚演练；
2. 委派 `Mastra` 对 Batch 3 增量做一轮只读交叉审查（Batch 1/2 已审查收口），自主筛选修复真实缺陷并复验；
3. 统一递增 `0.87.0`（`pyproject.toml`、`uv.lock`、`CONTRACT_VERSION`、`contract_signatures.json`、`test_contract_version.py`、双语 `README`）、跑通最终全量门禁，再执行 `sin` 桥接器 `c4 0.9.0-rc.8` 升级与 macOS／Windows 11 双机实装验收。
