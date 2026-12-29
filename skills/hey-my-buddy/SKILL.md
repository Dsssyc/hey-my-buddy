---
name: hey-my-buddy
description: Delegate bounded pieces of your current work — implementing, fixing tests, investigating, reviewing — to other coding agents, each routed to a suitable model, then verify and accept the result. Use in the submitting session that owns delegation and acceptance.
---

# Hey My Buddy

The submitting session is the Host: it owns acceptance and authorization; Workers cannot create micro tasks. The project's files and history use its own terms, not the board's (roles, mechanisms, records).

## Start here

Run the launcher (`~/.agents/skills/hey-my-buddy/scripts/hey-my-buddy`; Windows `scripts/hey-my-buddy.cmd`) with one JSON object (positional, `--params-file PATH`, or UTF-8 stdin `-`). `hey-my-buddy help [COMMAND]` lists commands and fields without starting anything; `"output":"full"` shows full replies.

Installing, health, storage and relocation are the user's operations ([operations](../../docs/reference/operations.md#host-operations)).

## Delegate through acceptance

1. One agenda, one macro task: `create` with `cwd`, short `title` and `goal`, or reuse its id via `get` `{"cwd":...}` after handoff; `amend` revises the goal. Use `"macroTaskId":"standalone"` only for one-off work outside an agenda.
2. Give each micro task one reviewable outcome: inputs, checks and plan in the user's language; return attention at the [brief boundary](../../docs/reference/workflow.md#writing-the-brief). Use `buddy: "route"` unless named (`get` `{"buddies":true}`). `cwd` is always local; `executionTarget` defaults to `"local"` (prefer online paired `node-list` nodes over SSH unless upgrading/restarting their daemon; [networking](../../docs/reference/operations.md#execution-nodes-and-networking)). Local allows `checkout: existing | worktree | none`; remote allows `worktree | scratch | macro` (`macro` shares one per-node workspace under a macro task, never `standalone`; `scratch` reclaims after acceptance/cancellation). Set `access` (`read`, `write`, `full` + `accessNote`), plus `inputs` and narrow `writeScope` for Git writes. Replays return the original unless `checkout`, `title` or `executionTarget` conflicts.
3. Submit independent micro tasks before waiting. Wait as the [Host guide](../../docs/reference/host.md) says; Codex and Claude Code add theirs ([codex](../../docs/reference/host-codex.md), [claude](../../docs/reference/host-claude-code.md)). One `await` per running micro task; unknown never means stopped: on `EXECUTION_UNKNOWN` tell the user. `inquire` asks a running turn.
4. At a boundary `continue` its `requestId` with input or conflict `resolution`. To stop active or queued work, `interrupt` it; once `interrupted`, inspect and `continue` its `artifactId`/`turnId` (input, `buddy`, `note`) or terminally `cancel` with `note` (not acceptance). Act on `unsettledRuns` reminders.
5. Reread the brief (full `get`); inspect the report and fixed output. Integrate commits/patch, then `accept` `artifactId` with `note`, `target`, `beforeCommit` (unless its tip is your merge) and `adjusted` if edited — or `notRequired` with reason (required for `none`, `scratch`, `macro`; save needed `scratch` files first). Return defects via `continue` on `artifactId`. Prose and RPC replies are not acceptance.

`hey-my-buddy console` opens the [console](../../docs/reference/console.md) on loopback.

## Capabilities and authority

[Harnesses](../../docs/reference/harnesses.md) own capabilities. Sign-in stays the user's. `access` asks the harness to limit writing and execution, not reading: a Worker reads what its harness allows, a checkout is no OS sandbox, and the brief and what the Worker sends its model reach the provider; keep secrets out of the brief.

A Lead (`delegationAuthority`) only at the user's explicit request, confirmed first ([usage](../../docs/reference/usage.md)).

Preferences, enablement, concurrency and cooling groups, and Router settings belong to the user in the console; ungrouped model services cool independently.
