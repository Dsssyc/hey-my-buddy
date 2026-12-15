# ADR-038 阶段 1 验收记录（单机执行节点底座收敛与 0.80.0 升级）

本记录对应 [ADR-038](../../decisions/038-execution-nodes-and-cross-machine-delegation.md) 的阶段 1（单机执行节点底座收敛），在独立实验分支 `socu/adr038-distributed-nodes` 上完成 6 个批次的实现、独立审查、真实升级/回滚/热换演练与双平台核验。本阶段尚未安装至开发者的日常环境，也未向 `main` 合并或发布。

## 验证范围与最终代码基线

基线为已发布版本 `0.79.1`（提交 `352d45b2d`，契约 `0.79.0`，schema 44，C-Two IPC 17）；阶段 1 最终代码提交为 `79ddc71e50c79bec78bb67bd018e74fe45f53ce0`（版本 `0.80.0`，契约 `0.80.0`，schema 45，`c-two[fastdb]==0.13.0rc6` IPC 18）。

- `7ee90e069`：Track 0 实证探针笔记与 ADR-038 定稿。
- `09a09c3c2`：升级 `c-two[fastdb]==0.13.0rc6`、`CONTRACT_VERSION = "0.80.0"`，新增零 pickle `NodeControl` 与 `NodeExecutionSink` 契约及四维签名钉死。
- `8038c6947`：纯标准库 `schema_44_45.py` 迁移步骤与双 schema `tools/export_board_sample.py`。
- `e63f68db2`：原子启用 `SCHEMA_VERSION = 45`、五元组 `complete name`（`<nodeAlias> / <harness> / <provider> / <model> / <effort>`，本机默认别名 `local`）与 `executionTarget` 目标约束（默认 `"local"`，先目标后 `pin`）。
- `ec87edde8`：抽离不依赖数据库的共享工作区原语并实现独立进程本地执行节点（`buddy/node/`）与 `protocol/node_client.py`。
- `47b9c3b79`、`41b11f766`：生产执行、发现、会话删除与双进程安装/升级/清场全量切流至本地执行节点；修复 Windows 紧凑尝试目录、临时文件关闭后删除与测试停服路径。
- `6312871cb`：更新 `CONTEXT.md`、`skills/hey-my-buddy/SKILL.md`、控制台（五元组、执行目标展示、设置页本机节点改名与中英 i18n）及全部 `docs/reference/` 文档，同步提交构建产物。
- `dcefd47ea`、`719af1e07`、`79ddc71e5`：收紧 `SKILL.md` 至 4,043 字节（≤ 4,096 字节上限），修复 Windows 测试清场与跨平台边界问题并吸收独立审查反馈。

## 真实升级、回滚与热换演练（IPC 17 → IPC 18）

在 `macOS 27.2.1 arm64`（Python 3.12.10、uv 0.10.12）的空私有 `HOME` 与独立临时控制台端口中，构建 4 份真实 wheel（`0.79.1`、`0.80.0`、故障注入版 `0.80.0`、同契约补丁版 `0.80.1`），并经只读 `tools/export_board_sample.py` 导出含 202 个已停用 buddy 与 100 个已验收微任务的 schema 44 安全样本，再补入合成 `evaluation_preferences`、`provider_cooling`、`router_buddies`、已删除 buddy 的 `buddy_infrastructure_failures` 及旧四元组 `workflow_continuations.buddy_selection_json`，基于最终代码（`719af1e07` 复跑，演练结束后清理全部私有用例目录）验证以下 4 项场景全部通过：

1. **活跃执行拒绝升级**：在 `0.79.1` 上运行中的 `command` 尝试未结束时执行 `0.80.0` 安装，返回 `UPGRADE_NOT_IDLE`（`active=1, unresolved=1`），原 `0.79.1` 服务、schema 44 与在跑任务均未受影响，未生成 `local-node/`。
2. **故障注入回滚**：在 `0.80.0` 新本地执行节点已启动、黑板尚未发布 `control.json` 的最严苛窗口注入崩溃，安装器自动停止新执行节点、丢弃 `local-node/` 账本与端点、按字节恢复 schema 44 备份、重建 `ipc/` 并拉回 `0.79.1` 健康运行（返回 `UPGRADE_ROLLED_BACK`）。
3. **空闲完整升级**：活跃任务结算并确认停机后安装真实 `0.80.0` wheel，升级至 `contractVersion = "0.80.0"`、`schemaVersion = 45`、`runtimeStable = true`、零源码泄漏；`PRAGMA foreign_key_check` 为空、`PRAGMA integrity_check` 为 `ok`、`meta` 仅留两键、`board_identity` 生成有效 UUIDv4、`execution_nodes` 建成本机默认别名 `local`；202 个 buddy、100 个 run、偏好、冷却、Router 配置、已删历史失败事实与转换为结构化对象的续做选择全部完整保留；经 IPC 18 `NodeControl.node_info` 确认本地执行节点运行体与黑板一致，五元组名称显示正常。
4. **同契约双进程热换（`0.80.0` → `0.80.1`）**：在真实子进程执行存活期间安装同契约 `0.80.1` wheel，黑板与本地执行节点双双切换至新运行体（双方 PID、节点运行实例与运行体哈希均更新），在跑子进程持续存活并在新节点与新黑板上完整结算为 `completed` 且 `shutdown_confirmed = 1`；随后执行 `stop` 确认双进程干净退出。

## 平台与前端验证结果

- **macOS 27.2.1 arm64（Python 3.12.10、uv 0.10.12、Node v24.21.0、npm 11.19.0）**：
  - 完整总检 `uv run --frozen python -m hey_my_buddy.cli.checks --jobs 4` 在 `6312871cb` 上通过 434/435 项（6,228 个 Python 测试与前端 `tsc --noEmit` / Vitest 125 文件 1,565 用例 / 构建产物一致性全部通过），唯一失败项 `cli.test_skill_workflow` 为 `SKILL.md` 超出 4 KB 上限 150 字节；经开发者确认精简措辞至 4,043 字节后，`cli.test_skill_workflow`、`install.test_skill_install`、`install.test_packaging`、`cli.test_support_cleanup`、`cli.test_checks_cleanup`、`buddy.node.*`、`tools.test_export_board_sample`、`blackboard.store.test_blackboard`、`blackboard.service.test_node_cutover_integration` 与 `install.test_execution_install_fence` 全部退出码 0 且私有根目录干净移除。
  - 无头 Playwright 控制台浏览器检查（16 个受影响检查文件，涵盖 `execution-nodes`、`catalogue`、`aliases`、`task-detail`、`settings`、`design-rules`、`buddies`、`router`、`router-cards`、`router-records`、`model-names`、`alias-persistence`、`alias-sentences`、`detail-header-r9`、`timeline`、`actors`）：324/324 通过，构建产物与仓库提交字节一致。
  - 无头 Chromium 实拍核验：逐张直接读图检查 9 张中英与深浅色截图（设置页执行节点、模型列表折叠与展开、Router 五元组列表、评价页、任务详情执行目标与五元组），确认无裁切、无重叠、无嵌套圆角框且对比度清晰。
- **Windows 11 Pro 25H2 Build 26200.9711 x64（Python 3.12.13、uv 0.10.8、Node v24.22.1、npm 11.19.1、Git 2.52.0）**：由独立 Worker buddy 在一次性 `D:\` 私有目录内复跑并验证清场（`Test-Path` 为 `False`，关联进程 0）：
  - 全量 434 个 Python 测试文件基线复跑（`6312871cb`）：430/434 文件（6,201 用例，193 跳过）通过，包含 `buddy.node.*`、`install.*`、`protocol.*`、`protocol.test_public_state` 与 `blackboard.service.test_node_cutover_integration`；该轮暴露了 `SKILL.md` 超限、`test_export_board_sample` 直接 `terminate()` 遗留本地执行节点、`test_blackboard` 延迟清理 DLL 时误报 `stop reply unconfirmed`、未运行 `npm ci` 的 2 个前端解析器测试及既有 `console.test_published_version` 代理子测试。
  - 修复复验（`dcefd47ea`，带 `npm --prefix apps/console ci`）：受影响的 8 个 Python 测试文件（202 用例，4 跳过）全部退出码 0 且私有根目录干净移除（零 `stop reply unconfirmed`）；控制台 `tsc --noEmit` 退出码 0，Vitest 125/125 文件（1,565/1,565 用例）全部通过。
  - 最终回归复验（`79ddc71e5`）：`buddy.node.*`、`cli.test_skill_workflow`、`cli.test_checks_cleanup`、`cli.test_support_cleanup`、`tools.test_export_board_sample`、`blackboard.service.test_node_cutover_integration`、`blackboard.store.test_blackboard`、`install.test_execution_install_fence` 共 9/9 文件（207 用例，5 跳过）全部通过，零延迟清理，私有根目录干净移除，退出码 0。

## 独立审查与取舍记录

在提交 `dcefd47ea` 上委派独立只读审查复核跨平台检查运行器、测试清场与本地执行节点停止证据边界，按真实跨进程边界与 `0.x` 原则核实并收口：

- **已采纳并修复（落于 `719af1e07` 与 `79ddc71e5`）**：隔离跨进程 `execution-budget.json` 读取异常避免阻断节点监督循环与取消；补齐 Windows `owned_popen` 之后、`transfer_job_to_child` 之前失败时的创建者回收与 `spawn-failed` 证据；在 `protocol/execution.py:cleanup_execution_endpoint` 中接纳 Windows `"job-empty"` 停止证据；在 `cli/checks.py:stop_private_node` 补查已退出节点的 `node.sqlite3` 未停止派发（使用普通路径 URI 避免 Windows `\\?\` 扩展路径触发 SQLite URI 报错）；补齐多处 `native_path` 并在 `test_export_board_sample` 中将 `writing_daemon` 停服纳入 `addCleanup`；修正 `test_node_daemon.py` 读取 `node.json` 改走带 `FILE_SHARE_DELETE` 的 `read_bytes`。
- **明确驳回（不改）**：`tests/python/buddy/node/test_node_daemon.py` 仅作为隔离测试辅助器，使用 `node_stop` 协作停机与端点 PID 回收已在双平台稳定通过，不额外引入专用句柄管理复杂度。

## 验证边界与后续项

- **未受 ADR-038 改动的既有测试现象**：`tests/python/console/test_published_version.py`（自 `0.79.1` 未修改）的两个 `PublishedVersionProxyTests` 子测试在本次 Windows 11 25H2 测试机上因测试以 `clear=True` 清空 `os.environ` 后调用 `urllib.request.urlopen` 在进入 mocked transport 前触发 `SSLError: [SSL] unknown error (_ssl.c:3036)` 而失败；该测试在 macOS 上通过且与 ADR-038 改动无关，记录留待后续排查。
- **阶段 2 / 3 / 4 留待范围**：`c4` relay/bridge 跨机配对、远端执行节点接入、便携 `git bundle` 跨机工作树同步、非 Git 交付清单、跨机共享配额组及多黑板共识均按 ADR-038 分期刻意留待后续阶段。
- **上游依赖观察**：本阶段全程基于 PyPI `c-two[fastdb]==0.13.0rc6`（IPC 18）验证，未引入本地上游源码；Track 0 探针已记录的 `Probe 7b` 远端语义问题按开发者安排留待上游 `rc7` 统一收敛，阶段 1 单机本机 IPC 路径未再发现新的 `c-two` 阻塞缺陷。
- **尚未安装与合并**：实验分支 `socu/adr038-distributed-nodes` 尚未安装至开发者日常环境，也未推送远端或向 `main` 发起 PR，待开发者明确确认后再执行。
