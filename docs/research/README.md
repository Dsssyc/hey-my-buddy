# 调研记录

决定之前查过什么，记在这里：别的项目、论文、产品以及本机安装的软件是怎样做的，我们从中取了什么。它与验收记录对称：验收记录证明交付被核对过，调研记录证明决定有据可查。决定（ADR）只留结论并指向这里的记录，不重复调研的内容。

## 一份记录的写法

一个问题一份，文件名是日期加主题。五段，都要短：

1. **问题。** 想弄清什么，为哪条决定服务。
2. **看了什么。** 每个来源写名称、材料的种类（公开文档、论文、本机安装的软件、自己的实验）、版本或日期，以及读到哪里为止。没读的部分明确写上，尤其是有没有读源码。
3. **看到的事实。** 用我们自己的话写，逐条分清是对方文档的自述、我们的实测，还是我们的推断。
4. **取了什么，没取什么。** 各自的理由，以及落到哪份决定的第几条。
5. **时效。** 什么变化会让这份记录过时。

## 规矩

- 不贴别的项目的代码，不写它的仓库地址，也不写仓库里的文件路径。论文与厂商的公开文档可以链接。
- 实现照调研记录与我们的决定来写，不读对方的源码。能直接用的只有许可明确的库或框架，以依赖的方式引入。
- 记录写完不再改动。同一个问题再查一次，就写新的一份，说明与上一份相比变了什么。 例外只有一次：2026-10-13 把各份记录里指开发者的“用户”改成了“开发者”，别的字没有动。

## 现有的记录

| 日期 | 记录 | 用在哪里 |
| --- | --- | --- |
| 2026-09-21 | [模型选择的已有探索](2026-09-21-model-selection-references.md) | ADR-003 |
| 2026-10-01 | [模型路由的公开研究与社区做法](2026-10-01-model-routing-literature.md) | ADR-021 |
| 2026-10-02 | [聚合多个 harness 的平台怎样在各家之间保持一致](2026-10-02-consistency-across-harnesses.md) | ADR-023 |
| 2026-10-09 | [各 harness 的原生权限](2026-10-09-native-harness-permissions.md) | ADR-023 的权限档位 |
| 2026-10-11 | [订阅额度用完之后：付费用量、供应方的拒绝与恢复](2026-10-11-plan-quota-and-paid-usage.md) | ADR-021 第 22 条 |
| 2026-10-11 | [供应方的拒绝怎样分类、歇多久；智谱的套餐、资源包与余额各管哪一段](2026-10-11-refusal-kinds-and-zhipu-funding.md) | ADR-021 第 22 条与 L9；续查上一份，读了源码并做了实测 |
| 2026-10-18 | [额度用尽之后怎样不打扰 Host，又怎样知道额度回来了](2026-10-18-quota-cooling-and-failover.md) | ADR-021 第 22 条 2026-10-18 的修改；续查 10-11 的两份 |
| 2026-10-11 | [别的项目怎样在三个系统上找到 harness](2026-10-11-harness-discovery-across-systems.md) | ADR-017 第 9 至 15 条；harness 这一层管哪些事的讨论 |
| 2026-10-11 | [黑板加的角色说明压不压得过用户自己的指令；Worker 的会话能不能不留在 harness 的历史里](2026-10-11-role-text-against-user-instructions.md) | harness 这一层管哪些事的决定，尚未起草 |
| 2026-10-11 | [harness 的标志从哪里来，受什么约束](2026-10-11-harness-marks.md) | 控制台 Buddy 页的设计，尚未实现 |
| 2026-10-11 | [harness 的标志，通行的做法与最后的决定](2026-10-11-harness-marks-in-practice.md) | 同上；改掉了上一份里的两处取舍 |
| 2026-10-11 | [Codex 做 Host 时怎样等子代理，能不能结束回合等唤醒](2026-10-11-codex-host-waiting.md) | `docs/reference/host-codex.md` |
| 2026-10-11 | [Codex 的子代理能不能叫醒已经结束回合的主代理（实验）](2026-10-11-codex-subagent-wakeup-experiment.md) | 同上；否定了上一份里待验证的办法 |
| 2026-10-12 | [四个 harness 各自从哪里读代理，现在子进程的环境里有没有代理变量](2026-10-12-harness-proxy-sources.md) | ADR-030 执行计划的批次 5，2026-10-15 撤回 |
| 2026-10-13 | [四家 harness 的官方条款对“由别的工具来调度”说了什么](2026-10-13-harness-terms-and-orchestration.md) | 发布之前的合规边界与提示，待开发者定；ADR-023 第 9 条的强度说明 |
| 2026-10-13 | [提供方的并发与速率限制按什么算](2026-10-13-provider-concurrency-limits.md) | ADR-021 的 L14：并发上限按什么记 |
| 2026-10-13 | [仓库自己的目录路径里会不会有换行](2026-10-13-line-breaks-in-repository-paths.md) | 工作区模块：不支持这种路径 |
| 2026-10-14 | [回合结束之后，Host 的会话能不能被叫醒](2026-10-14-waking-an-idle-host-session.md) | ADR-026 第 9 条与 Lead 的唤醒；Codex 与 Claude Code 的 Host 指南 |
| 2026-10-14 | [从外面排进的消息能不能叫醒开在 Codex app 里的会话](2026-10-14-waking-a-codex-app-session.md) | 续查上一份；Codex 的 Host 指南 |
| 2026-10-14 | [Codex 会话正忙时排进的消息，以及接连排进的几条](2026-10-14-codex-queue-during-a-turn.md) | 给 Host 推通知的设计 |
| 2026-10-14 | [只跑受影响的测试，有没有成熟的工具](2026-10-14-test-impact-analysis.md) | 检查运行器的影响分析（待开发者定） |
| 2026-10-15 | [Worker 池能不能用现成的懒加载进程池](2026-10-15-lazy-worker-pools.md) | 待办“Worker 池按需伸缩” |
| 2026-10-15 | [C-Two 0.7.4 里对端没了怎样知道，一个执行进程要多少开销](2026-10-15-c-two-peer-liveness.md) | ADR-031 |
| 2026-10-16 | [Codex 与 Claude Code 能不能在回合进行中收下 Host 的问题、并把答复对上这个回合](2026-10-16-codex-claude-in-turn-questions.md) | ADR-031 执行计划里落在这块底座上的问询（31–32），尚未实现 |
| 2026-10-22 | [四个 harness 的桌面版装在哪、自带的 CLI 在哪](2026-10-22-harness-desktop-entries.md) | ADR-017 第 10 条（待改） |
| 2026-10-18 | [各 harness 的会话记录有没有现成的统一读法](2026-10-18-session-transcript-projection.md) | ADR-024 |
| 2026-10-20 | [会话视图怎样显示得像一段会话：现成的展示组件](2026-10-20-session-view-display-components.md) | ADR-024 的改写（会话视图重做） |
| 2026-10-23 | [buddy 配色：在避开状态色的前提下，怎样让颜色分得开又好看](2026-10-23-buddy-palette.md) | ADR-029 第 13 条 |
| 2026-10-23 | [README 怎样写得轻：几个开源项目的首页结构](2026-10-23-readme-structure.md) | README 与 README.zh-CN 的改写 |
| 2026-10-23 | [要不要改用官方的 ACP Python SDK](2026-10-23-acp-sdk.md) | 轮子盘点的 E 项：暂不换，等 1.0 正式版 |
| 2026-10-25 | [DeepSeek Harness 怎样记录决定，我们取什么](2026-10-25-dsh-agent-notes.md) | AGENTS.md 的两条文档规矩与文档卫生检查（第 1 至 4 条取；第 5 条没取：只守 DSH 与本项目的调用边界，不跟它的内部设计） |
| 2026-10-25 | [PyPI 的项目页怎样复用 README](2026-10-25-pypi-project-page.md) | 发版准备计划的 R3 |
| 2026-10-26 | [没有控制台窗口的子进程怎样软停：别的工具与协议的做法](2026-10-26-windowless-child-soft-stop.md) | B：Windows 上的软停（开发者 2026-10-26 定，见 ADR-031 第 14 条） |
| 2026-10-26 | [Codex 的睡眠工具与排队唤醒：比 2026-10-14 多了什么](2026-10-26-codex-sleep-and-queue-wake.md) | Codex 的 Host 指南的等待方式；待办“执行上的问题要让控制台与 Host 都知道”（发版之后）；续查 10-14 的三份 |
| 2026-10-27 | [Antigravity 能不能作为 harness 接进来](2026-10-27-antigravity-harness.md) | 是否接入 Antigravity，待开发者定 |
| 2026-10-28 | [Antigravity 的 API key 从哪里读；API key 模式下的冒烟测试](2026-10-28-antigravity-api-key-and-smoke.md) | 是否接入 Antigravity 与接入计划，待开发者定；续查 10-27 的一份 |
| 2026-10-28 | [一次执行的全部后代怎样找到、怎样证明已停：三个系统的机制与成熟工具的做法](2026-10-28-descendant-process-containment.md) | ADR-031 第 4、5 条停止证据的修订，待开发者定 |
| 2026-10-29 | [按版本号串起的升级：成熟工具怎样分步、旧步骤留多久、预发布给数据什么保证](2026-10-29-schema-upgrade-chains.md) | 升级改为从支持下限起的分步链（schema 31 → 32 那一批的执行计划）；AGENTS.md 存储一段与 ADR-021 升级那一条的修订，待开发者定措辞 |
| 2026-10-31 | [ZCode 0.17.0 与 DSH 0.2.1-rc.2 能不能在回合进行中送入输入](2026-10-31-zcode-dsh-in-turn-input.md) | 待办“问 ZCode 的 Worker”；ADR-023 |
| 2026-10-31 | [公开资料与社区里，ZCode、DSH 与 ACP 怎样在回合进行中送入输入](2026-10-31-in-turn-input-public-sources.md) | 待办“问 ZCode 的 Worker”；ADR-023；续查同日上一份 |
| 2026-10-31 | [DSH 0.2.1-rc.2 在进程边界上提供哪些接口，哪一个能在回合中送入输入](2026-10-31-dsh-boundary-surfaces.md) | 待办“问 ZCode 的 Worker”；ADR-006 2026-10-31 的那一段；ADR-023 与 ADR-030；续查同日的两份 |
| 2026-10-31 | [ZCode 0.17.0 的入队父行、队列读取与自动执行](2026-10-31-zcode-queue-initialization.md) | ADR-006 实时问询执行前提；续查空会话外键与 v4 队列 |
| 2026-10-31 | [ZCode 私有会话关闭自动执行后的真实问询验证](2026-10-31-zcode-private-inquiry-live.md) | ADR-006 开发者选 A；一次获批的 GLM-5.3-Flash / low 原生根回合 |
| 2026-11-02 | [DSH 0.2.1-rc.2 把会话记录写成 v4，我们只读 v3](2026-11-02-dsh-session-record-generations.md) | DSH 读用量的修法；`docs/reference/workers.md` |
| 2026-11-04 | [hey-my-buddy 在现有多代理编码系统中的位置：开发者三项主张的核对](2026-11-04-delegation-landscape.md) | 开发者 2026-11-04 的定位讨论；README 的“What is hey-my-buddy”一节 |
| 2026-11-05 | [Antigravity 与 Gemini CLI 从哪里读用户级的 skill](2026-11-05-antigravity-skill-locations.md) | 安装时给 Antigravity 放 skill 链接的待办（ADR-015） |
| 2026-11-06 | [ZCode 有没有只读模式，能不能预先放行黑板自己的工具](2026-11-06-zcode-read-only-mode.md) | 0.61.2 的 ZCode 权限档位（ADR-023） |
| 2026-11-09 | [DSH 经 ACP 什么时候把模型的输出送出来](2026-11-09-dsh-acp-step-delivery.md) | ADR-021 第 2 条 2026-11-09 的修改：看不到模型开始的 harness 不套开始等待 |
| 2026-11-10 | [第三层导航：不叠页签栏的做法，与 Router 分区的三个原型](2026-11-10-third-level-navigation.md) | Router 分区里三项工作的放法，待开发者定 |
| 2026-11-19 | [四个 harness 在不用工具（`none`）下挂载只读快照查询服务的原生探针实测](2026-11-19-router-snapshot-query-probes.md) | ADR-035 Track 0 实测门禁：四家 `none` 隔离级别、`isError` 线协议、Codex `dynamicToolCall` 归因与缓存对比 |
| 2026-12-02 | [Antigravity 条款更新与 CLI 接入前置调查](2026-12-02-antigravity-terms-and-integration-survey.md) | Antigravity harness 接入决定与执行计划（待开发者定）；续查 10-27、10-28 与 11-05 三份 |
| 2026-12-02 | [Antigravity CLI 1.5.22 经 ACP 通道的 Track 0 原生探针实测](2026-12-02-antigravity-acp-track0-probes.md) | Antigravity harness 接入 ADR 与执行计划（Track 0 实测门禁）；续查同日前置调查 |
| 2026-12-14 | [分布式执行节点基础设施与故障切换的 Track 0 实测（c-two 0.13.0rc6 与 c4 0.9.0-rc.6）](2026-12-14-distributed-execution-nodes-track0-probes.md) | ADR-038（路线 A 的 Track 0A、Track 0B 与 macOS ↔ Windows 11 跨系统实测门禁） |
| 2026-12-30 | [登录自启在三个系统上的做法：借鉴桌面代理客户端与无头守护进程的边界](2026-12-30-autostart-across-systems.md) | ADR-045（三端用户级登录自启选型与升级同步机制） |

2026-10-11 之前的四份是从各自的决定里移过来的，当时没有按上面的写法记录读到哪里为止，这一点在各份记录里照实写明。
