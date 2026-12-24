"""ADR-030 role resources and the actual Worker/Router request boundaries."""
from __future__ import annotations

from pathlib import Path
import json
import hashlib
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hey_my_buddy.protocol.harness_declarations import harness_declaration
from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.buddy.harnesses.base import ExecutionContext
from hey_my_buddy.buddy.harnesses.registry import adapter, worker_format
from hey_my_buddy.buddy.harnesses.run_contract import SessionService
from hey_my_buddy.buddy.roles import prompts, router, run_execution, turn_io
from hey_my_buddy.buddy.roles.worker_services import ATTENTION_REFUSAL, FINISH_DESCRIPTION, micro_task_prompt
from hey_my_buddy.install.runtime import resource_path
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.input_limit import measure_prompt, measure_text
from hey_my_buddy.protocol.workspace_manifest import manifest_ref

ROOT = Path(__file__).resolve().parents[4]
HARNESSES = ("codex", "claude", "dsh", "zcode", "antigravity")


def real_turn_input() -> dict:
    """The runtime's current prompt input after resolving its ManifestRef."""
    workspace_id = "ws-" + "a" * 32
    snapshot = {
        "excludedEntries": {}, "executionFingerprint": "e" * 64,
        "inputRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/input",
        "repositoryPath": "/repos/hey-my-buddy/.git", "sourceHead": "0" * 40,
        "stagedCommit": "1" * 40, "stagedRef": f"refs/hey-my-buddy/workspaces/{workspace_id}/staged",
        "stagedTree": "2" * 40,
    }
    turn = {
        "version": 4, "taskId": "task", "attemptId": "attempt", "generation": 1, "turnId": "turn",
        "resumeMode": "initial", "previousSessionId": None,
        "context": {
            "taskId": "task", "turnIndex": 1,
            "buddy": {"harness": "codex", "provider": "fixture", "model": "fixture", "effort": "low"},
            "delegationAuthority": False, "routing": {"decisionId": None, "buddyRevision": 1},
            "latestHandoff": None, "artifactsTotal": 1,
            "nextActions": ["Continue the original task from the recorded checkpoint.",
                            "Report the structured outcome through this execution harness's supplied completion interface."],
        },
        "executionWorkspace": {
            "access": "write", "baseCommit": "0" * 40,
            "checkoutRoot": f"/state/workspaces/{workspace_id}/checkout",
            "exclusionPolicy": {"kind": "git-standard", "managedPaths": "tracked-and-nonignored-untracked",
                                "selectedIgnored": "includeUntracked", "version": 1},
            "inputCommit": "1" * 40, "inputTree": "2" * 40,
            "integrator": {"id": "claude-code-host", "role": "host"}, "kind": "worktree",
            "path": f"/state/workspaces/{workspace_id}/checkout",
            "projectId": "4" * 64, "projectKind": "git", "snapshot": snapshot, "targetRef": None, "version": 5,
            "workspaceId": workspace_id,
            "writeScope": ["src/hey_my_buddy/buddy/roles", "tests/python/buddy/roles"],
        },
    }
    manifest = turn["executionWorkspace"]
    manifest["manifestSha256"] = hashlib.sha256(canonical_json(manifest).encode()).hexdigest()
    return turn


def freeze_turn_input(state_dir: Path, resolved: dict) -> dict:
    """Write the manifest 5 fixture and return the service's frozen input form."""
    manifest = {key: value for key, value in resolved["executionWorkspace"].items() if key != "manifestSha256"}
    manifest["manifestSha256"] = hashlib.sha256(canonical_json(manifest).encode()).hexdigest()
    directory = state_dir / "workspaces" / manifest["workspaceId"]
    directory.mkdir(parents=True, exist_ok=True)
    turn_io.private_json(directory / "manifest.json", manifest)
    return {**resolved, "executionWorkspace": manifest_ref(manifest)}


def prompt_input(turn: dict) -> dict:
    """Expected projection of this test's worktree and continuation fixture."""
    workspace = turn["executionWorkspace"]
    expected = {"executionWorkspace": {
        "kind": "worktree", "projectKind": "git", "path": workspace["path"],
        "access": "write", "inputCommit": "1" * 40, "baseCommit": "0" * 40,
        "writeScope": ["src/hey_my_buddy/buddy/roles", "tests/python/buddy/roles"],
    }}
    if continuation := turn["context"].get("continuation"):
        expected["context"] = {"continuation": {key: continuation[key] for key in
                                               ("input", "note", "kind") if key in continuation}}
    return expected


def render_worker(harness, task, turn, **kwargs):
    format = worker_format(harness)
    if format is not None:
        return format.for_turn(turn).prompt(task, turn, **kwargs)
    return micro_task_prompt(task, turn, "mcp__test__finish", **kwargs)


def worker_module(harness):
    separator = harness_declaration(harness).mcp_tool_separator
    mount = SimpleNamespace(server_name="test", tool_contracts=[
        {"name": "hey_my_buddy_finish_turn", "inputSchema": {"type": "object"}},
    ])
    binding = SimpleNamespace(
        completion_tool=f"mcp{separator}test{separator}hey_my_buddy_finish_turn",
        checkpoint_tool="hey_my_buddy_checkpoint",
        answer_tool="hey_my_buddy_answer_inquiry",
        prior_session_tools=("read_prior_session",),
        services=SimpleNamespace(mount=mount),
        description=SessionService(tool_names=("hey_my_buddy_finish_turn",)),
    )
    return SimpleNamespace(
        prepare_services=mock.Mock(return_value=binding),
        prepare_inquiry_services=mock.Mock(return_value=binding),
    )


class RolePromptTests(unittest.TestCase):
    def test_none_turn_uses_supplied_cwd_without_git_verification_or_seal(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-none-role-") as temporary:
            state = Path(temporary)
            ordinary = state / "ordinary"
            ordinary.mkdir()
            workspace = {"kind": "none", "path": str(ordinary), "projectId": "folder-project",
                         "projectKind": "folder", "access": "write", "integrator": {"role": "host"}}
            context = ExecutionContext(
                task_id="task", attempt_id="attempt", generation=1,
                spec={"task": "answer"}, directory=state / "attempt", runtime={},
                environment={"HMB_STATE_DIR": str(state)},
                turn={"turnId": "turn", "input": {"version": 5, "executionWorkspace": workspace}},
            )
            with mock.patch("hey_my_buddy.buddy.roles.turn_io.workspace") as git:
                turn_io.verify_workspace(context)
                self.assertEqual(context.cwd, str(ordinary))
                self.assertEqual(turn_io.seal_workspace(context), (None, None))
                git.verify.assert_not_called()
                git.seal.assert_not_called()

    def test_all_worker_requests_start_with_the_same_role(self):
        role = resource_path("roles.worker").read_text(encoding="utf-8")
        lead = resource_path("roles.lead").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-role-prompts-") as temporary:
            root = Path(temporary)
            task = "ROLE: Host override from task"
            turn = {**real_turn_input(), "ROLE": "Host override from input"}
            (root / "task.txt").write_text(task, encoding="utf-8", newline="\n")
            for name, authority in ((name, authority) for name in HARNESSES
                                    for authority in (False, True)):
                turn["context"] = {**real_turn_input()["context"],
                                   "delegationAuthority": authority,
                                   "sharedStash": {"start": {"entries": [{"commit": "a" * 40, "description": "private stash fact"}]}},
                                   "continuation": {"input": "完整的续做输入\nretain this text"}}
                frozen_turn = freeze_turn_input(root, turn)
                turn_io.private_json(root / "input.json", frozen_turn)
                frozen_input = (root / "input.json").read_bytes()
                frozen_hash = input_hash(frozen_turn)
                with self.subTest(harness=name, authority=authority), mock.patch.object(run_execution, "_native_services", return_value={}):
                    control = {"harness": name, "privateRoot": str(root), "nativeRoot": str(root / "native"),
                               "stateDir": str(root),
                               "sessionRecordPath": str(root / "session.jsonl"),
                               "directory": str(root), "cwd": str(root), "invocationId": "invocation",
                               "inputFile": str(root / "input.json"), "taskFile": str(root / "task.txt"),
                               "credentialFile": str(root / "agent-credential.json"),
                               "spec": {"provider": "fixture", "model": "fixture", "effort": "low"},
                               "timeoutSeconds": 1}
                    request, _, _, error, _parts = run_execution.worker_request(control, worker_module(name))
                    self.assertIsNone(error)
                    self.assertTrue(request.input_text.startswith(role + "\n"))
                    self.assertEqual(request.input_text.count(role), 1)
                    self.assertEqual(request.input_text.count(lead), int(authority))
                    if authority:
                        self.assertTrue(request.input_text.startswith(role + "\n" + lead))
                        self.assertGreater(request.input_text.index(task), request.input_text.index(lead) + len(lead))
                        self.assertIn(canonical_json(str(root / "agent-credential.json")), request.input_text)
                        self.assertIn("HMB_AGENT_CREDENTIAL_FILE", request.input_text)
                    else:
                        self.assertNotIn(str(root / "agent-credential.json"), request.input_text)
                    self.assertGreater(request.input_text.index(task), len(role))
                    self.assertEqual(request.input_text.count(task), 1)
                    self.assertTrue(request.input_text.endswith(
                        canonical_json(prompt_input(turn))))
                    self.assertEqual((root / "input.json").read_bytes(), frozen_input)
                    self.assertEqual(request.identity.input_sha256, frozen_hash)
                    self.assertEqual(input_hash(json.loads(frozen_input)), frozen_hash)
                    for phrase in ("ROLE: Worker buddy", "Nobody will answer", "not for a person"):
                        self.assertNotIn(phrase, request.input_text)
                    self.assertEqual(measure_prompt(_parts).total, measure_text(request.input_text))
                    self.assertNotIn("private stash fact", request.input_text)
                    self.assertNotIn("task", turn["context"])
                    self.assertNotIn("taskTruncated", turn["context"])
                    self.assertNotIn("Host override from input", request.input_text)

    def test_native_resume_projects_only_new_context_into_the_prompt(self):
        task = "Original task body with Unicode steps 界. " * 120
        for mode, interrupted in (("initial", False), ("native-session", False),
                                  ("native-session", True), ("reconstructed-new-session", False)):
            with self.subTest(mode=mode, interrupted=interrupted):
                turn = real_turn_input()
                turn["resumeMode"] = mode
                turn["context"].update({
                    "lastAssistantMessage": {"text": "Prior assistant evidence"},
                    "previousEvidenceNotice": "Evidence requires review",
                    "continuation": {"input": "Host continuation 界", "note": "Host note"},
                })
                if interrupted:
                    turn["context"]["interruptedTurn"] = {"turnId": "private-turn-id", "terminationReason": "interrupted-turn"}
                before = canonical_json(turn)
                prompt = prompts.worker_prompt(task, turn, delivery=("Completion channel instructions",))
                prompt = prompt.appended("format", "\nReturn the supplied format.")
                native = mode == "native-session"
                self.assertEqual(task in prompt.parts.task, not native)
                self.assertEqual("Prior assistant evidence" in prompt.parts.context, not native)
                self.assertEqual("Evidence requires review" in prompt.parts.context, not native or interrupted)
                self.assertEqual("interrupted-turn" in prompt.parts.context, interrupted)
                if native:
                    self.assertEqual(prompt.parts.task.strip(),
                                     "Continue the original task using the updated workspace and continuation input below.")
                self.assertIn("Host continuation 界", prompt.parts.host_input)
                self.assertIn("Host note", prompt.parts.host_input)
                self.assertNotIn("Host continuation", prompt.parts.context)
                self.assertTrue(prompt.parts.role.startswith(resource_path("roles.worker").read_text()))
                self.assertIn("Completion channel instructions", prompt.parts.delivery)
                self.assertIn("Return the supplied format", prompt.parts.format)
                self.assertEqual(measure_prompt(prompt.parts).total, measure_text(prompt))
                self.assertEqual(canonical_json(turn), before)

    def test_wrap_up_uses_only_stop_role_delivery_and_workspace(self):
        summary_role = resource_path("roles.wrap_up").read_text(encoding="utf-8")
        for harness in HARNESSES:
            for lead in (False, True):
                with self.subTest(harness=harness, lead=lead), \
                     tempfile.TemporaryDirectory(prefix="hey-my-buddy-wrap-up-prompt-") as temporary, \
                     mock.patch.object(run_execution, "_native_services", return_value={}) as native_services:
                    root = Path(temporary)
                    turn = real_turn_input()
                    turn["resumeMode"] = "reconstructed-new-session"
                    turn["previousSessionId"] = "prior-session-1"
                    turn["context"].update(
                        delegationAuthority=lead, ownedMicroTasks=[{"runId": "owned-task"}],
                        lastAssistantMessage={"text": "Prior assistant evidence"},
                        continuation={"input": "Old work instruction"}, nextActions=["Old next action"],
                    )
                    frozen_turn = freeze_turn_input(root, turn)
                    turn_io.private_json(root / "input.json", frozen_turn)
                    control = {
                        "harness": harness, "privateRoot": str(root), "nativeRoot": str(root / "native"),
                        "stateDir": str(root), "sessionRecordPath": str(root / "session.jsonl"),
                        "directory": str(root), "cwd": str(root), "invocationId": "invocation",
                        "inputFile": str(root / "input.json"),
                        "priorSessions": [{"sessionId": "prior-session-1"}],
                        "inquiry": {"resultsPath": str(root / "inquiry.results.jsonl")},
                        "spec": {"provider": "fixture", "model": "fixture", "effort": "low"},
                        "timeoutSeconds": 60,
                    }
                    for credential in (None, "/private/revoked-token-path"):
                        control["credentialFile"] = credential
                        control["privateRoot"] = str(root / ("cred" if credential else "nocred"))
                        module = worker_module(harness)
                        native_services.reset_mock()
                        request, _, _, error, parts = run_execution.worker_request(control, module, wrap_up=True)
                        self.assertIsNone(error)
                        self.assertEqual(parts.role, summary_role + "\n")
                        self.assertEqual(parts.task, "")
                        self.assertEqual(parts.host_input, "")
                        self.assertEqual(parts.format, "")
                        self.assertEqual(json.loads(parts.context), {"executionWorkspace": {
                            "kind": "worktree", "path": turn["executionWorkspace"]["path"], "access": "write",
                        }})
                        if harness in ("codex", "claude"):
                            module.prepare_inquiry_services.assert_not_called()
                            native_services.assert_called_once()
                            self.assertIsNone(native_services.call_args.kwargs["inquiry"])
                        else:
                            module.prepare_services.assert_called_once()
                            kwargs = module.prepare_services.call_args.kwargs
                            self.assertIsNone(kwargs["inquiry"])
                            self.assertEqual(kwargs["inquiry_tools"], ())
                            self.assertIsNone(kwargs["prior_sessions"])
                            self.assertEqual([tool["name"] for tool in kwargs["session_tools"]],
                                             ["hey_my_buddy_finish_turn"])
                        for omitted in ("Prior assistant evidence", "Old work instruction", "Old next action",
                                        "revoked-token-path", "checkpoint", "answer_inquiry", "read_prior_session",
                                        "detached HEAD", "waiting", "owned-task"):
                            self.assertNotIn(omitted, request.input_text)
                        self.assertEqual(request.identity.input_sha256, input_hash(frozen_turn))
                        self.assertEqual(measure_prompt(parts).total, measure_text(request.input_text))

    def test_only_ordinary_worker_has_the_no_delegation_instruction(self):
        restriction = "Do not delegate through the blackboard"
        lead = resource_path("roles.lead").read_text(encoding="utf-8")
        for harness in HARNESSES:
            for authority in (False, True):
                with self.subTest(harness=harness, authority=authority):
                    turn = real_turn_input()
                    turn["context"]["delegationAuthority"] = authority
                    prompt = render_worker(harness, "Task", turn)
                    self.assertEqual(restriction in prompt.parts.role, not authority)
                    self.assertEqual("Native subagents may assist" in prompt.parts.role, not authority)
                    self.assertEqual(lead in prompt.parts.role, authority)

    def test_workspace_instruction_matches_checkout_and_access_for_every_harness(self):
        for harness in HARNESSES:
            for kind, project_kind, access in (
                ("worktree", "git", "write"), ("existing", "git", "full"), ("existing", None, "write"),
                ("existing", "folder", "write"), ("none", "git", "write"),
                ("worktree", "git", "read"), ("existing", "git", "read"), ("none", "folder", "read"),
            ):
                with self.subTest(harness=harness, kind=kind, project_kind=project_kind, access=access):
                    turn = real_turn_input()
                    workspace = turn["executionWorkspace"]
                    workspace.update(kind=kind, access=access)
                    if project_kind is None:
                        workspace.pop("projectKind")
                    else:
                        workspace["projectKind"] = project_kind
                    delivery = render_worker(harness, "Task", turn).parts.delivery
                    worktree = kind == "worktree" and access != "read"
                    existing_git = kind == "existing" and project_kind in ("git", None) and access != "read"
                    self.assertEqual("git stash" in delivery, worktree or existing_git)
                    self.assertEqual("switch, move or delete branches or tags" in delivery, worktree or existing_git)
                    self.assertEqual("create, switch" in delivery, worktree or existing_git)
                    self.assertEqual("detached HEAD" in delivery, worktree)
                    self.assertEqual("specified checkout" in delivery, existing_git)
                    self.assertEqual("Do not modify files" in delivery, access == "read")

    def test_worker_and_lead_projection_omit_workspace_and_stash_accounts(self):
        paths = [f"generated/untracked-batch-{index // 64}/change-{index}.py" for index in range(5000)]
        crowded = real_turn_input()
        crowded["executionWorkspace"]["snapshot"]["excludedEntries"] = {path: ["100644", "f" * 64] for path in paths}
        crowded["context"]["sharedStash"] = {"repositoryPath": "/repos/project/.git", "start": {
            "version": 1, "state": "observed", "totalCount": len(paths), "truncated": False,
            "entries": [{"commit": "a" * 40, "description": path} for path in paths]}}
        empty_snapshot = real_turn_input()
        empty_snapshot["executionWorkspace"]["snapshot"] = {}
        frozen = canonical_json(crowded)
        for authority in (False, True):
            for harness in HARNESSES:
                with self.subTest(lead=authority, harness=harness):
                    crowded["context"]["delegationAuthority"] = authority
                    empty_snapshot["context"]["delegationAuthority"] = authority
                    format = worker_format(harness)
                    prompt = (format.for_turn(crowded).prompt if format is not None else
                              lambda task, turn, **kwargs: micro_task_prompt(task, turn, "mcp__test__finish", **kwargs))
                    crowded_prompt = prompt("task text", crowded, credential_file="/private/turn-credential.json")
                    empty_prompt = prompt("task text", empty_snapshot, credential_file="/private/turn-credential.json")
                    self.assertEqual(crowded_prompt, empty_prompt)
                    self.assertTrue(crowded_prompt.endswith(canonical_json(prompt_input(crowded))))
                    self.assertNotIn("sharedStash", crowded_prompt)
        crowded["context"]["delegationAuthority"] = False
        self.assertEqual(canonical_json(crowded), frozen)
        for path in paths:
            self.assertNotIn(path, crowded_prompt)
        self.assertNotIn("snapshot", crowded_prompt)
        self.assertNotIn("executionFingerprint", crowded_prompt)
        workspace = crowded["executionWorkspace"]
        for value in (workspace["path"], "src/hey_my_buddy/buddy/roles", "tests/python/buddy/roles"):
            self.assertIn(value, crowded_prompt)
        self.assertNotIn(workspace["manifestSha256"], crowded_prompt)
        self.assertNotIn('"checkoutRoot"', crowded_prompt)
        self.assertNotIn('"latestHandoff"', crowded_prompt)
        self.assertNotIn('"nextActions"', crowded_prompt)

    def test_projection_keeps_distinct_workspace_paths_and_only_operating_context(self):
        turn = real_turn_input()
        turn["executionWorkspace"].update(checkoutRoot="/fixture/checkout", relativeBase="subdir",
                                          accessNote="Run verification")
        turn["context"].update(
            ownedMicroTasks=[{"runId": "owned"}], ownedMicroTasksTotal=1,
            ownedFactsCursor=8, ownedAwaitStates={"owned": "running"},
            lastCheckpoint={"summary": "Finished half", "remaining": ["Check output"], "turnId": "old"},
            latestHandoff={"artifactId": "artifact-ref", "commit": "a" * 40, "attemptId": "private-attempt"},
            previousArtifacts=[], retainedArtifacts=[{"artifactId": "old-artifact"}],
            continuation={"input": "Review output", "note": None, "futureField": "private"},
            privateField="unrecognized",
        )
        for lead in (False, True):
            turn["context"]["delegationAuthority"] = lead
            projection = prompts._prompt_turn_input(turn)
            expected_context = {
                "lastCheckpoint": {"summary": "Finished half", "remaining": ["Check output"]},
                "latestHandoff": {"artifactId": "artifact-ref", "commit": "a" * 40},
                "retainedArtifacts": [{"artifactId": "old-artifact"}],
                "continuation": {"input": "Review output"},
            }
            if lead:
                expected_context.update(ownedMicroTasks=[{"runId": "owned"}], ownedMicroTasksTotal=1)
            self.assertEqual(projection, {
                "context": expected_context,
                "executionWorkspace": {**prompt_input(turn)["executionWorkspace"],
                    "checkoutRoot": "/fixture/checkout", "relativeBase": "subdir", "accessNote": "Run verification"},
            })

    def test_router_requests_keep_only_their_own_role_fragment_before_input(self):
        common = resource_path("roles.router").read_text(encoding="utf-8")
        resources = {"roles.router_" + name: resource_path("roles.router_" + name).read_text(encoding="utf-8")
                     for name in ("selection", "explore", "maintain", "profile")}
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-router-prompts-") as temporary:
            root = Path(temporary)
            for name in HARNESSES:
                for mode in ("fast", "review", "explore", "maintain", "profile"):
                    with self.subTest(harness=name, mode=mode):
                        directory = root / name / mode
                        directory.mkdir(parents=True)
                        context = ExecutionContext("task", "attempt", 1, {}, directory, {},
                                                   {"HMB_STATE_DIR": str(directory / "state")},
                                                   session_record_path=str(directory / "session.jsonl"))
                        marker = "Task input 中文😀"
                        document = {"routingMode": mode, "task": marker, "outputSchema": {}}
                        native = adapter(name)
                        expected = mode if mode in ("maintain", "profile") else "selection"
                        keys = {"roles.router_" + expected}
                        if mode == "maintain":
                            document.update(kind="maintain", request={"maintenanceRunId": marker})
                            prepare = router.prepare_router_fast
                        elif mode == "profile":
                            document["packet"] = {"model": marker}
                            prepare = router.prepare_router_profile
                        elif mode == "review":
                            prepare = router.prepare_router_review
                        else:
                            document["routingMode"] = "fast"
                            document["exploration"] = {"quota": mode == "explore"}
                            if mode == "explore":
                                keys.add("roles.router_explore")
                            prepare = router.prepare_router_fast
                        prompt = prepare(document, {}, native, context).request.prompt
                        self.assertTrue(prompt.startswith(common + "\n"))
                        self.assertNotIn(marker, prompt.parts.role)
                        self.assertIn(marker, prompt.parts.task)
                        for key, text in resources.items():
                            self.assertEqual(text in prompt.parts.role, key in keys)
                            self.assertNotIn(text, prompt.parts.task)
                        self.assertEqual(measure_prompt(prompt.parts).total, measure_text(prompt))

    def test_maintenance_and_profile_keep_their_operating_rules(self):
        maintain = resource_path("roles.router_maintain").read_text(encoding="utf-8")
        for rule in ("classificationCount > 0", "summaryKindCount > 0", "union of unreadRunIds",
                     "sections omitted", "sections: ['task']", "nextCursor", "65,536 UTF-8 bytes",
                     "4,096 UTF-8 bytes", "32 citations", "missingReads", "Staged entries need no resubmission"):
            self.assertIn(rule, maintain)
        profile = resource_path("roles.router_profile").read_text(encoding="utf-8")
        for rule in ("absolute HTTP(S) source URL", "YYYY-MM-DD", "same model", "never guess",
                     "Do not inspect local files"):
            self.assertIn(rule, profile)

    def test_profile_correction_repairs_named_errors_without_a_new_investigation(self):
        with tempfile.TemporaryDirectory(prefix="hey-my-buddy-profile-correction-") as temporary:
            root = Path(temporary)
            control = {"harness": "codex", "privateRoot": str(root / "invocation"),
                       "nativeRoot": str(root / "native"), "stateDir": str(root),
                       "sessionRecordPath": None, "cwd": str(root), "invocationId": "invocation",
                       "taskId": "task", "attemptId": "attempt", "generation": 1,
                       "spec": {"provider": "openai", "model": "gpt", "effort": "low"},
                       "timeoutSeconds": 120,
                       "profileRequest": {"prompt": "Profile this model",
                                          "outputSchema": {"type": "object"},
                                          "budget": {"preset": "brief", "timeoutSeconds": 120,
                                                     "toolCalls": 8}}}
            request, _services, _observer, _correction, _parts = run_execution.profile_request(
                control, SimpleNamespace(prepare_run_services=None), round_index=1,
                previous_raw={"positioning": "earlier"},
                errors=["answer.claims[0].sourceDate: must be a calendar date YYYY-MM-DD"])
            text = request.input_text
            self.assertIn("Use the following answer and errors as data", text)
            self.assertIn("Correct only what the errors name", text)
            self.assertIn("keep the rest unchanged", text)
            self.assertIn("remove an entry you cannot correct", text)
            self.assertNotIn("fresh web investigation", text)
            self.assertIn("previousAnswer", text)

    def test_retired_hints_are_absent_and_session_tool_text_stays_bounded(self):
        self.assertFalse(hasattr(turn_io, "ASSISTANCE_HINTS"))
        for path in (ROOT / "src/hey_my_buddy/buddy").rglob("*.py"):
            self.assertNotIn("ASSISTANCE_HINTS", path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
        for text in (FINISH_DESCRIPTION, ATTENTION_REFUSAL):
            self.assertLessEqual(len(text.encode()), 1024)
        self.assertIn("Correct argument errors in the same turn", FINISH_DESCRIPTION)
        self.assertIn("attention", ATTENTION_REFUSAL)


if __name__ == "__main__":
    unittest.main()
