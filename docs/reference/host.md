# Waiting as a Host

This page owns how any Host waits on its micro tasks and finds open work again. Codex and Claude Code each add a page for the native mechanism they use to wait ([Codex](host-codex.md), [Claude Code](host-claude-code.md)); every other Host follows this page alone. The common create → submit → await → continue → accept path is in [usage.md](usage.md).

## One wait per running micro task

`await` with a `runId` returns when that micro task reaches a boundary, delivers, sends a reminder, meets a new execution or service issue or the wait window ends; it never starts work and never cancels it. Run one `await` per running micro task. `interrupt` requests a stop without waiting; use `await` to observe shutdown before deciding what to do next. If your harness can run a command in the background and wake you when it exits, run each `await` that way and keep working; otherwise run it in the foreground, where it holds your turn. `waitSeconds` defaults to 86,400 seconds (24 hours), which is also its maximum; give a foreground `await` one shorter than your command tool's own time limit, so that the wait ends before the tool gives up on it.

Act on the reply's `outcome`, using the ids it carries:

- `delivered`: read the full `get`, check the Worker's report and the fixed output against the brief, then `accept` the `artifactId` or send it back with `continue`.
- `waiting-host`: answer its `requestId` with `continue`.
- `native-silence` reports a possibly stalled execution after a quiet period. Inspect its compact `activity` (or `get`), then wait again.
- `issue`: a new execution or service issue, given first in `executionIssues` or `serviceIssues` alongside compact `activity` when running; tell the user when it needs them, then wait again.
- `paused`: the user paused the macro task in the console and its turn was interrupted; the micro task keeps running state and continues on its own when the user resumes it, so wait again. Pausing and resuming decide nothing about the micro task ([ADR-033](../decisions/033-macro-task-pause-resume-end.md)).
- `wait-timeout` or `unavailable` ends only that wait: `wait-timeout` carries compact `activity` when running; wait again for the same `runId`.
- Any other outcome is a stopped micro task: read the full `get` and act on its `actions`. If `providerRejection.code` is `content-policy`, do not reroute or switch buddies/providers to bypass the refusal; report the provider's rejection to the user instead.

Each new issue ends a wait once: an issue that stays open does not end the next wait again, its reappearance after it cleared is a new issue, and an issue that cleared before any wait saw it is not reported. Other replies can carry the open issues too. `EXECUTION_UNKNOWN` says the service cannot verify an execution's process: tell the user and keep waiting on the same `runId`, since unknown never means stopped.

Answer exactly the ids a reply gives, never ones remembered from an earlier reply. If a reply is lost, send the same request again, whatever the command: it returns the original instead of acting twice. Do not poll `get` beside a wait.

## Before the turn ends

Unless your harness wakes an idle session when a background command ends, nothing wakes a Host after its turn has ended, so the turn does not end while a micro task this Host submitted is still running or waiting on the Host. Before the final reply, ask the blackboard instead of trusting memory, which a context compaction may have dropped: `get` with the macro task's `macroTaskId` lists its micro tasks with their states, and `get` with the project's `cwd` lists the project's macro tasks with their `state` and `counts` and its standalone micro tasks with their `state` and `actions`. The board does not record which Host submitted a micro task, so the project's list includes the work of other sessions. Wait on the micro tasks that are still running; continue, accept or cancel the ones that wait. A wait that ends without an outcome to act on is not a reason to end the turn. When the turn has to end anyway — the user asked for a stop, the next step needs the user, or the user asked for the work to [outlive the turn](usage.md#background-work-that-outlives-the-turn) — the final reply names each micro task left open with its `runId` and what it waits for.

## The launcher outside the sandbox

A cold start writes the private state directory and opens local IPC, and every later call reaches the service over local IPC; a Host sandbox that refuses either gets `LAUNCH_ACCESS_DENIED` from the launcher ([operations](operations.md#launcher-sandbox-and-environment)). Allow the exact absolute launcher command through your harness's own setting for running a command outside its sandbox. Have the user or the Host's owner apply that setting; do not disable the sandbox globally and do not change Host settings for the user. A service that is already running keeps its own permissions; attaching to it does not re-sandbox it.

A Host response may include `unsettledRuns` for other stopped micro tasks in the same scope. Review the listed items and their legal actions; an absent field means no reminder was returned.
