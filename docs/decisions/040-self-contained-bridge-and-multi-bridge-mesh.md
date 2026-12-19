# ADR-040：自带匹配 `c4` 接引、一等桥接器托管、多桥接器网格与 `0.86.0` 升级闭环

## 状态

已接受（开发者于 2026-12-19 审定并采纳经只读架构审查修正后的定稿，随 `0.86.0`、`CONTRACT_VERSION = "0.86.0"`、`SCHEMA_VERSION = 50` 与 [ADR-032](032-host-interface-delegation-loop.md) 两段式 `interrupt`/`cancel` 修订同批实施）。本决定承接并修订 [ADR-039](039-personal-mesh-and-unified-service.md) 第 4、5、6、8、10 条，衔接 [ADR-007](007-neutral-core-and-single-current-contract.md)、[ADR-025](025-harness-run-module.md)、[ADR-031](031-one-process-per-execution.md) 与 [ADR-038](038-execution-nodes-and-cross-machine-delegation.md)。

## 背景

- **下游产品跨机部署尚不自洽。** 在 `0.85.x` 上，用户若要跨公网组网，仍须自行前往上游 `c-two` 仓库查找并下载对应平台的 `c4` 二进制、手工准备 `--state-dir` 启动裸 `c4 bridge`、再从终端日志里拼出带 `?pin=` 与 `&quic=` 的桥接地址和令牌。开发者明确要求 `hey-my-buddy` 自己把 `c4` 接引与桥接器托管做成开箱可用的一等能力，同时保持与 `c-two` 在 CI/CD 上的完全解耦（不要求上游为下游做任何构建联动）。
- **单桥接器架构无法支撑同一本机经不同公网桥接器接入不同远端机器。** 本机隔离实测 `c4 0.9.0-rc.7` 确认，单个 `c4 relay` 进程拒绝重复 `--bridge` 参数（`cannot be used multiple times`）；同时 `0.85.x` 的单一 `network/config.json` 与 `MESH_CONFLICT` 导致用户无法在一台主力机上同时通过桥接器 A 连接设备 1、通过桥接器 B 连接设备 2，控制台画布也无法表达多桥接器枢纽及各节点的桥接归属。
- **本机 `c4 0.9.0-rc.7` 实测确认了托管与轮换前提。** 隔离实测证实：(1) `c4 bridge --bind <addr> --quic-bind <addr> --state-dir <dir>` 自动生成 `bridge-cert.pem`、`bridge-key.pem` 与仅属主可读的 64 位十六进制 `bridge-token`，并输出完整连接串 `https://<host>:<port>?pin=<sha256>&quic=<quicPort>`；(2) 停止后仅删除 `bridge-token` 再以同一 `--state-dir` 重启，证书指纹 `?pin=` 保持完全不变且自动生成新令牌；(3) 上游 `c4-v0.9.0-rc.7` 已发布六平台（macOS/Linux/Windows × arm64/x64）裸可执行文件与精确 SHA-256，无需压缩包解包。

## 决定

### 一、与 `c-two` CI/CD 零耦合的匹配版本 `c4` 接引

1. **由 `hey-my-buddy` 自主维护锁定清单，并经一等命令 `hey-my-buddy c4-install` 校验落盘。** 源码包内置 `src/hey_my_buddy/protocol/c4-manifest.json`（登记在 `packaging/runtime-assets.json` 的 `resources` 下），锁定当前兼容的 `c4` 版本（`0.9.0-rc.7`）、官方发布基址与六平台裸可执行文件的文件名、精确字节数与 SHA-256；仅当 `hey-my-buddy` 主动升级 `c4` 基线时更新本清单，与 `c-two` CI/CD 完全解耦。
   - `hey-my-buddy c4-install`（位于 `install/c4_install.py`，纯本地运维命令，无需黑板守护进程运行）提供 `status` 与 `install` 两种动作：
     - `status` 返回锁定版本、最低兼容版本、实际选中的二进制路径与实测版本；`health` 与 `/api/nodes/live` 复用缓存探针结果，绝不在每次轮询里重复派生 `c4 --version`。
     - `install`（默认动作）使用标准库 `urllib.request` 自动沿用系统网络设置（支持 `baseUrl` / `HMB_C4_BASE_URL` 镜像覆写），流式下载并强制校验精确字节数与清单 SHA-256，写至 `<data_root>/bin/` 同目录临时文件并实跑 `c4 --version` 验通后再原子替换 `<data_root>/bin/c4(.exe)`（POSIX 置 `0o755`，Windows 目标文件被占用时明确失败并提示先停止服务或桥接器）；若已安装合格版本且未传 `force: true` 则幂等跳过。
     - `fromFile` 支持离线或自编译二进制安装，明确标记为“本地用户指定输入，仅做版本校验、未经发布摘要认证”。

### 二、一等桥接器托管命令 `hey-my-buddy bridge` 与 `hmb-bridge://` 链接

2. **提供不依赖黑板数据库的独立命令 `hey-my-buddy bridge`，托管本机 `c4 bridge` 并输出单行 `hmb-bridge://` 配置链接。** 命令作为纯本地运维入口在 `cli/main.py` 直调，独占私有目录 `<state_dir>/bridge/`（不创建也不读写 `board.sqlite3`，纯公网服务器可只跑桥接器而不启用黑板或任何 harness），四项动作（`start` / `status` / `stop` / `rotate-token`）共用独占文件锁 `<state_dir>/bridge/bridge.lock` 串行执行：
   - **`start`**：接收 `publicHost`、`bind`（默认监听所有 IPv4 地址的 9443 端口）、`quicBind`（默认监听所有 IPv4 地址的 9444 端口）、可选 `label`、`c4Path` 与 `foreground`（默认 `false` 后台守护；`true` 供 `systemd`/`launchd`/Docker 前台托管）。校验 `c4` 可用后启动 `c4 bridge --state-dir <state_dir>/bridge/bridge-state`，先持久化进程身份再暴露就绪状态，读取 `bridge-state/bridge-cert.pem` 计算 SHA-256 指纹与 `bridge-state/bridge-token`，组合 `https://<publicHost>:<httpsPort>?pin=<sha256>&quic=<quicPort>` 并编码为单行 `hmb-bridge://...`。
   - **完整进程身份与平台停止边界（守 ADR-031）**：后台守护绝不凭裸 PID 猜存活。POSIX 以 `start_new_session=True` 启动并记录完整 `boot_id + root_pid + root_started_at`，`status` 与 `stop` 复用 `protocol/process_identity.py` 按会话成员证明消失；Windows 后台脱离态记录 `(pid, FILETIME start_time)` 身份核验，并在运维文档中诚实注明“后台脱离态无父进程常驻持有 Job 句柄，需强隔离子进程树请使用 `foreground: true` 配合系统服务”。停止未证实为“已停”时，严禁二次启动或删除令牌。
   - **`rotate-token`**：先证实原桥接器已停稳，备份原 `bridge-token` 后删除并重启 `c4 bridge`，核验重启后证书指纹 `?pin=` 与轮换前完全一致再清除备份并输出新的 `hmb-bridge://...`；失败则回滚恢复旧令牌。
   - **`hmb-bridge://` 单行链接（`protocol/mesh_link.py`）**：沿用 `hmb-pair://` 的规范 base64url + canonical JSON 编码与 4096 字节上限（解码同时校验规范重编码字节），固定载荷 `{"v": 1, "bridge": "https://...", "bridgeToken": "...", "label": "..."}`（`label` 可选）。该链接只描述桥接服务接入信息，不含 `clusterSecret` 与在线 `seeds`，不可单独替代 `hmb-pair://` 加入既有网格。

### 三、多桥接器网格、三路按桥隔离与锁序收口

3. **以 `BridgeManager` 管理多桥接器列表（`bridges.json`），每桥接器独占一个受管 `C4RelaySupervisor` 并共享单进程黑板与执行节点单例（修订 ADR-039 第 4、5 条）。**
   - **配置与隔离目录**：以 `state/network/bridges.json` 取代单一 `state/network/config.json`，每条记录由本机不可变 UUID `bridgeId` 标识一套本地网格配置（同一公网桥接器下不同 `clusterSecret` 独立成条；无桥接纯种子模式亦作为 `bridge: null` 的一条统一管理，并补齐无桥接模式下 `seedUrl` 提取）。每条记录独占 `state/network/bridges/<bridgeId>/`（`relay-state/`、`relay-ipc/`、`relay.json`、`known-peers.json`、`c4-relay.log`；Windows 省略 `--ipc-root` 且首次 `relay-state/` 交由 `c4` 自建）。模块归属严守 [ADR-025](025-harness-run-module.md)：`BridgeManager` 位于 `blackboard/service/bridge_manager.py`，经 `cli/daemon.py` 注入 `NodeRuntime` 回调，不向 `test_repository_hygiene.py` 新增任何跨侧导入。
   - **异步独立启动与单桥故障隔离**：统一守护进程启动时，各桥接器的 `C4RelaySupervisor` 独立启动与退避，单个不可达的桥接器绝不阻塞本机守护进程发布（避免触发安装 45 秒启动超时）或其他健康桥接器的运行。
   - **三路 CRM 全链路按 `bridgeId` 隔离与多发布器**：每个桥接器的 relay 挂载三路独立 `cc.Runtime(inherit_env=False)`（`NodePairing`、`NodeControl`、`BoardInput`），三路服务端准入均携带本地 `bridgeId` 并做一次归属核验——经桥接器 A 签发的邀请、入站授权或出站配对绝不允许经桥接器 B 受理。`NodeRuntime` 将单 `_publisher` 改为按 `(bridge_id, generation)` 维护的发布器表，广播 `node_changed` 至全部活跃桥接器，旧代退场只注销自身代次而不覆盖新代。
   - **单源归属存储（`schema 49 → 50`）**：出站归属存为 `execution_nodes.bridge_id TEXT CHECK ((is_local = 1 AND bridge_id IS NULL) OR is_local = 0)`（撤销墓碑置 `NULL`）；入站归属仅单源存为 `local-node/node-config.json` 中 `boards[boardId].bridgeId`（反向输入路由 `hmb-board-input-<boardId>` 由 `boardId` 推导，不另建冗余映射）。`bridgeId` 仅为各机本地标识，不要求两台机器生成相同 ID。
   - **短锁发快照与按桥退役客户端**：`BridgeManager` 仅在极短叶锁内交换不可变配置、代次与已发布 endpoint 快照，所有启动、停机、线程 `join` 与跨网 RPC 均在锁外执行；`NodePool` 仅读已发布快照，客户端缓存键扩为 `(bridge_id, route, token, ipc_root)`，单桥更新或移除只退役该桥客户端与订阅，绝不全池重置。
4. **收口管理入口、分离异桥新增与同对端冲突（修订 ADR-039 第 6 条）。**
   - **单一管理入口**：彻底退役与 `mesh_configure` 重叠的 `node-network` CLI 及 `BuddyControl.node_network`；统一经 `mesh_configure`（`action: "add" | "update" | "remove" | "status" | "force-leave"`）管理桥接器，其中 `add` / `update` 同时支持粘贴 `bridgeLink: "hmb-bridge://..."` 或结构化 `network` 字段。`update` 保留原 `clusterSecret`、`relayId` 与 `relay-state` 且只重启目标桥；改变网格身份（如换 `clusterSecret`）须按新桥接器添加，禁止对已有绑定静默换网。若仍有活跃出站节点或活跃/排空入站授权绑定到该桥接器，`remove` 拒绝并报 `BRIDGE_IN_USE`。`mesh_invite` 增加可选 `bridgeId`（仅 1 条桥接器时可省略自动选中，`>= 2` 条时必填）。`revoke_node` 按被撤销节点原 `bridge_id` 仅清理该桥的 `known-peers`。
   - **单对端单桥归属与自动挂载异桥**：一台远端节点同一时刻至多归属一个活跃桥接器。`hmb-pair://` 票据携带签发方 `nodeId` 与 `boardId`；`mesh_pair` 与入站 `_in_claim_invite` 在创建或切换任何桥接器前，先核验出站 `nodeId` 与入站 `boardId` 是否已在另一桥接器存在活跃或排空中的出/入站绑定，存在即拒绝并报 `PAIRING_CONFLICT`（不启动多余 relay、不静默覆写既有归属）。通过归属校验后按 `(bridge, clusterSecret)` 匹配本地桥接器：(a) `(bridge, bridgeToken, clusterSecret)` 完全匹配则复用在线 relay 不断连并有界去重合并 `seeds`；(b) 同 `(bridge, clusterSecret)` 但 `bridgeToken` 不同则拒绝 `BRIDGE_TOKEN_MISMATCH`（禁止静默覆写凭据）；(c) 未匹配则自动新增并启动一条新桥接器与既有桥并存，彻底退役跨桥接器的 `MESH_CONFLICT`。邀请、声明、60 秒重放与双向反向核验全程固定在同一 `bridgeId`；若配对遭对端明确拒绝，仅回滚本次新建且无其他使用者的桥接器与预写授权，网络超时则保留可恢复记录。
5. **跨契约升级全对称文件备份与回滚、`node-owner-stop` 结算对齐及多桥控制台（修订 ADR-039 第 3、8、10 条）。**
   - **离线全对称迁移与回滚**：`schema_49_50.py` 保持纯 SQL（冻结 `30..49` 绝不改动）。`install/upgrade.py` 在 `stopped_owners` 停服围栏内、生成 `expected` 指纹前，将 `local-node/node-config.json`、`network/config.json`、`network/pairing.json` 与 `network/bridges.json` 一并纳入 `backup.STATE_FILES` 升级备份包；SQL 升至 schema 50 后，在同一停服阶段将 `network/config.json` 迁为 `network/bridges.json`（复制 `relay-state/` 与 `known-peers.json` 并核验私有权限），按确定性 `bridgeId` 回填活跃远端 `execution_nodes.bridge_id` 与 `node-config.json` 中 `boards[].bridgeId`（无 `config.json` 或遗留字符串授权保持安全空或排空处理，不编造网络）。若新版本验证失败或中途崩溃回滚，统一由备份还原数据库与所含配置；回滚到 schema 50 之前时删除迁移新写的 `network/bridges*`，schema 50 及以后备份已有多桥配置时保留并还原它，确保 `0.85.2` 严格字段校验下无损启动；仅在核验通过且切流完成后再清理旧 `network/config.json` 等遗留文件。
   - **跨契约升级边界诚实声明**：跨契约升级（`0.85.0 → 0.86.0`）前须先在旧契约下排空跨机未结尝试并领取待领归档；升级保留既有配对凭据与网络身份，双方升级完成后自动重连，无需重新配对。
   - **入站止停结算对齐**：修订 [ADR-039](039-personal-mesh-and-unified-service.md) 第 8 条，远端本机主人触发的 `node-owner-stop`（含中断归档、`release_execution` 与未启动墓碑）在派发板统一结算为非终态 **`interrupted`**（供 Host 决定 `continue` 或 `cancel`），并在统计分类中归入 `NEITHER`。
   - **多桥控制台读面与画布**：`/api/nodes/live` 返回 `bridges[]`（逐桥脱敏凭据与敏感 URL 字段）及缓存的 `c4` 状态；`#nodes` 的 `@xyflow/react` 画布按 `bridges[]` 同时绘制多个八边形桥接器枢纽与归属连线，检查器支持粘贴 `hmb-bridge://...` 添加桥接器、按桥更新/删除及按桥生成票据（深层视觉体验打磨留待 `0.86.0` 落地后再专题迭代）。

## 考虑过的方案

- **要求上游 `c-two` 在其 CI/CD 中为 `hey-my-buddy` 定制构建并同步发布捆绑包，或把六平台 `c4` 直接塞进 PyPI wheel。** 最强论据是 `pip install hey-my-buddy` 一次装完无需再跑 `c4-install`。未取：前者将两个独立项目的发布与 CI 强耦合，违背开发者明确要求；后者会使纯 Python wheel 膨胀超过 170 MB，突破 PyPI 默认体积限制并违背发布产物资源克制原则。由 HMB 自行锁定六平台发布资产与 SHA-256 并提供 `hey-my-buddy c4-install`，兼顾零耦合、小包体与端到端完整性校验。
- **修改上游 `c4 relay` 以在单个 relay 进程内支持多个 `--bridge` 参数。** 最强论据是本机只跑一个 `c4 relay` 进程。未取：需要修改上游 `c4` 协议、路由表隔离与多网 gossip 语义，阻塞下游进度且让两个不同 `clusterSecret` 共享同一进程边界；在 HMB 侧为每个配置桥接器独立监管一个 `C4RelaySupervisor`（通常仅 1–3 个），零上游改动、天然故障隔离、且单桥轮换令牌或故障重启完全不影响其他桥接器。
- **在守护进程首次启动后延迟迁移 `network/config.json` 与 `node-config.json`，不把节点配置纳入 `install/upgrade.py` 备份。** 最强论据是不必修改 `install/upgrade.py` 的备份列表。未取：只读审查核实 `0.85.2` 的 `buddy/node/daemon.py:649` 严格校验 `node-config.json` 键集合，启动后改写既会导致升级预期指纹漂移，又会让升级失败回滚到 `0.85.2` 时直接崩溃；把网络与节点配置纳入同一停服备份与离线迁移阶段，使正常失败与崩溃恢复走同一条全对称回滚路径。
- **允许同一远端节点同时经多条桥接器并行配对，由运行时按延迟自动切换桥接器。** 最强论据是单桥宕机时自动故障转移。未取：大幅增加 `execution_nodes` 归属、入站回拉路由选择、双桥并发去重与 UI 表达的复杂度，且个人桥接器多用于按区域/用途隔离不同机器而非双活冗余；约束每台远端节点至多归属一个活跃桥接器，换桥时先撤销再配对，机制精简且无歧义。

## 影响

- **收益。** 用户不再需要手工去上游仓库找二进制或手拼 `c4 bridge` 证书指纹与命令：`c4-install` 一键核验安装、`hey-my-buddy bridge` 一键托管公网桥接器并输出单行 `hmb-bridge://`；单台本机可同时挂载多个桥接器连接不同远端机器、异桥票据自动挂载不再触发 `MESH_CONFLICT`，且三路 CRM 严格按桥隔离、单桥故障不拖累本机与其他健康桥；跨契约升级实现数据库与网络/节点配置的全对称可回滚迁移。
- **代价。** 递增 `CONTRACT_VERSION`（`0.85.0 → 0.86.0`）与 `SCHEMA_VERSION`（`49 → 50`），跨契约升级前须先在旧契约下排空跨机尝试与待领归档；每多挂一个桥接器增加一个受管 `c4 relay` 子进程；退役冗余的 `node-network` 入口；Windows 后台脱离态 `bridge start` 缺少父进程常驻持有的 Job 隔离，强隔离须采用 `foreground: true` 配合系统服务。
- **验证边界。** 本检出的 Python 自动化检查覆盖真实 `c4` 双桥接器配对、跨桥隔离、`BridgeSupervisor` 启动／轮换／停止、`schema 49 → 50` 及更早 schema 的多桥升级与回滚；起草前还实测了 `c4 bridge --state-dir` 输出、令牌轮换后的证书指纹与六平台发布资产哈希。Windows 11 x64 Named Pipe、双机实际部署、WAN 漫游和多桥控制台仍待各自验收；源码检查、安装与实际部署分别记录。
