<p align="right"><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <img alt="hey-my-buddy" src="docs/assets/banner-light.svg" width="100%">
</picture>

<p align="center"><b>Delegate the work. Keep the responsibility.</b></p>

<p align="center">
  The coding agent you work with hands bounded tasks to other coding agents on your machine or paired devices,<br>
  and checks every result before accepting it.
</p>

<p align="center">
  <a href="#how-it-works">How it works</a> ·
  <a href="#install">Install</a> ·
  <a href="#first-steps">First steps</a> ·
  <a href="#status-and-limits">Status</a> ·
  <a href="#documentation">Docs</a>
</p>

---

## What is hey-my-buddy

hey-my-buddy lets the coding agent you already work with hand parts of its work to other coding agents on your machine or paired devices, and check each result before it lands.

- **Your agent stays in charge.** The coding agent you work with is the *Host buddy*: it splits the work, hands bounded parts to other agents and decides what is accepted. Any agent that can run the hey-my-buddy command can be the Host.
- **Other agents do the parts.** A *Worker buddy* is a coding agent in the CLI of DeepSeek Harness, ZCode, Codex, Claude Code or Antigravity, with the models and efforts you enabled. hey-my-buddy picks one for each part, or the Host names it.
- **Nothing is accepted unchecked.** In a Git repository each Worker works in its own checkout, and the Host reviews the result and runs the checks before anything reaches your branch. A Worker can also work directly in a folder you name, which suits an answer or a document; what it writes there is not sealed, so the Host checks the folder itself.
- **Use your own devices together.** The 0.88.0 source combines each device’s blackboard and execution node in one service. A Mesh connects trusted devices through multiple independent Bridges and single-use ten-minute `hmb-pair://` mesh links with server-synced expiry, revocation, and directed trust (outbound-only or bidirectional); each device retains its own harness settings and catalog, and unbinding a device clears its live catalog, stops its active inbound work and frees its alias.
- **Work outlives your session.** A closed terminal, a lost connection or a service restart never cancels work; pick it up again by its id.
- **See who is doing what.** A private local console shows each piece of work as a timeline, every buddy's load and your settings.
- **Your harnesses, as you set them up.** Workers run in your own harnesses with your settings, providers, sign-in, skills, MCP servers and hooks; hey-my-buddy changes none of them and never keeps or forwards your credentials. See [accounts and terms](docs/terms.md).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/console-timeline-en-dark.png">
  <img alt="Macro task detail in the console" src="docs/assets/console-timeline-en-light.png" width="100%">
</picture>

## How it works

1. **Delegate.** The Host writes a *micro task*: what to do, which files it may change and how to check it. It hands the micro task to the *blackboard*, a local service that keeps every step.
2. **Run.** The blackboard picks a Worker: the only one that fits, or a *Router buddy*'s choice among several, unless the Host names one. The Worker works in its own checkout, or directly in the folder the Host names. The Host can ask the running turn a question; when the Worker needs a decision, it stops and asks.
3. **Seal.** When the turn ends, the blackboard seals the checkout as it stood, so the result cannot change afterwards. For work done directly in a folder it fixes the Worker's result instead; the folder itself is not sealed.
4. **Review.** The Host checks the result against the micro task and runs the checks. It can `interrupt` active or queued work, inspect the stopped output, then `continue` it or terminally `cancel` it with a note; cancellation is not acceptance. Host replies can include `unsettledRuns` reminders for other stopped work in the same scope.
5. **Accept.** The Host integrates the sealed result into your repository and accepts it; only accepted work lands there. A result from work done directly in a folder is accepted without integration.

Related micro tasks form a *macro task*. The whole loop, with routing, inquiry, sending back and a *Lead buddy* that delegates on the Host's behalf:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-en-dark.svg">
  <img alt="The Host buddy delegates a micro task to the blackboard; unless the Host names a buddy, the blackboard takes the only eligible buddy or a Router buddy chooses among the candidates, and when none fits the micro task goes back to the Host; a Worker buddy runs a turn in its own checkout or directly in your folder; the Host can ask a running turn a question through the blackboard; when the turn ends its output is fixed and waits for the Host's acceptance; the Host checks the brief, the Worker's report and the output against one another, then accepts the output or sends it back, by default to the same Worker. A Git project takes in only accepted work. A Lead buddy delegates micro tasks of its own and accepts them." src="docs/assets/architecture-en-light.svg" width="100%">
</picture>

The details are in [workflow](docs/reference/workflow.md) and [architecture](docs/reference/architecture.md).

## Install

It needs [uv](https://docs.astral.sh/uv/), and Git 2.40 or later for work in a Git repository.

```sh
uvx hey-my-buddy@0.79.2 install
```

This installs one agent skill at `~/.agents/skills/hey-my-buddy`, which carries its own launcher, and a private service under `~/.local/share/hey-my-buddy` (`%LOCALAPPDATA%\hey-my-buddy` on Windows). Where Claude Code or Antigravity is installed, it also links the skill where that harness looks for skills: `~/.claude/skills/hey-my-buddy` and `~/.gemini/config/skills/hey-my-buddy`. It never changes your `PATH`, shell or agent settings.

The published package example above is 0.79.2. This checkout is 0.88.0; to try its source, build the wheel and install it:

```sh
uv build --wheel --out-dir dist
uvx --from "$PWD/dist/hey_my_buddy-0.88.0-py3-none-any.whl" hey-my-buddy install
```

<details>
<summary>Or let your agent install it</summary>

```text
Install hey-my-buddy on this machine for me.

1. Use the version I name, or the wheel I give you.
2. Run the install outside your sandbox through your own permission mechanism, without sudo.
3. Before it writes anything, list every path it will create or replace.
4. Report the skill version and place, the harness links, the service action and whether a backup was taken.
5. Verify with ~/.agents/skills/hey-my-buddy/scripts/hey-my-buddy health.
6. On LAUNCH_ACCESS_DENIED, allow that exact launcher command and retry. On UPGRADE_NOT_IDLE, report the listed work and wait; never cancel work to force an upgrade.
```

</details>

Upgrading runs the same command with the newer version. An upgrade that changes the contract refuses while work is running and takes a verified backup before it switches. [Operations](docs/reference/operations.md#installation) has the details, error codes and recovery.

## First steps

Ask your Host buddy in plain words, for example:

> Use hey-my-buddy to have a buddy check the links in this README and report the broken ones.

The skill tells the Host the rest. To look around yourself:

```sh
~/.agents/skills/hey-my-buddy/scripts/hey-my-buddy health    # routing and capacity
~/.agents/skills/hey-my-buddy/scripts/hey-my-buddy console   # open the private console
```

In the console, enable the buddies you want to work with and set how many may run at once. [Usage](docs/reference/usage.md) walks from install to a reviewed result; the [CLI reference](docs/reference/cli.md) covers every command.

## Status and limits

- **0.x.** While the version is 0.x the contract can change between middle versions; such an upgrade converts your board in one explicit, backed-up step.
- **Platforms.** macOS, Linux and Windows 11 (x64 and ARM64).
- **Harnesses.** Workers run in the CLI of DeepSeek Harness, ZCode, Codex, Claude Code or Antigravity. What each supports, and how far it is verified on each platform, is in [harnesses](docs/reference/harnesses.md).
- **Execution nodes.** Source version 0.88.0 (contract 0.88.0, schema 52) runs one unified blackboard and execution node service per device, adopts the flat three-field Worker v3 outcome contract and ZCode/DSH same-session Router format corrections ([ADR-042](docs/decisions/042-flat-worker-outcome-and-same-session-router-corrections.md)), and keeps ADR-029 console fixed-rail alignment and discrete concurrency slots. `hey-my-buddy c4-install` downloads manifest-pinned `c4 0.9.0-rc.8` and verifies its SHA-256 without CI/CD coupling to `c-two`; `hey-my-buddy bridge` provides `start`, `status`, `stop` and `rotate-token` and emits an `hmb-bridge://` link. A Mesh keeps independent `bridges[]`; use `mesh-configure`, `mesh-invite`, `mesh-invite-revoke` and `mesh-pair` for directed outbound or bidirectional pairing with server-synced ten-minute invite expiry and periodic `authRevokedNodeIds` sync. Verification on this checkout covers full macOS ARM64 Python/console checks and headless Chromium Playwright checks, live `0.88.0` offline dual-machine upgrades and `schema 51 → 52` migration on macOS ARM64 and Windows 11 x64 with `c4 0.9.0-rc.8` `direct_ipv4` peering, and a live `0.88.0` ZCode Router (`correctionCount: 0`) + DSH v3 Worker end-to-end turn ([0.87.1 record](docs/acceptance/installs/0.87.1.md), [0.87.3 record](docs/acceptance/installs/0.87.3.md), [0.88.0 record](docs/acceptance/installs/0.88.0.md)). Live multi-round ZCode/DSH same-session correction triggers, live v3 CLI turns on Codex/Claude Code/ZCode/Antigravity, full Linux VPS `c4-install`/`bridge` operation, WAN roaming, writable cross-machine Windows turns, and four-platform CI remain unverified. See [execution node operations](docs/reference/operations.md#execution-nodes-and-networking).
- **Accounts and terms.** hey-my-buddy works with your own harness accounts and plans. What it does with them, where your task text goes and which terms apply are in [accounts and terms](docs/terms.md).

## Documentation

- [Documentation index](docs/README.md)
- [Operations](docs/reference/operations.md): install, upgrade, storage, error codes and recovery
- [Usage](docs/reference/usage.md) and [CLI](docs/reference/cli.md)
- [Console](docs/reference/console.md) and [harnesses](docs/reference/harnesses.md)
- [Architecture](docs/reference/architecture.md) and [decisions](docs/decisions/)

## Development

```sh
npm --prefix apps/console ci
uv run --frozen python -m hey_my_buddy.cli.checks
npm --prefix apps/console test
```

[AGENTS.md](AGENTS.md) covers the repository's invariants, layout and checks. Report problems in [GitHub issues](https://github.com/Dsssyc/hey-my-buddy/issues).

## Acknowledgements

Thanks to the [LINUX DO](https://linux.do/) community for providing an open space for technical discussion and open-source sharing.

## License

[MIT](LICENSE)
