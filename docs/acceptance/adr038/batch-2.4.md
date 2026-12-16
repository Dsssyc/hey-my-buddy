# ADR-038 Phase 2 Batch 2.4

The private integration test ran a blackboard and a standalone execution node through two real C4 0.9.0-rc.7 relays on macOS. A model-free Codex App Server fixture exercised native Worker startup and completion. The Board kept the staged and unstaged input commits, and the node read the binary, executable, Unicode and selected untracked inputs. The second turn reused the node’s cached commits and received a verified bundle with an empty object pack.

The test killed the execution root during a separate Git turn and verified the node’s post-stop partial seal on the Board. It also exercised a remote folder, a missing folder, and a Git write-scope conflict. After stopping the node and deleting its state directory, the Host queued a continuation from the imported partial output, concluded the interrupted run, restored the recorded scope conflict and accepted a two-turn output into a divergent local target using Git’s three-way result. The Windows cases exercise path syntax and Git tree expressibility. The integration test uses one physical machine.

Set `C4_BIN_DIR` to the directory containing the tested C4 executable. The regression command was run from the repository root with private check roots.

```sh
env -u HMB_STATE_DIR -u HMB_RUNTIME_ROOT -u HMB_RUNTIME -u HMB_RUNTIME_IDENTITY \
  -u HMB_AGENT_CREDENTIAL_FILE -u HMB_AGENT_CREDENTIAL_FD -u VIRTUAL_ENV -u UV_PROJECT_ENVIRONMENT \
  PYTHONUNBUFFERED=1 PATH="$C4_BIN_DIR:$PATH" \
  uv run --frozen python -m hey_my_buddy.cli.checks \
    tests/python/blackboard/service \
    tests/python/blackboard/tasks/test_execution_targets.py \
    tests/python/blackboard/tasks/test_workflow.py \
    tests/python/blackboard/tasks/test_host_workflow.py \
    tests/python/blackboard/tasks/test_macro_task_deletion.py \
    tests/python/blackboard/tasks/test_workspace_reclamation.py \
    tests/python/blackboard/store/test_schema_44_45.py \
    tests/python/blackboard/store/test_upgrade_chain.py \
    tests/python/blackboard/store/test_upgrade_fixture.py \
    tests/python/buddy \
    tests/python/protocol/test_c4_relay.py \
    tests/python/protocol/test_contract_version.py \
    tests/python/cli/test_cli.py \
    tests/python/cli/test_repository_hygiene.py \
    tests/python/cli/test_documentation_hygiene.py
```

The regression run completed with 2,686 tests across 157 files, including one skip. The targeted reruns used the same environment and check entry point.

```text
tests/python/blackboard/service/test_portable_workspace.py
tests/python/blackboard/service/test_portable_git_verification.py
tests/python/blackboard/tasks/test_execution_targets.py
tests/python/cli/test_repository_hygiene.py
```

```text
tests/python/blackboard/service/test_portable_git_verification.py
tests/python/blackboard/tasks/test_macro_task_deletion.py
tests/python/blackboard/tasks/test_workspace_reclamation.py
```

The portable workspace rerun passed 37 tests and the cleanup rerun passed 83. The request, path, workspace manifest and node control contract rerun passed 17 tests using these paths.

```text
tests/python/protocol/test_local_paths.py
tests/python/protocol/test_workspace_access.py
tests/python/protocol/test_workspace_manifest_references.py
tests/python/protocol/test_node_control_contract.py
```
