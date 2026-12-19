# hey-my-buddy

Agent buddies share delegated work through one blackboard: a Host buddy delegates a micro task and accepts its result, a Router buddy may choose the Worker buddy for it, Worker buddies execute its turns, and every fact they exchange is recorded on the blackboard. [ADR-013](docs/decisions/013-buddy-roles-and-blackboard-terminology.md) records why these terms were chosen. [ADR-021](docs/decisions/021-router-buddy-planes-and-routing-evidence.md) adds a buddy's identity, the Router's three planes, the routing knowledge terms and the macro task and micro task terms; its status says how much of that is implemented. [ADR-026](docs/decisions/026-delegation-authority.md) adds the Lead buddy and delegation authority. [ADR-027](docs/decisions/027-model-catalog-trust.md) adds the model catalog and its pending state. [ADR-038](docs/decisions/038-execution-nodes-and-cross-machine-delegation.md) adds execution nodes, the five-part buddy identity, explicit execution targets, concurrency groups and cooling groups; its status says how much of that is implemented.

## Language

### The system

**hey-my-buddy**:
The product that provides the blackboard, execution processes, adapters, CLI, console and skill through which buddies work together.
_Avoid_: Buddy

**黑板 / blackboard**:
The single shared record of micro tasks, turns, requests, results and decisions, together with the mechanical rules that admit, queue and fence work on it. It makes no judgment about the work and never directs a buddy. English code and records call one blackboard's stored record a board (`board.sqlite3`); Chinese text calls it 黑板 as well.
_Avoid_: Buddy, Buddy service; `看板` (for a blackboard or what it stores)

**执行节点 / execution node**:
The service on one participating machine (including the blackboard's own machine) that owns harness discovery, local execution capacity, checkouts, per-attempt execution processes, real stop evidence and result archives on that machine, reached through the named `NodeControl` contract. Every execution node carries an immutable `nodeId` and a user-editable `nodeAlias` (default `local` on the blackboard's own machine).
_Avoid_: worker node, agent node, 执行器 / executor (for the node service)

**节点别名 / node alias**:
The user-editable name of an execution node, unique on its blackboard. The console displays it as `nodeAlias` in complete buddy names, and a Host may use it to name an explicit execution target. The node's immutable `nodeId` preserves identity through a rename.

**桥接器 / Bridge**:
A publicly reachable `c4 bridge` hub that coordinates NAT-traversal handshakes for a personal mesh and forwards traffic as a fallback when direct peer-to-peer connectivity is unavailable.
_Avoid_: 中继 / relay (for a Bridge hub or bridged forwarding)

**中继器 / Relay**:
The local `c4 relay` process managed by a blackboard on each participating machine to mount local IPC routes and exchange iroh mesh traffic with peers.
_Avoid_: 桥接器 / Bridge (for the local relay daemon)

**状态目录 / state directory**:
The private directory where one blackboard keeps its data on disk. It lies under the user's home by default; `HMB_STATE_DIR` selects another one.
_Avoid_: 状态根 / state root

**升级下限 / upgrade floor**:
The oldest stored form of a blackboard that the current version can still upgrade; every newer form is reached from it one step at a time. It moves only by an explicit decision, and a blackboard older than it is refused with the release that can upgrade it.
_Avoid_: 升级基点 / upgrade base (it named a start that moved at every release)

**控制台 / console**:
The blackboard's private local entry for the user: a web application that shows what the blackboard records and lets the user act on it only through the blackboard's own operations. Larger to smaller: 黑板 / blackboard, then 控制台 / console, then 界面 / page.

**界面 / page**:
One part of the console that the user looks at and acts on, such as the macro task page or the Buddy page; the console's own labels name its pages.
_Avoid_: `看板` (not the same word as page; it named both a page and a stored blackboard)

### Buddies and roles

**buddy**:
A participant, normally an agent, that acts on the blackboard in the Host, Worker or Router role. A buddy is identified by its execution node, harness, provider, model and reasoning effort, for example `local / dsh / deepseek-official / deepseek-flash / off`; anything of that shape is a buddy, and one run of it is an execution of that buddy. Buddies are peers in standing and interact only through the blackboard.
_Avoid_: Buddy (for the product or the blackboard), peer Buddy; configuration, profile, model or template (for a buddy); 伙伴 (Chinese text keeps the word buddy, as it keeps Host, Worker, Router and harness)

**五元组 / complete name**:
A buddy's five parts written together as `nodeAlias / harness / provider / model / effort`, for example `local / claude / anthropic / fable-5.2 / max`; it names exactly one buddy wherever a buddy is named.
_Avoid_: 四元组, 四段名字, 五段名字, 完整名字, four-part name, five-part name, full name

**别名 / alias**:
A short name the user gives one buddy, for example Claudea. Wherever the user names a buddy the alias stands for that buddy's complete name, and text for a Host writes it in square brackets after the complete name, `local / claude / anthropic / fable-5.2 / max [Claudea]`. Records keep the buddy's immutable `buddyId` and `nodeId`, never the buddy alias or node alias, so renaming either changes no history. Decided by the developer on 2026-11-10.
_Avoid_: label, nickname

**同型 buddy / buddy kind**:
The harness, model and reasoning effort of a buddy, without its provider. Buddies of one kind share one evaluation, so a change of provider keeps it and a change of harness does not. The console does not show the word: it names a buddy kind by its harness, model and reasoning effort.
_Avoid_: buddy model, 型号 (for the kind; 型号 reads as a model)

**推理强度 / reasoning effort**:
The fifth part of a buddy's identity: how much reasoning the harness asks of the model. A harness offers it in values such as `off`, `high` and `max`, and each value of a model is a different buddy. Each harness names and grades its efforts in its own way, so two harnesses' values are not comparable even when they share a name.
_Avoid_: 思考强度, 档位, 思考档位 (档位 names a permission level), effort level, thinking level

**角色 / role**:
The authority a buddy acts with on the blackboard, Host, Worker or Router, established by its authorized operation rather than by its harness or model. A Worker or a Lead acts with the credential of its own execution, and a call that carries none acts as Host; a Router has no direct blackboard credential and returns only a structured answer collected by its execution process.

**Host buddy**:
A buddy acting with Host authority: it delegates micro tasks, defining their authorization, deciding their boundaries and accepting their results. The blackboard does not record which session acted as Host, so any of the user's Host sessions may act on a micro task that no Lead owns. Short form: Host.
_Avoid_: Host agent, main agent, coordinator, orchestrator, manager

**Worker buddy**:
A buddy that executes turns of a micro task with attempt-scoped authority; it may finish or raise attention, but cannot create micro tasks or accept results. Its results reach the Host for acceptance. The one exception is a Lead. Short form: Worker.
_Avoid_: Worker agent, subagent, a Buddy, coding Buddy

**Lead buddy**:
The buddy executing a micro task that carries delegation authority. Toward the Host that delegated that micro task it is a Worker: it reports only to that Host, which accepts its result, and it never talks to the user. Toward the micro tasks created under that micro task it acts with Host authority: it delegates them, decides their boundaries, sends them back and accepts them. It is the buddy the user names for that work, and exists only when the user asks for it. Short form: Lead.
_Avoid_: sub-Host, coordinator, orchestrator, manager, supervisor

**委派权 / delegation authority**:
The right to act as Host for the micro tasks created under one micro task. A Host grants it together with that micro task, only at the user's request. It covers no other micro task and no shared setting, and a Lead cannot grant it to anyone.

**名下的微任务 / owned micro task**:
A micro task a Lead delegates under the micro task that carries delegation authority. It belongs to that micro task, not to the buddy executing it, so it stays there when that micro task changes hands. The Lead decides its boundaries and accepts it; the Host does neither.
_Avoid_: child task, sub-task

**Router buddy**:
A buddy acting with Router authority in one of the three planes (三个面 / three planes): the routing plane, the maintenance plane and the profile plane. The user lists one or more buddies in order for the routing plane, and the first available one holds it; the maintenance and profile planes each have the one buddy the user names. Unlike a Worker's result, its output takes effect without Host acceptance; the blackboard checks it for bounds and structure only. Short form: Router.
_Avoid_: Router agent, decision Buddy, selector (for the buddy)

**路由面 / routing plane**:
The Router's plane that chooses the Worker buddy for one micro task within its routing bounds, in fast or review mode; each choice is one routing calculation. The console names it by its work alone, 路由 / Routing, without the word plane.
_Avoid_: 工作面 / work plane (it reads as a name for all three planes), 执行面

**维护面 / maintenance plane**:
The Router's plane that classifies finished micro tasks into the domain tree and the task types and writes each buddy kind's evaluation from the recorded outcomes. The console names it by its work alone, 维护 / Maintenance, without the word plane.

**画像面 / profile plane**:
The Router's plane that builds model profiles from public sources. The console names it by its work alone, 画像 / Profiles, without the word plane.

**路由边界 / routing bounds**:
The legal candidates a Router may choose from: the published, enabled and available buddies on the micro task's frozen execution target that satisfy its required capabilities and the user's pins and exclusions within that target. The blackboard checks a Router's choice against these bounds only, never its judgment.

**执行目标 / execution target**:
The execution node a Host authorizes a micro task to run on (`executionTarget` on `submit`). It defaults to `"local"` (the blackboard's own execution node) or names one explicit paired execution node; routing bounds freeze the execution target before evaluating pins, aliases or candidates, so remote buddies never enter a `"local"` micro task's candidates.
_Avoid_: target alone (which names the acceptance integration target), 目标机器 / target machine (as the contract term)

**路由计算 / routing calculation**:
One run of the Router buddy that chooses the Worker buddy for one micro task within its routing bounds. The blackboard records it as an execution of its own, with a state, usage and a detail. When the bounds leave a single candidate or the Host names the buddy, no routing calculation runs.
_Avoid_: 内部路由, 决策任务 (a decision is the Host's), 路由 alone (routing is the micro task's step, which may need no Router)

**用户 / user**:
The person on whose behalf buddies work: the source of their authority, the owner of shared settings and the holder of the global view. User authority is not a buddy role.
_Avoid_: 用户 or user for the developer of this project

**开发者 / developer**:
The person who builds this project and sets its direction. Records say the developer whenever they mean that one person: who decided, asked for, reported or authorized something, and whose machine, board or accounts a record describes. A user is anyone who uses the product.
_Avoid_: 用户, user (for the developer)

### Routing knowledge

**模型画像 / model profile**:
The public picture of a model: its positioning and its commonly reported strengths and weaknesses, each with a source. It belongs to the model, is shared by every buddy that uses the model and does not depend on the user's work.
_Avoid_: model card, evaluation (for public information)

**评价 / evaluation**:
What the blackboard's recorded outcomes show about one buddy kind in this user's work, organised by the domain tree and the task types: counted results, accumulated as each micro task closes, and a summary. It belongs to the buddy kind.
_Avoid_: card, assessment, profile (for local evidence)

**归纳 / summary**:
The maintenance plane's written observations about one buddy kind, citing the micro tasks they rest on. It holds no numbers; the counted results stand beside it.

**领域树 / domain tree**:
The user's own vertical domains as a tree, each node the kind of expertise their micro tasks call for, grown from those micro tasks and maintained by the Router, with no limit on nodes or depth. A domain is neither a project nor a task type.
_Avoid_: 领域清单 / domain list

**任务类型 / task type**:
One of seven fixed kinds of work: create (新建), change (改造), debug (排错), verify (验证), review (审查), research (调研) and write (撰写).

**探索 / exploration**:
An occasional routing choice of the buddy kind with the fewest samples for the micro task's domain and task type, made to gather evidence about it; the user sets how often.

### Where buddies run

**harness**:
A native agent product in which a buddy runs, such as DSH, ZCode, Codex, Claude Code or Antigravity. One harness can run buddies in any role.

**形态 / form**:
The way a harness is run: as a CLI in a terminal, or as an app (a desktop app or an IDE extension), such as the Claude Code CLI or the Codex app. One harness can behave differently in its forms, so a statement about a harness names its form unless it holds for every form.
_Avoid_: 前端, frontend (that is the console's), client

**adapter**:
The connector through which an execution reaches the blackboard: a harness in one of its roles or a command. A micro task always runs a buddy through a harness; a command execution is never a micro task.

**模型 / model**:
One concrete language model, whoever provides it. Providers, communities and users may call the same model by different names.

**模型的对应关系 / model correspondence**:
The blackboard's record of which model each model service's name stands for. Equal names under different providers are one model; a different name is a model of its own until a correspondence joins it to another, suggested by the profile plane or set by the user. A change, including marking that a name now stands for a newer model, holds from the moment it is made.

**模型服务 / model service**:
One provider's service of one model. The blackboard knows a provider only by the name a harness gives it, so it identifies a model service by `(nodeId, harness, provider, model)`, for example `local / dsh / deepseek-official / deepseek-flash`; a buddy is a model service used through that harness at one reasoning effort. Buddy kind evaluation and model profiles remain shared across execution nodes.
_Avoid_: family, 模型家族 (a model family is commonly a series of several models); model (for one provider's service of it)

**并发组 / concurrency group**:
A user-managed group of one or more model services that share one concurrency limit, or an empty group awaiting members. Each model service belongs to one concurrency group across all its effort levels, and newly discovered services with the same `(harness, provider, model)` default to sharing a group across execution nodes so shared accounts do not silently exceed provider concurrency limits. The blackboard counts unresolved attempts against the group's limit and never attaches quota cooling to it.

**冷却组 / cooling group**:
An optional user-managed group of model services that share one provider quota bucket and therefore cool together on a quota rejection, or an empty group awaiting members. Membership is sparse: a model service belongs to at most one cooling group, and members may span models, providers, harnesses and execution nodes. When ungrouped, a model service cools only itself.

**提供方 / provider**:
Whoever serves models to a harness: a model's own vendor or another party. In a buddy's identity it is the name the harness gives that source.
_Avoid_: 供应方, 服务商

**订阅 / subscription**:
A way of paying for model use: a plan bought from a vendor for a period, whose terms and limits bound how it may be used, whether the harness signs in with an account or with a key the plan issued.
_Avoid_: 订阅登录 / subscription sign-in (the sign-in method does not decide the plan), 第一方登录 / first-party login (a vendor's own API key is first-party too)

**按量 / metered**:
A way of paying for model use: each request billed by usage to the owner of the key, under the terms of the provider that issued it.
_Avoid_: BYOK, API 密钥 / API key (as a way of paying: a key can belong to a subscription)

**提供方拒绝 / provider rejection**:
A provider declining to serve a turn, as the harness reports it in a structured code. It is one of three kinds: 额度耗尽 / quota used up, which puts the provider into cooling; 限流 / rate limited; and 满载 / overloaded, when the provider has no room for that model service at the moment. An authentication failure is not a provider rejection, and neither is an error the harness reports only as text.
_Avoid_: quota failure (for the whole: quota is one kind), refusal (for a provider's; the blackboard and the Router refuse requests)

**输入上限 / input limit**:
How large an initial input one harness accepts in one native request, counted the harness's own way, as its adapter declares it: 已知 / known, with a value, a unit and the harness form and versions it was verified on, or 未知 / unknown, when no value was found, which does not mean unlimited.
_Avoid_: context window, token budget (those belong to a model, not to a harness)

**输入拒收 / input rejection**:
A turn that does not start, or that its harness refuses, because its initial input is too large. 本地核对拒收 / rejected by local preflight: the blackboard measured the assembled prompt against a known input limit and did not start the native turn. 原生拒收 / rejected by native admission: the harness refused the input with a structured code saying it was too large. Either way the micro task stops at the Host boundary with the sizes of the prompt's parts. An input rejection is not a provider rejection.
_Avoid_: input too long, overflow

**冷却 / cooling**:
The time a cooling group, or an ungrouped model service, sits out automatic routing after a provider rejection for quota. It grows with consecutive rejections, ends by itself or when the user clears it, and a later success ends the sequence. Cooling applies only to the rejected model service's cooling group when it belongs to one, or to that model service alone across its effort levels when ungrouped, and never changes the user's enablement or preferences.
_Avoid_: 额度耗尽 / exhausted (for the cooling state; a rejection that interrupts a turn is still reported as quota used up), quota window

**会话记录 / session record**:
What one execution showed while it ran, as the harness gave it: messages, the reasoning it supplied, tool calls and plans, kept for the console to display. It is not evidence of what happened: settlement, acceptance and stop decisions never read it. It is deleted with its macro task, or with its micro task when that belongs to no macro task.
_Avoid_: transcript, 会话日志 (for the product's record; a harness's own session store is its native session)

**改派 / reroute**:
A new routing decision for the same micro task, without starting another micro task: at a Host's request, or by the blackboard when the chosen buddy's provider rejected the turn, for quota or because the model service was overloaded, before its model started.
_Avoid_: 重派, 换 buddy (for the routing step itself)

**模型目录 / model catalog**:
The blackboard's record of the models and reasoning efforts a harness reported it can provide, and so of which buddies exist in that harness. Each catalog belongs to one `(nodeId, harness)`. It is a reading taken at one moment, not a fact about the harness: a buddy whose model is missing from a later reading is pending, still usable, until a further reading confirms the absence.
_Avoid_: model list (for the blackboard's record; the model list is what the harness itself returns)

**执行进程 / execution process**:
The process an execution node starts for one attempt, carrying it from start to result: it runs the Worker or Router buddy's harness or the plain command, owns the processes started for that run, keeps the attempt's result receipt and submits it to its local execution node to archive for the blackboard, and outlives restarts of both the blackboard and the execution node. Its liveness and state are not a buddy's.
_Avoid_: run controller, Worker runtime, Worker (for this process)

### Work

**项目 / project**:
Where a macro task's work belongs: a Git repository, or an ordinary folder known by its path. A repository stays the same project when it is renamed, moved or copied; a fresh clone is a different project. Every worktree and checkout of one repository belongs to the same project; a worktree or a checkout is not a project. A folder that is moved or renamed becomes a new project, and a folder that later becomes a Git repository stays the same project.
_Avoid_: 工作区, workspace (an execution workspace is a checkout, not a project); 仓库, repository (for every project: a project may be a folder)

**宏任务 / macro task**:
A user's overall piece of work: it carries a goal statement and groups the micro tasks submitted for it for browsing; it holds none until the first is submitted. It is the unit by which the user deletes records, pauses, resumes and ends work; a micro task that belongs to no macro task is deleted on its own. It grants no control authority and schedules nothing, except that a paused macro task holds its work until it is resumed.
_Avoid_: 工作目标, objective

**目标说明 / goal**:
What a macro task is meant to achieve, how far counts as done and what is left out. The Host writes it when it creates the macro task and revises it whenever the direction changes; every revision is kept with its time. It is not part of a Worker's input and does not track progress.
_Avoid_: 描述, description (the fixed display text it replaces)

**微任务 / micro task**:
One bounded piece of work that a Host buddy delegates and accepts; it may span several Worker turns. Every micro task belongs to at most one macro task.
_Avoid_: 委派 (as a noun), delegation, governed goal

**委派 / delegate**:
What a Host buddy does when it hands a micro task to the blackboard for a Worker buddy to execute. The word names the act, never the piece of work.

**修正 / fix**:
A micro task submitted to repair a defect found in another micro task after that one was accepted. It names the micro task it fixes; the fixed micro task stays accepted and counts as a defective delivery.
_Avoid_: correction (a run's in-turn correction of a model's answer), reopening (acceptance is final)

**执行回合 / turn**:
One Worker buddy execution ending in a result or an attention boundary; a Lead's turn may also end waiting on its owned micro tasks.

**问询 / inquiry**:
A question the micro task's Host or Lead puts to its running turn through the blackboard, together with the answer correlated with it. It changes neither the turn's task nor its authority, and it is not a continuation.
_Avoid_: 询问, 消息 (the stored record is a message; the act is an inquiry)

**检出 / checkout**:
The working copy of a project's Git repository in which a Worker executes a micro task: a worktree the blackboard creates for that micro task, or the Host's existing checkout. It isolates nothing at the operating system level.
_Avoid_: 工作区, workspace (for the checkout itself)

**不带检出的微任务 / micro task without a checkout**:
A micro task whose Worker works directly in the folder the Host names, a Git repository or an ordinary folder, with nothing copied and nothing sealed. Each of its turns ends in a fixed result; with write access the Worker changes the folder itself, and the blackboard keeps no copy of those changes.
_Avoid_: 无仓库的微任务 (it may run in a repository)

**固定结果 / fixed result**:
The result the Worker delivered at the end of a turn of a micro task without a checkout, kept by the blackboard with its digest. Acceptance binds it; the files it names are not part of it.

**封存 / seal**:
The fixed artifact the blackboard makes of a checkout's content when a turn ends; acceptance judges it, never the Worker's own report. A micro task without a checkout has no seal; its turns end in fixed results.
_Avoid_: 第 N 封 (say 第 N 回合的封存), 快照

**预期时长 / expected duration**:
When the Host expects a micro task to be done, given with every micro task as the Host's judgment of its size; the Router reads it too. Reaching it stops nothing; it is the moment the Host is reminded to look, and the reminder repeats each time the same span passes again.
_Avoid_: timeout, deadline, time limit (for delegated work)

**有序收尾 / wrap-up**:
Stopping a running micro task through the blackboard so that its Worker says what is done and what is not and delivers before it stops; a forced stop follows when the grace period ends. Either way a checkout's partial output is sealed, while a micro task without a checkout keeps only the result its Worker delivered.
_Avoid_: graceful shutdown; cancel (for the summary itself); `收尾` on its own

**暂停 / pause**:
The user's stop of a whole macro task from the console: its running turns are interrupted through the harness and recorded so they can be continued, and its queued work does not start until it is resumed; nothing is concluded or reclaimed.
_Avoid_: 停止 or 急停 (for this), suspend

**继续 / resume**:
The user's undoing of a pause from the console: the blackboard continues each micro task the pause interrupted, with the same buddy, access and scope, and releases the work it held.
_Avoid_: 续接 / continue (the Host's verb for one micro task), restart

**结束 / end**:
The user's closing of a macro task from the console: each unfinished micro task is stopped and concluded as ended by the user, so its checkout is reclaimed; delivered micro tasks are left to the Host.
_Avoid_: 删除 (which removes records), 取消 / cancel

**权限档位 / permission level**:
How far a buddy may go in one run, in five levels from narrow to wide: 不用工具 / no tools (no native harness tools or user external tools; it may call only the execution's own read-only session query service), 只联网 / web only (it may search the web and fetch pages; it cannot touch local files or the user's other connected data, and runs no commands), 只读 / read-only (read and search; no file may be modified), 写检出 / checkout-write (edit and run commands; files may be modified only inside the micro task's checkout, or the folder it works in when it has none) and 放开 / full access (no limit on where files are modified). The first two say which tools exist; the last three say where files may be modified and nothing about the network. A Worker buddy's level is one of the last three, chosen by the Host when it delegates and changeable between turns; a Router buddy's level follows from what it is doing. A harness carries a level out either 强制 / enforced, when its sandbox or tool limits stop what the level excludes, or 约定 / by convention, when it is only asked to stay inside and the blackboard checks afterwards what it can.
_Avoid_: 权限清单, sandbox mode (a level is not a list of grants, and a sandbox mode is only how one harness carries a level out)

**换档 / level change**:
Short for changing a micro task's permission level between turns: the Host continues the micro task with another level, and the next turn runs at that level.
_Avoid_: 切换模式, mode switch (a native mode is only how one harness carries a level out)

**未知事件 / unknown event**:
A native event or reply shape that a harness's run module does not recognize. It is a fact, never a failure: it is counted by type and returned with the run's result for the Host to see.
_Avoid_: 没读懂的事件, protocol error (an unknown event is not an error)

**未证实项 / unconfirmed item**:
Something a run asked its harness for and could not confirm from what the harness reported back, such as a restriction or the reading of the model catalog. The run continues and its result names the item; it does not mean the harness refused or ignored the request.
_Avoid_: 未验证的限制 (as a reason to refuse a run)

**未知结束 / unknown end**:
A run whose native side ended in a way the run module could not read as success or as failure. It is never treated as success: the turn fails with a reason that names what was unread.
_Avoid_: 结束未确认 (that says a process's stop was not confirmed, a different fact)

**换手 / handoff**:
A micro task passing to a different buddy between turns: the buddy that executed its earlier turns stops, and another executes the next. The micro task and the micro tasks under it stay the same.
_Avoid_: 接管, takeover

**验收 / acceptance**:
The Host's evidence-backed judgment on a seal or a fixed result, separate from Worker completion.

**三方交叉验证 / three-way cross-check**:
At acceptance the Host checks the brief with its later inputs, the buddy's report and the seal or fixed result against one another, and trusts none of them alone: the brief may miss what the Host left out, the report may flatter, and the artifact may drift from the brief. When a Worker only answers, its report and its fixed result may be the same text, and only two of them remain to compare.

**打回 / send back**:
The Host's handling of a delivered micro task it does not accept: it continues the same micro task with what must change, so another turn runs in the same checkout, by the same buddy unless the Host names another; nothing counts as accepted until a later seal or fixed result is accepted.

### Checks

**清场 / teardown**:
The last step of a check run: the check runner proves that everything the run started has stopped, and only then removes its private roots; when it cannot prove that, it keeps them with their evidence. A Worker's last step on a test machine, ending what it started there and removing its working directory, is also a 清场.
_Avoid_: `收尾` (that word belongs to 有序收尾 / wrap-up)

### What records say

**原因 / reason**:
Why something the blackboard did or observed happened, recorded as one fixed code for one fact together with the facts it needs, never as a sentence. Whoever reads it supplies the words, in the reader's language, and any advice on what to do next.
_Avoid_: 说明, remedy (fixed advice is the reader's, not stored with the reason)

**内容 / content**:
Text that a buddy or a native harness wrote, such as a Host's continuation, a Worker's result, a Router's explanation or a harness's own message about a model. It is kept and shown as written; the blackboard never turns content into a reason or a reason into content.
_Avoid_: reason (for words someone wrote)

**备注 / note**:
The content someone attaches to an action of their own: a Host's decision, continuation, cancellation, scope change, acceptance or request for full access, the user's stop of a macro task, a Router's choice of buddy. Some actions require one; where it is left out, the blackboard writes nothing in its place, because the record already says who acted.
_Avoid_: reason (for these words)

**诊断 / diagnostic**:
Error detail meant for the developer, such as a native error code or the text of a failure. It travels with the error it explains and is not a reason.
