# ADR-043：跨机工作空间归属解耦、可配置可读受管根目录与宏任务级远端工作区

## 状态

已接受（开发者于 2026-12-29 审定方案与措辞并经 `Mastra` 只读攻防 `d2409a82` 修订；先于源码完成实现、跨平台与故障注入验证、真实样本 `schema 52 -> 53` 升级演练及独立交叉审查后再递增 `0.89.0` 契约与包版本并部署）。本决定显式修订 [ADR-038](038-execution-nodes-and-cross-machine-delegation.md) 第 10 条（废止远端 `checkout: "none"` 的远端物理路径解析）与 [ADR-032](032-host-interface-delegation-loop.md) 第 6、7 条（将三值提交与目录语义扩展为本机／远端互斥五值模型），衔接 [ADR-007](007-neutral-core-and-single-current-contract.md)、[ADR-013](013-buddy-roles-and-blackboard-terminology.md)、[ADR-021](021-router-buddy-planes-and-routing-evidence.md)、[ADR-028](028-macro-task-deletion.md)（特别是第 7 条的删除证据完整性要求）、[ADR-029](029-console-frontend-foundation.md)、[ADR-031](031-one-process-per-execution.md) 与 [ADR-039](039-personal-mesh-and-unified-service.md)。

## 背景

- **远端 `checkout: "none"` 过载 `submit.cwd` 造成盲猜路径、项目割裂与远端路径暴露三重缺陷。** 在 `0.88.0` 现状中，跨机 Git `checkout: "worktree"` 已将本机项目归属与远端隔离执行目录解耦，但跨机 `checkout: "none"` 仍把 `submit.cwd` 解释为远端执行节点的物理绝对路径（`workflow.py:1724-1725`、`projects.py:25-37`）。发起端看不见远端目录树只能盲猜；`identify_remote_folder()` 按 `(node_id, remote_cwd)` 派生独立 `folder` 项目写入本机 `projects` 表，使 `attach_macro_task()`（`macro_tasks.py:152-153`）因 `project_id` 不一致直接 `CONFLICT` 拒收，迫使远端非 Git 微任务沦为 `standalone` 并污染本机控制台侧栏；同时 `projects.path` 明文存储、`preserve_cwd` 脱敏例外以及多处历史规格／审计读路径使远端物理路径持续回流暴露。
- **分布式科学计算与长周期模拟缺乏“黑板拥有主权、跨微任务复用、可控清理”的远端工作空间。** 在本机主开发、远端算力节点（如 Windows GPU 机或 Linux 节点）做代码拉取、环境部署、数据准备与多轮数值模拟的真实科研场景下，远端节点并无独立项目主权，其工作空间是为本机宏任务（模拟战役）托生的。现有 `worktree` 与单微任务空目录在单条微任务验收或取消后即行回收，无法跨微任务保留环境、编译产物与几十 GB 模拟数据；若将全部远端工作区固定堆入默认状态目录（如 Windows `%LOCALAPPDATA%`）且以无语义长 UUID 命名，又极易撑爆系统盘、触发长路径问题并令用户难以辨识或维护。
- **跨设备项目归属必须由委派关系显式确立，而非预登记远端挂载或猜测路径。** 同类工具（Codex、Antigravity、Claude Code）在多机异路径下亦无通用自动合并机制；在个人 Mesh（ADR-039）下要求用户事先在远端机器预登记命名工作区挂载点，不仅破坏无人值守远程操控，还会制造黑板与远端用户之间的清理所有权歧义。

## 决定

### 一、项目归属彻底回归发起黑板，废止远端路径 `cwd` 与预登记命名工作区

1. **删除 `identify_remote_folder()`，所有 `submit.cwd` 统一解析本机项目。** 无论 `executionTarget` 解析结果是本机还是远端节点，`submit.cwd` 永远只表示发起黑板本机的绝对目录路径，统一经 `projects.identify_for_board()` 识别本机项目身份；`macro_tasks.attach_macro_task()` 严格保留项目一致性校验。远端物理路径从此不再参与本机项目分组或写入 `projects.path`。
2. **不引入“远端命名工作区 / 预挂载目录”机制。** 远端节点环境诊断、日志排查与读取远端既有大数据集等外围作业，均由微任务简报与权限档位在受管工作空间内执行，外部目录始终由用户管理、绝不纳入黑板清理对象；真正只在远端存在且需长期原地写代码的独立工程，按 ADR-039 由该机器自身的权威黑板以本机 `existing` 或 `none` 管理。

### 二、以单一 `checkout` 字段对称统一全网协议与本地／远端边界

3. **全网节点对等开放五值 `checkout` 协议，提交校验边界按解析后的 `is_local` 严格互斥。** macOS、Windows 11 与 Linux 所有执行节点对称实现五值枚举 `existing | worktree | none | scratch | macro`（不新增独立目录名、挂载名或共享开关），提交边界按 `resolve_execution_target()` 解析后的 `is_local`（本机别名与本机 UUID 均归本机）划分合法组合：
   - **本机调用（`is_local = True`）**：仅允许 `existing | worktree | none`，坚决拒绝 `scratch` 与 `macro`（本机目录由用户直接管理，`none` 保持“绝不删除目录”的承诺）；
   - **远端调用（`is_local = False`）**：仅允许 `worktree | scratch | macro`，坚决拒绝 `existing` 与 `none`（消除 `none` 在本机“绝不删除”与远端“自动回收”之间的语义分裂）：
     - `worktree`：沿用现有便携 Git 隔离检出、封存与离线本地 `accept`，单微任务验收或终态取消后自动回收；
     - `scratch`（临时工作区 / scratch workspace）：为单条微任务在目标远端节点创建受管空目录；该微任务的重试、打回与续接复用同一物理分配，验收或终态取消后自动回收；可用于 `standalone` 或宏任务内；交付说明须提醒用户在验收前取走唯一文件副本；
     - `macro`（宏任务工作区 / macro workspace）：按 `(boardId, nodeId, macroTaskId)` 首次使用时创建受管目录，同一宏任务下发往同一远端节点的多条 `checkout: "macro"` 微任务复用当前一代分配，直到用户显式清空该远端工作区或删除所属宏任务；**严禁用于 `standalone` 微任务**（Lead 名下微任务按其实际父宏任务判定）。
   - **统一契约与防误复用**：在协议层集中定义两个正交判断——Git 检出（`existing | worktree`，使用 Git 清单与封存）与不带检出的微任务（`none | scratch | macro`，使用固定结果、禁用 `inputs` / `writeScope`、仅以 `accept.notRequired` 验收、`unsealedChanges` 沿用现有“仅可写回合为真”语义）。任何后续分支（回执导入、中断封存、执行启动、Router 快照、控制台展示）均按此显式分类判定，绝不因 `workspace_id IS NOT NULL` 误判为 Git 检出。保留 ADR-032 第 4 条创建键，在 `workflow.py` 与 `store.py` 两处幂等查重同时核对 `checkout`，值不同则报冲突拒绝。每次 `scratch` / `macro` 物理分配使用随机不可复用的 `ws-<32hex>` 作为 `workspaceId`（清空后再次使用生成新一代 ID，不沿用旧 ID）。

### 三、并发互斥统一归口 `workspace_reservations`，跳过物理 `cwd` 误锁

4. **扩展 `workspace_reservations` 覆盖 `scratch` 与 `macro`，保留现有冲突即拒绝语义。** 将 `workspace_reservations` 的 `checkout_root` 与 `manifest_sha256` 改为可空并增加同空同非空约束 `CHECK((checkout_root IS NULL) = (manifest_sha256 IS NULL))`，以 `COALESCE(checkout_root, workspace_id)` 建立活跃写者唯一部分索引（`WHERE state='held' AND access='write'`）。`scratch` 与 `macro` 统一按 `workspace_id` 在同一写事务内执行读写互斥检查与预留写入／换档（`full` 归为写者），冲突直接返回 `PREPARATION_CONFLICT`（不另造隐式排队机制）：
   - 已有 `read` 持有时，新的 `read` 可并发，新的 `write`/`full` 或同时升写被拒绝并保留原读取权限与未决请求；
   - 已有 `write`/`full` 持有时，新的 `read`/`write`/`full` 均拒绝；
   - 受管普通目录的预留覆盖 `delivered`、`awaiting-host`、`failed` 与 `interrupted` 等所有可续接非终态，统一至 `accepted` 或 `cancelled` 才释放（停止未知绝不释放）；整项宏任务删除另走 ADR-028 已停止删除围栏，不被范围内自身预留反锁。
5. **远端 `scratch` / `macro` 跳过 `store.py` 物理 `cwd` 级 `resource_claims` 重叠检查与声明写入。** 在提交、续接与重新准入路径上，远端 `scratch` / `macro` 的并发隔离完全由 `workspace_reservations` 管辖，不再按本机 `tasks.cwd` 触发 `cwd-overlap` 或写入物理 `resource_claims`；节点容量、共享并发组与节点信任校验照常执行。

### 四、节点级可配置 `workspaceRoot`、物理分配身份分离、ASCII 安全短可读命名与安全护栏

6. **每台执行节点提供独立的本机 `workspaceRoot` 配置，统管全部远端入站执行目录与按黑板隔离的 bare cache。** macOS、Windows 11 与 Linux 节点均可通过本机 CLI 操作与控制台设置配置 `workspaceRoot`（私有本机配置，绝不进入黑板跨机协议）；未配置时默认沿用现有内部节点状态目录。设置外部目录（如 Windows `D:\hmb-workspaces`）后，该节点新分配的全部远端执行工作空间（`worktree` 检出、按黑板隔离的远端 bare cache、`scratch`、`macro`）统一落入其下；私有清单、输出、回执、归档、凭据与节点账本 `node.sqlite3` 仍留在私有 `stateDir`。修改 `workspaceRoot` 仅影响后续新分配，已存在分配永不迁移。
7. **严格分离 Git 的物理分配身份（`allocationId`）与回合清单身份（`workspaceId`），消除换根断链与 `repo_refs` 竞态。**
   - 节点账本 `node.sqlite3` 新增 `managed_workspaces` 表，按 `(board_id, allocation_id)` 固定每一份物理分配的不可变记录（物理目录路径、类型、关联 `cache_id` / 原 bare cache 路径、`owner_sha256`、`created_at` 与清理状态）；`scratch` 与 `macro` 令 `allocation_id = workspace_id`，Git `worktree` 沿用首轮 `allocationId` 跨续接绑定同一物理检出与 Git 锁，续接生成的新 `workspaceId` 仅通过已有请求关联该物理分配，绝不把旧根上的既有 worktree 拆成两份或按新根重算 bare 路径；
   - **按黑板物理隔离 bare cache + `cacheId` 协商绑定**：外置根下每个 bare cache 使用 `(boardId, projectId)` 派生的短目录名（`hmb/r/<16hex>`）并在 `node.sqlite3` 登记完整 `(board_id, project_id, cache_id, path, owner_sha256)`，严守 ADR-038 / ADR-039 跨黑板隔离。`repo_refs` 接受可选 `allocationId` 并返回本次协商命中的 `cacheId`（已绑定分配查其冻结缓存；新分配查当前根缓存，无则返回空 `have` 与 `cacheId: null`）；便携输入 `portable-git-input.v1` 携带该 `cacheId`，节点 `_materialize` 强制在对应 `cacheId` 上执行 `unbundle`，彻底杜绝 `repo_refs` 协商零对象包后用户恰好换根导致的 `launch-material-invalid` 竞态；
   - 旧根遗留 bare cache 在确认无任何活跃／待清 `worktree` 分配引用且无进行中 Git 操作后，由节点本机 `storage-plan` / `storage-apply` 显式回收，兑现“释放系统盘空间”的完整承诺。
8. **ASCII 安全短可读目录名 + 冻结 `owner.json` 摘要校验，尊重 Windows 真实路径预算。**
   - 自定义 `workspaceRoot` 下使用带归属标记的专有短容器目录 `hmb/`（拒绝占用既有无标记 `hmb/`，禁止将新根嵌套在任意已有受管分配内部；默认私有状态路径下不额外套 `hmb/`）；
   - 物理分配采用单层扁平短目录名 + `work` 执行子目录：`<类型1字母>-<ASCII短名≤14字符>-<6位短码>/work`（`w-` / `s-` / `m-`，目录名最长 23 个 ASCII 字符、连 `/work` 共 28 字符，不含空格、中文或 shell 特殊字符；纯非 ASCII 项目名退化为 `<类型1字母>-<6位短码>`；不引入拼音库，规避 Windows 下 Conda / `cmd` / 科学计算工具链的空格与编码踩坑；独占创建遇冲突换短码，首次分配即冻结）；
   - 完整未截断的项目名、宏任务或微任务标题、类型、`boardId`、`allocationId` 与归属版本写入同级外置 `owner.json`（冻结内容，其 `owner_sha256` 与原始 `created_at` 记于 `node.sqlite3`，绝不把可编辑文件时间当成原始分配时间）；
   - **诚实的 Windows 路径预算校验**：默认状态根在 Windows 下本身已有约 110+ UTF-16 单元，因此不对默认根施加虚构的“120 字符硬保证”；按最终拼出路径的 UTF-16 单元计算余量，120 仅作为外置根配置与诊断的建议阈值，配置期仅硬拒绝无法容纳受管路径与 `work.removing` 后缀的极端深路径，并在外置根含中文或空格时提示科学计算工具链风险。
9. **严格防误删边界与诚实的归属语义。**
   - 自定义 `workspaceRoot` 仅作为父目录：绝不对其 `chmod`、接管或扫描清理，只管理 `node.sqlite3` 已登记且 `owner.json` 完整字段与 `owner_sha256` 匹配的受管子目录；该核验同时覆盖**复用前**（特别是 Git `checkout --force` / `clean -ffdx` 之前）与**清理前**；
   - 补齐自定义根全祖先链的符号链接／NTFS 重解析点检查；保留 `checkout_processes` 空闲检查，并将 `workspace.py` 中 Windows 整目录 `rename -> .removing` 占用证明与崩溃恢复提取为基于已登记分配身份的公共原语（覆盖 `work` 与 `work.removing`）；
   - 诚实声明信任边界：由于部分 harness 写权限属约定执行且 `full` 权限不限写入范围，外置 `owner.json` 是防误删与防同名替换证据，不宣称为防恶意同进程篡改的绝对密码学隔离；用户手动删改、目录失踪、同名替换或外置盘暂离时，须先核验受管容器 `hmb/` 仍可识别，原位置缺失仅报告“原位置缺失（可能已手动删除或移走）”，不虚报释放字节数、不猜测接管移走目录；归属未知、双存或占用未排除时一律停在安全一侧；清理预览明示“之后自行放入受管目录的文件也将一并清除”。

### 五、防数据膨胀：零阻塞全局存储计划、按需容量测量、独立清空与窄化节点清理围栏

10. **派发信封绑定 `allocationId`，在同一 `_admission_lock` 下收窄清理围栏并绑定 `ledgerId`。**
    - `NodeControl.dispatch_attempt` 信封及 `requestSha256` 携带远端物理 `allocationId`，接单写事务同步记入 `node.sqlite3` `dispatches.workspace_id`，下载冻结输入后交叉核验一致；
    - `cleanup_workspace` 必须绑定原节点 `ledgerId`（新账本查无记录绝不冒充旧账本已清理），并在 `_admission_lock` 内按 `(boardId, allocationId)` 与接单互斥——所有目录缺失判断均须在取得围栏之后执行，并在放锁做文件删除前先在节点账本持久落盘 `clearing` / `retired` 状态，保留 `stopped = 0`、`sealing` 与关联 `cleaning` 的占用判断；同一尝试重放返回已有事实，新尝试不得复活退役分配。
11. **全局 `storage-plan` 零远端 RPC；按宏任务显式展开／过滤触发有界测量与独立清空。**
    - **全局 `storage-plan` 必须保持纯本地快速扫描（零远端 RPC）**，防止远端离线、高延迟或百万文件模拟目录拖死全局检查与升级安装：全局计划仅列出黑板已知远端 `macro` 分配（状态显示未知或带时间戳的最近一次实测，标记 `eligible: false`，绝不顺带默认清空）；
    - `NodeControl` 新增有界只读接口 `inspect_workspaces`（接受明确 `allocationIds` 列表并受消息与条目上限约束，在数据库事务与全局存储锁外执行目录测量，返回字节数、状态、变更指纹与测量时间）。仅当控制台主动展开某宏任务的远端工作区详情，或 CLI `storage-plan` 显式传入 `macroTaskId`（可选叠加 `nodeId`；仅传 `nodeId` 不授权清空宏任务空间）时，才触发目标节点测量；
    - **保留历史记录、单独清空远端工作区**：控制台宏任务详情按节点展示占用与测量时间并提供“清空远端工作区”，CLI 复用 `storage-plan` + `storage-apply`（`planId` / `commandId` / `confirm: true`，候选以 `allocationId` 而非伪路径标识，指定宏任务计划不捎带本机运行时或其他任务）：
      - 清空在一次黑板写事务内复核当前 `allocationId`、所有关联非终态微任务、持有预留、已记录或排队续接、在途路由、停止证据与宏任务删除围栏，通过后将分配转为 `clearing`；
      - 远端节点在分配围栏内重核指纹并执行删除（一旦物理删除开始，按持久状态恢复，不再要求残缺目录匹配原指纹；超时则保留 `clearing` 与原 `commandId` 供幂等重放）；清空保留宏任务时间线、目标说明、结论、固定结果与会话记录，旧分配在收到确认后标记 `cleaned`；在 `clearing` 确认前拒绝为同一 `(node_id, macro_task_id)` 重新分配新空间。
12. **区分 `scratch` 自动回收与 `macro` 显式清空／宏任务删除，理清撤销信任后的节点本机遗留清理。**
    - **从未派发本地退役**：按分配汇总全部尝试，若无尝试或全部拥有确切未派发证据（如 `board-input-not-dispatched`），本地直接退役，不发远端 `cleanup_workspace` 也不因该尝试阻塞会话删除；曾成功接单的尝试须由原节点在围栏内确认清理；
    - **`scratch` 与 `macro` 分路进入待清**：`scratch` 在所属微任务 `accepted`/`cancelled` 事务内登记待清，由回收循环异步重试；`macro` 仅通过独立清空或 `macro_task_delete` 进入待清；`macro_task_deletion_preview` / `macro_task_delete` 收集全部远端 `worktree` / `scratch` / `macro` 分配（按 `allocationId` 去重，沿用 ADR-028 持久删除围栏、离线重入与确认后删权威行）；
    - **撤销信任／解绑后的节点本机清理**：严格区分本机出站 `node-revoke`、远端入站 `inbound-revoke` 与节点本机遗留清理。节点本机经自身运维 CLI 或认证控制台通过本地 `NodeRuntime`（黑板绝不直连 `node.sqlite3`）查询并清理入站遗留受管目录及无引用 bare cache：仅在真实入站授权非 `active` 时允许清理（`draining-revoked` 下须确认该分配已停止、封存结束且保留未确认归档与会话证据，归档独立路径不受破坏；与重新配对共用 `_admission_lock`，旧计划不可跨重新配对生效）；同时修复 `storage.py` 避免与 `local-node` durable 字节重复统计。

### 六、全链路脱敏、分发边界与 `0.89.0`（`schema 52 -> 53`）升级迁移

13. **删除 `preserve_cwd`，统一 v6 逻辑输入与历史全链路读取脱敏；本轮不造通用文件传输协议。**
    - 删除 `remote_redaction.py` 及全部调用方的 `preserve_cwd` 特例；为远端 `scratch` / `macro` 新增冻结回合输入 `version = 6`（`executionWorkspace` 仅携带 `kind`、`workspaceId`、`access` 与逻辑元数据，不含远端物理路径）；`portable_dispatch.py` 对 v6 同样剥离发起端 `task.cwd` / `spec.cwd`，由节点侧从 `managed_workspaces` 解析实际 `work/` 并注入 `RemotePathRedactor`（包含外置根、旧根与 bare cache 路径，覆盖 `daemon.py` 异常、执行与中断报告、日志、问询与会话写入边界），统一脱敏为 `.` 与 `<remote-workspace-root>`；
    - 全链路历史脱敏覆盖：`micro_task.py` 共享历史 SQL 与搜索、`macro_tasks.py` 项目与时间线视图、`workspace_bindings.py`、`workflow.py` 规格／输入／工作区／审计视图、`store.py` 原始事件／任务／结果视图、`maintenance_data.py`（防止旧远端路径进入维护模型）与 `session_content.py`，在读取投影层按“历史远端 `none`”统一隐去旧远端物理路径，原封保留已封存 v5 输入、回执与原始摘要；诚实声明简报正文与 `full` 权限模型输出可能自带路径，脱敏不宣称为绝对信息隔离；
    - 本轮不新增非 Git 文件夹同步或大产物回传协议：本机未提交代码改动与可合并交付走 `worktree`，长周期模拟代码在 `macro` 中经 Git/GitHub 拉取部署，关键参数、相对路径与验证指标经 v3 Markdown `summary` 回传。
14. **契约升至 `0.89.0`（`SCHEMA_VERSION = 53`）、存量历史平稳过渡与独立节点账本升级。**
    - **黑板迁移步 `schema_52_53.py`**：
      - `projects.path` 放宽为可空并加 `CHECK(kind='folder' OR path IS NOT NULL)`（新写入普通文件夹由 `projects.record()` 边界强制非空）；
      - `workflow_runs` 更新 `checkout` 枚举为 `('existing','worktree','none','scratch','macro')` 及终态约束（`macro` 要求 `macro_task_id IS NOT NULL`；`scratch`/`macro` 活跃态绑定 `workspace_id` 且 `workspace_manifest_sha256 IS NULL`，`accepted`/`cancelled` 终态同 Git 一样将 `workspace_id` 置 `NULL`）；
      - `workflow_turns` 保留历史 v1–4（Git）与 v5（`none`）检查，新增 v6 分支强校验 `json_type(input_json,'$.version')='integer' AND json_extract(input_json,'$.version')=6 AND json_extract(input_json,'$.executionWorkspace.kind') IN ('scratch','macro') AND workspace_id IS NOT NULL AND json_extract(input_json,'$.executionWorkspace.workspaceId')=workspace_id AND workspace_manifest_sha256 IS NULL`；
      - **`workflow_continuations` 表结构零改动**：`scratch`/`macro` 续接直接复用既有 `workspace_facts_role = 'none'` 空事实约束，仅将 `workflow.py` 的待准备查询收窄为 Git `pending`，并将 `workspace_bindings.py` 历史清单扫描收窄为 `workspace_manifest_sha256 IS NOT NULL`；
      - `workspace_reservations` 放宽 `checkout_root` 与 `manifest_sha256` 可空（同空同非空），重建活跃写者索引为 `COALESCE(checkout_root, workspace_id)`；
      - 新增 `remote_managed_workspaces` 表（`workspace_id PRIMARY KEY`、`node_id`、`run_id`、`macro_task_id`、`state IN ('active','clearing','cleaned')`、`node_ledger_id`、`created_at`、`cleared_at`，以互斥外键 `CHECK((run_id IS NULL) <> (macro_task_id IS NULL))` 直接表达 `scratch` vs `macro`，消除冗余 `owner_kind`/`checkout_kind` 列；活跃唯一部分索引覆盖 `state IN ('active','clearing')`）；
    - **存量历史远端 `none` 迁移与升级预检**：
      - 升级预检在存在 `target_node_id` 列的旧库（schema ≥ 45）上独立核查所有 `target_node_id != local_node_id AND checkout = 'none' AND state NOT IN ('accepted','cancelled')` 的非终态历史任务（覆盖 `delivered`/`awaiting-host`/`failed`/`interrupted`，不止 `autonomous_tasks`），存在时明确列出并要求先于旧契约了结，停服后与迁移步再次守卫；
      - 对仅被已终态历史远端 `none` 引用且无本机或宏任务引用的 `folder` 项目行，保留原 `project_id` 并将 `path` 置 `NULL`；项目视图为 `path IS NULL` 生成非空只读标签（如“历史远端任务 · <短码>”），**保留原 `project:<projectId>` 分组**以零破坏兼容既有分区、总数、排序与游标，不在服务层硬拼虚拟合并组；不猜测本机对应项目、不建受管分配、不碰旧远端目录；
    - **节点账本 `node.sqlite3` 独立幂等升级**：启动／升级时幂等建 `managed_workspaces` 与 `managed_caches` 表并补齐 `dispatches.workspace_id`，一次性从旧 `boards/<boardId>/workspaces/*/request.json`、清单与 Git 登记导入仍需续接或待清的既有 Git 分配（固定原物理位置与 bare 路径，绝不将旧远端 `none` 用户目录登记为受管目录，证据不足则保留并防误判已清理）；同步更新 `upgrade_fixture`、`tools/export_board_sample.py`（仅携带所选历史绑定，不泄源节点活跃分配与待清请求）、`contract_signatures.json`、`pyproject.toml`、`uv.lock`、控制台五值解析与 `TurnPane` 文案。

## 考虑过的方案

- **在远端节点引入预登记“命名工作区（Named Remote Workspaces）”并支持以脱敏逻辑标识独立聚合项目。** 最强理由是本机可在不暴露物理路径前提下直接命中远端既有大数据集或独立远端工程，并保留 harness 对该目录的原生写权限。未采用：在个人 Mesh 下要求用户先赴远端机预挂载破坏无人值守远程操控，外部目录与黑板受管目录所有权相反极易引发误删或清理歧义；远端独立原地开发工程按 ADR-039 应归该机自身黑板管理，大数据集则通过微任务简报作为外围作业处理。
- **远端临时目录继续沿用 `checkout: "none"` 并加独立共享布尔开关。** 最强理由是 `checkout` 枚举不变。未采用：本机 `none` 承诺绝不删除用户目录而远端空目录承诺自动回收，同词承载相反删除语义极易误导用户和 Host AI；单一 `checkout` 五值枚举零新增字段且边界无歧义。
- **在目录名中保留中文、空格与完整宏任务标题。** 最强理由是无需打开元数据文件即可在资源管理器看到中文全名。未采用：Windows 默认 `MAX_PATH = 260` 下长目录名易拖垮深层依赖构建，空格与非 ASCII 在 Conda、`cmd` 及部分科学计算工具链中增加转义与编码脆弱性；改用 ≤ 23 字符 ASCII 安全短名 + `/work` 配冻结 `owner.json`（完整中文名与标题）兼顾可读性、路径余量与跨平台稳健性。
- **在全局 `storage-plan` 中实时并发测量全部远端节点工作区容量。** 最强理由是一次命令即可看到全网实测字节数。未采用：几十 GB 百万文件目录递归测量叠加上网延迟会拖死全局清理与安装期自动维护；改用全局零 RPC + 按宏任务显式展开／过滤有界实测更可靠。
- **将所有历史退役远端路径项目合并为一个虚拟项目组。** 最强理由是侧栏条目更少。未采用：会打破 `macro_tasks.py` 依赖 `project_id` 的分区、游标与缓存结构并产生第二种分组身份；保留原 `project:<projectId>` 与非空派生标签零破坏且更简单（需要折叠时留给前端表现层）。
- **本轮一并引入非 Git 通用文件夹快照同步与大产物二进制回传。** 最强理由是可直接跨机镜像非 Git 文件夹并带回图表。未采用：显著拉高契约与传输复杂度；当前分布式科学计算代码走 Git/GitHub 或 `worktree`，摘要指标走 v3 `summary`，先稳固工作空间归属与防膨胀清理底座更符合 0.x 原则。

## 影响

- **收益。** 彻底消除远端 `checkout: "none"` 盲猜路径、跨项目 `CONFLICT` 与远端路径全链路回流暴露；保留并加固跨机 Git `worktree` 的分配身份冻结与换根安全；为分布式科学计算提供跨微任务复用的 `macro` 远端工作区、可配置大盘 `workspaceRoot`、ASCII 安全短可读命名、按需容量可视化、保留历史独立清空、按 `allocationId` 窄化的并发清理围栏与离线安全连根回收，且不新增顶层 CLI 命令或改动 `workflow_continuations` 表结构。
- **代价。** 属于跨契约与存储形态变更（`CONTRACT_VERSION` `0.88.0 -> 0.89.0`，`SCHEMA_VERSION` `52 -> 53`，同步独立升级 `node.sqlite3`），需排空活跃执行与非终态历史远端 `none` 任务并同步升级双端节点；主动放弃从主机以远端既有目录作为 `cwd` 启动写权限微任务的能力；需配套改造协议分类、预留、节点账本、存储计划、脱敏投影、样本导出与控制台五值展示。
- **冲突核查结论。** 已显式列明对 ADR-032 第 6／7 条与 ADR-038 第 10 条的修订，满足 ADR-028 第 7 条关于删除后证据清理的边界（独立清空不删除宏任务或会话，绝不变相开放宏任务删除），严守 ADR-007、ADR-021、ADR-025、ADR-029、ADR-031 与 ADR-039；与长期协作约定无冲突。
- **验证边界。** 本决定仅落盘为架构决策文档，尚未修改源码、递增 `0.89.0` 或安装至日常环境；进入实现后须重点覆盖四组高风险故障注入场景（旧根协商零对象包后换根并重启；双读取者同时升写且并发清空；接单后下载前清空、清理确认丢失重放与新旧分配交错；撤销入站留有归档、外置盘暂离与重新配对），以及真实样本 `schema 52 -> 53` 升级演练、macOS ARM64 与 Windows 11 x64 双机验证、控制台全量类型／单测／无头浏览器与像素核验及独立交叉审查。
