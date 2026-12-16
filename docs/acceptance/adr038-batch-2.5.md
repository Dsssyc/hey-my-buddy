# ADR-038 Phase 2 Batch 2.5 verification

The Batch 2.5 console checks covered authenticated relay status and node management, quota group writes and shared occupancy, per-node catalog and harness controls, and the remote execution target in micro task detail. The browser runs used headless Chromium and the synthetic console preview. Python exercised the private HTTP boundary, including CSRF refusal, token-free pairing replies and reads, and relay status refresh when the database had no new writes.

| Check | Result |
| --- | --- |
| Console typecheck and production build | Exit 0 |
| Full Vitest suite | 1,549 tests passed across 125 files |
| Requested headless Playwright suite | 259 checks passed |
| Requested private Python suite | 303 tests passed across 22 files |
| Additional catalog and narrow-console browser regressions | 26 checks passed |
| Additional evaluation and capacity Python regressions | 37 tests passed across 2 files |

The required commands were run from the repository root. The Python invocation cleared inherited service, runtime and agent credentials as specified in [repository maintenance](../../AGENTS.md).

```sh
npm --prefix apps/console run typecheck
npm --prefix apps/console test
npm --prefix apps/console run build
npm --prefix apps/console run test:browser -- apps/console/browser/buddies.check.ts apps/console/browser/catalogue.check.ts apps/console/browser/catalog-layout.check.ts apps/console/browser/catalogue-gestures.check.ts apps/console/browser/catalogue-service-states.check.ts apps/console/browser/cooling.check.ts apps/console/browser/design-rules.check.ts apps/console/browser/execution-nodes.check.ts apps/console/browser/settings.check.ts apps/console/browser/buddy-palette.check.ts apps/console/browser/quota-groups.check.ts
uv run --frozen python -m hey_my_buddy.cli.checks tests/python/console tests/python/cli/test_cli.py tests/python/cli/test_repository_hygiene.py tests/python/cli/test_documentation_hygiene.py tests/python/cli/test_host_preview.py tests/python/protocol/test_contract_version.py tests/python/protocol/test_reasons.py
npm --prefix apps/console run test:browser -- apps/console/browser/buddy-followups.check.ts apps/console/browser/console-small.check.ts
uv run --frozen python -m hey_my_buddy.cli.checks tests/python/blackboard/evaluation/test_evaluation.py tests/python/blackboard/tasks/test_model_service_concurrency.py
```

Live macOS and Windows execution, the public relay recovery scenarios and the installation rehearsal remain in the [Batch 2.6 verification boundary](../decisions/038-execution-nodes-and-cross-machine-delegation.md).
