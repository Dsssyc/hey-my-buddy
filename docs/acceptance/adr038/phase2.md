# ADR-038 阶段 2 验收记录（跨机执行节点、共享额度组与便携 Git 闭环）

本记录对应 [ADR-038](../../decisions/038-execution-nodes-and-cross-machine-delegation.md) 的阶段 2，与阶段 1（[phase1.md](phase1.md)）在独立实验分支 `socu/adr038-distributed-nodes` 上共同构成完整的 `0.80.0`（`CONTRACT_VERSION = "0.80.0"`、`SCHEMA_VERSION = 45`、C-Two IPC 18、`c-two[fastdb]==0.13.0rc7`、`fastdb4py==0.4.1` 零 `numpy`、`c4 0.9.0-rc.7`）。本分支尚未安装至开发者的日常环境，也未推送远端或向 `main` 发起 PR。

## 验证范围与最终代码基线

基线为 `main` 的已发布版本 `0.79.2`（提交 `12347b218`，契约 `0.79.0`，schema 44，C-Two IPC 17）；阶段 2 最终验证代码提交为 `1c2275657aac39ecc548b7f2dd1da83a1c7b48af`（其中 `src/` 与真实跨机闭环通过提交 `ac479074f2be57eafda69fd3a6f8975cd6d1b61f` 字节一致）。

- `a9526fa83`、`0da829023`：升级依赖至 `c-two[fastdb]==0.13.0rc7`（`fastdb4py==0.4.1` 无 `numpy`），全量隔离纯本机 `cc.Runtime(inherit_env=False)`，更新 ADR-038 单源真相。
- `4ee977e57`、`8601d2fa8`、`ecc2194f7`、`17358b5ca`、`278704137`、`4ec6ab0bd`（批次 2.1）：在 `schema 44 → 45` 中以单一 `quota_groups` 取代 `model_services.concurrency_limit`，移除 `NodeControl` 共享磁盘假设，新增零 pickle 反向输入流 `BoardInput`、节点 `ledgerId` 围栏与统一节点侧中断封存，并删除黑板侧重复的本地 `seal_interrupted_turn`。
- `ba0378f1f`、`3c0092951`（批次 2.2）：落地 `c4 0.9.0-rc.7` 监管、隔离 `BoardInput` 运行时、执行节点 CLI（`node-init`、`node-run`、`node-rotate-key`）、配对/吊销/改名/统一 `node_stop` 及三点吊销围栏。
- `af9518bda`、`bafe1af28`、`14c9f6d09`（批次 2.3）：落地多节点 `NodePool`、每节点独立 `NodeScheduler`、节点化 `HarnessHealth`/目录信任、跨节点问询/删除/回收与 `quota_groups` 跨节点准入和冷却路由。
- `e70da4152`、`e4fee6cfd`（批次 2.4）：落地便携 Git `worktree` 跨 OS 树级预检（大小写组件冲突、符号链接、Windows 保留名）、`repo_refs` 增量 `git bundle`、节点 `buddy/node/workspace.py` 与正常/中断双路径便携封存、黑板隔离裸库验链、远端 `checkout: "none"`、离线本地 `accept`/`continue`/`conclude`/`resolve` 与开放远端生产派发。
- `ec1c2f974`、`3cebe47be`（批次 2.5）：重构控制台 Buddy 目录与跨节点拖拽额度组 UI，升级设置页执行节点管理、中英 i18n、32 个控制台构建产物与 `SKILL.md`（4,030 字节 ≤ 4,096 字节上限）/`CONTEXT.md`/`README*`/`docs/reference/*`。
- `f18b3970f`、`916226292`、`4ceb8de51`、`2e790718e`、`ac479074f`、`1c2275657`（批次 2.6）：新增 6 场景端到端故障注入矩阵（`test_node_fault_matrix.py`）、修复冷启动失败残留本地执行节点、吸收独立跨平台审查结论、修复 Windows 长路径 `native_path` 与 Git for Windows `GIT_DIR` `MAX_PATH` 限制（节点裸仓路径收紧为 `r/<project_id[:24]>`，仍由 `refs/hey-my-buddy/project` 强验完整 64 位 `projectId`）、放宽远端重连等待并清零全量测试回归。

## 真实升级、回滚与热换演练（`0.79.2` → `0.80.0` → `0.80.1`）

在 `macOS 27.2.1 arm64`（Python 3.12.12、Git 2.54.0、uv 0.10.12）的空私有 `HOME` 与 `HMB_CONSOLE_PORT=0` 隔离环境下，构建真实 wheel 并通过只读 `tools/export_board_sample.py` 从日常 schema 44 黑板导出一次性安全样本（演练后立刻删除全部临时样本与私有根目录），在 `f18b3970f` 上实测以下 4 项场景全部通过：

1. **空 `HOME` 全新安装 `0.80.0`**：安装后确认 `contractVersion = "0.80.0"`、`schemaVersion = 45`、`runtimeStable = true`、零源码泄漏、`local` 执行节点处于 `active`，执行 `stop` 后关联存活进程数为 0。
2. **真实 `0.79.2`（schema 44）样本升级至 `0.80.0`（schema 45）**：样本含 99 条已验收微任务、202 个已停用 buddy、49 条模型服务与 15 条非默认并发限额；升级后 99/99 条微任务与 202/202 个 buddy 完整保留，49/49 条模型服务无损迁入 49 个默认额度组，15/15 条既有 `concurrency_limit` 无损保留至对应 `quota_groups`，`backups/current/` 核验为 schema 44，`PRAGMA integrity_check` 返回 `ok`，`PRAGMA foreign_key_check` 为空。
3. **故障注入回滚（`0.79.2` → 损坏版 `0.80.0`）**：升级失败退出码 1，安装器自动清理安装日志并恢复至 `contractVersion = "0.79.0"`、schema 44、原 `0.79.2` 运行体身份与 99 条微任务，随后 `stop` 确认存活进程数为 0。
4. **同契约热换（`0.80.0` → `0.80.1`，带在跑执行进程）**：在真实执行进程存活期间安装 `0.80.1` wheel，黑板与本地执行节点双双平滑切换至新 `0.80.1` 运行体，在跑执行进程持续存活未中断并被新 `0.80.1` 本地节点重新接管，最终交付为 `delivered` 且 `shutdown_confirmed = 1`，随后 `stop` 确认存活进程数为 0。演练同时暴露并修复了黑板冷启动绑定端口失败时未回滚新起本地节点的真实缺陷（落于 `f18b3970f` 并由 `test_console_sessions.py` 钉死）。

## 高风险故障注入矩阵与真实跨机闭环（macOS ARM64 ↔ Windows 11 x64）

- **端到端故障矩阵（`tests/python/blackboard/service/test_node_fault_matrix.py`，6/6 场景在 macOS 与 Windows 11 实机通过）**：覆含 (1) 正常回执与产物已固定、`archive.ready` 落盘前强杀节点后恢复并优先交付正常归档；(2) 远端便携 Git 中断封存中途强杀节点与 `c4` relay、重启后从 `stopped + sealing` 续封并完整交付 `partial-output`；(3) `archived_alive` 状态下持续转发取消指令且在确认停止前绝不清理归档；(4) `cleanup_archive` 回执丢失后的幂等重试；(5) 跨黑板调用 `delete_sessions` 与 `cleanup_workspace` 的严格 `boardId` 隔离；(6) 真实双节点 `c4` 离线远端仅锁住共享 `quota_group`，本机独立 `quota_group` 正常准入并完成交付。
- **真实跨机端到端验收（`macOS 27.2.1 arm64` 黑板 ↔ `Windows 11 x64 build 26200` 执行节点，经真实 `c4 0.9.0-rc.7` 组网，由独立 Worker buddy 在隔离临时目录与 Windows `D:` 一次性目录执行并留存原始日志）**：在 `ac479074f`（与 `1c2275657` 共享完全相同的 `src/`）上全项通过（`PART 1 RESULT {"passed": true, "failures": []}`）：
  - 跨 OS 配对成功：`trustState = "active"`、`platform = "win32"`、`arch = "AMD64"`、实测 `direct_ipv4` 直连、同 `(harness, provider, model)` 自动共享默认 `quota_group`。
  - Turn 1 `worktree` 微任务（`access = "write"`、`writeScope = ["."]`、含 `inputs = ["selected.txt"]`、UTF-8 文件名、二进制文件与 `100755` 可执行脚本）：Windows 仅创建一个受单个 Windows Job Object 托管的执行进程；执行期间先后重启 macOS 黑板与 Windows `node-run`（94 次连续观测全部维持 `shutdown_confirmed = 0`，单一 `spawn.marker`，重启前后与重接管后 PID/FILETIME/Job 完全一致、零误判停止、零重复启动）；放行后交付 `state = "delivered"`、`shutdown_confirmed = 1`，便携 Git 封存核验通过且 macOS 状态目录下无本机检出目录。
  - Turn 2 `continue` 续做：`repo_refs` 返回新紧凑缓存 `r/<project_id[:24]>` 已有提交，实测出站 `workspace.bundle` 包头为精确 0 对象空包（`PACK v2, 0 objects`），交付后核验输出父提交等于 Turn 1 封存提交，全部文本、二进制、UTF-8 文件名与 `100755` 权限位精确一致。
  - 远端 `checkout: "none"` 目录微任务交付 `delivered` 且 `shutdown_confirmed = 1`；含 Windows 非法文件名 `CON.txt` 的仓库在 macOS 预检阶段即被拒绝，未在 Windows 节点触发任何执行进程。
  - 对 Windows 节点执行 `node-stop`（`requireIdle = true`）确认退出码 0 且 100% 离线后，macOS Host 在远端完全离线状态下执行 `accept`（三方 `git merge-tree`），返回 `state = "accepted"`、`integrations[0].state = "verified"`，并在源仓库中逐项验证合并后的全部文件字节、Git 对象、UTF-8 文件名与 `100755` 权限位；两端进程与临时目录全部清零（`Test-Path` 为 `False`，存活进程 0）。

## 独立跨平台审查与取舍记录

在提交 `f18b3970f` 上委派独立只读审查复核跨平台变更（`12347b218..f18b3970f`），按真实跨进程边界与 `0.x` 原则单轮核实并收口（落于 `916226292` 与 `4ceb8de51`）：

- **已采纳并修复（10 项）**：`repo_refs` 改走 `workspace._git_command(..., repository_only=True)` 启用 `core.longpaths=true` 与干净 `GIT_*` 环境；统一 `node_info` 报告 `sys.platform`（`win32`/`darwin`/`linux`）；`board_sessions` 主键收紧为 `(harness, session_id)` 防止后发黑板覆写归属（同时移除未发布版本的库内迁移逻辑）；`verify_frozen_input` 与 `router_input` 支持经本地黑板仓库直接物化 v7 远端清单；修复本地升级会话与远端宏任务删除（扩展 `delete_sessions` 清理远端私有根、会话记录与尝试目录，并在远端 `archive.cleanup` 删除已传输的 `boards/<boardId>/attempts/<taskId>/<attemptId>`）；补齐 Windows 仅有 `spawn.intent` 缺失 `spawn.marker` 时按 `open_job` 证明未发布启动的恢复路径；修复 `workspace.py` 崩溃恢复重放便携 `_diff` 丢失 `portable=True` 参数；将节点 `fetch_input` 与 `_prepare_input` 整体移入后台 `_file_job` 避免阻塞 `Supervisor.tick()`；在 `unpack_execution_archive` 与 `buddy/node/workspace.py` 补齐外部线 JSON 结构校验；为 `ExecutionLiveClient` 独立实例化 `cc.Runtime(inherit_env=False)` 避免多黑板全局 IPC 域冻结；将 `_claim_candidates` 额度组排除子句改写为无规模上限的 `NOT EXISTS ... json_each(?)`（补充 1,050+ 模型服务回归测试）；为 Windows `c4.exe` 子进程绑定未移交 `OwnedJob` 并将 `_back_off` 上限收口至 5 秒。
- **明确驳回（2 项）**：`c4 relay` 当前由上游 `c4 0.9.0-rc.7` CLI 仅提供 `--bridge-token` / `--cluster-secret` 命令行参数（实测 `c4 relay --help` 证实无文件/环境变量入口），记为上游边界不自造包装；POSIX 下父进程被 `SIGKILL` 后已设 `PR_SET_PDEATHSIG`/孤儿回收的 `c4` 进程作为既有 OS 边界记录，仅在 Windows 补齐 `OwnedJob`。

## 平台与前端最终验证结果

- **macOS 27.2.1 arm64（Python 3.12.12、Git 2.54.0、uv 0.10.12、Node v24.24.0、npm 11.21.3、`c4 0.9.0-rc.7`）**：
  - 完整总检 `uv run --frozen python -m hey_my_buddy.cli.checks --jobs 4`（含 `c4 0.9.0-rc.7` 在 `PATH` 上）：444/444 Python 测试文件全部通过（6,329 个用例，36 个平台相关跳过）；1/1 控制台前端套件通过（`tsc --noEmit`、Vitest 125/125 文件 1,549/1,549 用例、32 个打包前端产物与全新构建字节一致）；私有根目录干净移除，退出码 0。
  - 全量无头 Playwright 控制台浏览器检查（`npm --prefix apps/console run test:browser`）：1,230/1,230 用例全部通过，退出码 0，工作区零额外改动；批次 2.5 已对重构后的 Buddy 目录、跨节点拖拽额度组与执行节点设置页完成暗/亮双主题、中英双语无头 Chromium 实拍核验。
- **Windows 11 x64 build 26200（PowerShell 5.1.26100.9711、Python 3.12.13、Git 2.52.0.windows.1、uv 0.10.8、`pywin32 312`、`c4 0.9.0-rc.7`）**：由独立 Worker buddy 在一次性 `D:` 私有目录运行全部 18 个 ADR-038 核心跨平台/节点/便携工作区/故障矩阵/删除/会话 Python 测试文件（提交 `1c2275657`）：
  - 18/18 文件全部通过（240 个用例，10 个预期 POSIX 专属跳过，涵盖 `protocol.test_c4_relay`、`protocol.test_rpc_config`、`buddy.node.test_node_daemon`、`buddy.node.test_supervisor_boundaries`、`blackboard.service.test_portable_git_verification`、`blackboard.service.test_portable_workspace`、`blackboard.service.test_node_fault_matrix`、`blackboard.tasks.test_macro_task_deletion` 与 `console.test_console_sessions`），私有根目录干净移除，退出码 0，零 `[WinError 32]`，清理后关联存活进程 0 且临时目录 `Test-Path` 为 `False`。
  - 10 个预期 POSIX 专属跳过项为：`buddy.runtime.test_execution_process` 2 项、`buddy.node.test_node_daemon` 2 项、`buddy.roles.test_router_input` 1 项与 `protocol.test_rpc_config` 5 项。

## 剩余验证边界与后续项

- **公网 WAN 仅中继与笔记本漫游**：本次跨机实机闭环在局域网 `direct_ipv4` 下跑通；公网无法直连穿透、仅经公网 `c4 bridge` 中继的路径、长时间断网重连以及笔记本跨网漫游尚未在公网环境实测。
- **Windows 非管理员普通用户令牌**：Windows 11 实机验证在当前测试账户下完成；受限非管理员普通用户令牌下的工作树符号链接检出与 `c4.exe` 原生 `--state-dir` DACL 行为尚未单独验证。
- **`cluster_secret` 热轮换与上游 `c4` CLI 参数可见性**：不重启 `c4 relay` 的 `cluster_secret` 热轮换未实现与未验证；上游 `c4 0.9.0-rc.7` 的 `relay` 子命令目前仍通过命令行参数接收 `--bridge-token` 与 `--cluster-secret`，在同机多进程观测边界下可见。
- **真实模型回合与测试环境发现观察**：跨机闭环与双平台检查均使用无模型调用的测试替身（fixture），Windows 与 Linux 上真实编码 harness 的远端模型回合留待另行授权验证；在 Windows 运行 `cli.checks` 期间观测到既有 `harness_locations.py` 经 Windows 卸载注册表只读发现本机已安装的 `dsh` 可执行文件并以隔离私有 `DSH_HOME` 运行版本探测后正常退出，不影响本阶段功能边界，留作后续测试隔离优化线索。
- **阶段 3 / 4 与发布门禁**：非 Git 科研 `deliverable manifest` 交付生命周期与按需结构化数据面留待阶段 3；多黑板共识留待阶段 4 独立 ADR；当前实验分支尚未安装至日常环境、尚未推送远端或向 `main` 发起 PR，待开发者明确确认后执行。
