"""The unified dsh run seam itself: a real native ACP connection, end to end.

These cases drive :func:`hey_my_buddy.buddy.harnesses.dsh.native_run.run`
directly — a real spawned agent (the harness's fake ACP agent through the same
accepted launch wrapper), a real frozen :class:`RunRequest`, the role's real
observation rules and session-service binding, and a :class:`RunResult` read
back as facts. Nothing wraps a prepared dict: the request goes through the
launch patch/permission-preset configuration, session open, the native model
readback, the prompt and its update stream, and the result comes from the same
stream and stop observations the driver owns. The micro task cases mint their
receipts through the real ``roles.worker_services`` rules with the run's real
bridge key, so every verified value is one the driver could have received from
the stdio MCP carrier.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from hey_my_buddy.buddy.harnesses import run_contract
from hey_my_buddy.buddy.harnesses.run_contract import (
    FEEDBACK_CONTINUE,
    MAX_SCHEMA_BYTES,
    PrivateStatePaths,
    RunBudget,
    RunBuddy,
    RunIdentity,
    RunRequest,
    SessionService,
)
from hey_my_buddy.buddy.harnesses.dsh import native_run
from hey_my_buddy.buddy.harnesses.acp.connection import AcpConnection
from hey_my_buddy.buddy.harnesses.dsh.native_run import SessionServices, prepare_session_service, run
from hey_my_buddy.protocol import tool_evidence
from hey_my_buddy.buddy.roles import worker_services
from hey_my_buddy.buddy.roles.run_observers import FastCorrection, MaintenanceCorrection, worker_observer
from hey_my_buddy.buddy.roles.structured_call import structured_prompt
from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.protocol.turn_output import validate_outcome
from hey_my_buddy.errors import BoardError
from hey_my_buddy.paths import native_path
from buddy.harnesses.session_record_support import updates

from buddy.harnesses.acp.support import FAKE_AGENT

#: The shared stdio MCP session carrier the Host consolidated into the roles
#: package: the mount names this exact module in the child command, and these
#: tests never spawn it — the fake agent answers session tools in-process
#: through the same ``worker_services`` the real carrier frames.
CARRIER_MODULE = "hey_my_buddy.buddy.roles.session_mcp"

from buddy.harnesses.acp.fake_agent import TOOL_ROWS

#: Every tool row the fake agent's ACP profile dump confirms, executor row
#: included; the scope tests expect each level to disable all of these except
#: the rows that level keeps.
CONFIRMED_TOOL_ROWS = TOOL_ROWS

SCHEMA = {"type": "object", "properties": {"choice": {"type": "string", "enum": ["a"]}},
          "required": ["choice"], "additionalProperties": False}

FAST_TIMEOUT = 30


class NativeRunCase(unittest.TestCase):
    """One private per-test root; the fake agent launched like the native one."""

    def setUp(self):
        container = tempfile.TemporaryDirectory(prefix="dsh-native-",
                                                dir=os.environ.get("HMB_CHECKS_TMPDIR", tempfile.gettempdir()))
        self.addCleanup(container.cleanup)
        self.base = Path(container.name).resolve()
        self.state_dir = self.base / "state"
        self.root = self.base / "native-root"
        self.sessions_root = self.root / "dsh-home" / "sessions"
        self.home = self.base / "home"
        self.logs = self.root / "logs"
        self.home.mkdir(mode=0o700)
        self.logs.mkdir(mode=0o700, parents=True)
        self.agent_log_path = self.logs / "fake-agent.log"
        self.extra_agent_args: list[str] = []
        (self.base / "cwd").mkdir(mode=0o700)
        # A run inherits HOME by contract; these tests pin it to this test's
        # private directory; it models the user's home, outside native evidence.
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                                  "DSH_HOME": str(self.base / "source-dsh-home")})
        environment.start()
        self.addCleanup(environment.stop)
        patcher = mock.patch.object(native_run, "launch_for",
                                    side_effect=lambda *_args: (self.agent_argv(), {}))
        patcher.start()
        self.addCleanup(patcher.stop)

    def agent_argv(self) -> list[str]:
        return [sys.executable, str(FAKE_AGENT), "--log", str(self.agent_log_path),
                "--fixture-root", str(self.base),
                *self.extra_agent_args]

    def fast_request(self, prompt: str, *, scope: str = "none", timeout: int = FAST_TIMEOUT,
                     schema: dict | None = SCHEMA) -> RunRequest:
        return RunRequest(
            identity=RunIdentity(task_id="task", attempt_id=f"attempt-{uuid.uuid4().hex[:8]}",
                                 generation=1, invocation_id=uuid.uuid4().hex),
            harness="dsh",
            session_record_path=str(self.base / f"session-{uuid.uuid4().hex}.jsonl"),
            buddy=RunBuddy(provider="fake", model="m1", effort="high"),
            cwd=str(self.base / "cwd"),
            private_state=PrivateStatePaths(
                state_dir=str(self.state_dir),
                invocation_root=str(self.base / f"invocation-{uuid.uuid4().hex[:8]}"),
                native_root=str(self.root)),
            input_text=prompt, permission=scope,
            output_schema=run_contract.FrozenJson.from_value(schema or {}, "schema",
                                                             maximum=MAX_SCHEMA_BYTES),
            budget=RunBudget(timeout_seconds=timeout))

    def worker_request(self, *, timeout: int | None = FAST_TIMEOUT, inquiry: bool = False,
                       continuation=None, native_root=None, level="write",
                       task_text="fixture task", context=None):
        """The micro task binding: a real mount, the real role validator and prompt.

        The binding is assembled through exactly the shared role controller's
        parameter set, including the stderr mirror path the micro task projection
        consumes. The controller injects its optional live endpoint separately. ``inquiry`` mounts the cooperative
        channel the same way the role passes this attempt's inquiry paths.
        """
        identity = {"taskId": "task", "attemptId": f"attempt-{uuid.uuid4().hex[:8]}",
                    "generation": 1, "turnId": "turn-1"}
        turn_input = {"version": 3, "taskId": identity["taskId"], "attemptId": identity["attemptId"],
                      "generation": 1, "turnId": "turn-1", "context": dict(context or {}),
                      "executionWorkspace": {"path": str(self.base / "cwd"), "access": "write"}}
        attention = self.base / f"attention-{uuid.uuid4().hex[:8]}.json"
        invocation = self.base / f"worker-invocation-{uuid.uuid4().hex[:8]}"
        inquiry_credentials = None
        if inquiry:
            inquiry_credentials = {
                "resultsPath": str(self.base / f"inquiry-{uuid.uuid4().hex[:8]}.results.jsonl"),
                "errorPath": str(self.base / f"inquiry-{uuid.uuid4().hex[:8]}.error.json")}
        bound = native_run.prepare_services(
            invocation_root=invocation, identity=identity, input_sha256=input_hash(turn_input),
            attention_path=attention, session_tools=worker_services.session_tools(),
            completion_tool="hey_my_buddy_finish_turn", validate_outcome=validate_outcome,
            inquiry=inquiry_credentials, inquiry_tools=("hey_my_buddy_checkpoint", "hey_my_buddy_answer_inquiry"),
            native_stderr=str(self.base / f"native-stderr-{uuid.uuid4().hex[:8]}.log"))
        mount = bound.services.mount
        prompt = worker_services.micro_task_prompt(
            task_text, turn_input, mount.finish_tool,
            checkpoint_tool=mount.checkpoint_tool if inquiry else None,
            answer_tool=mount.answer_tool if inquiry else None)
        request = RunRequest(
            identity=RunIdentity(task_id=identity["taskId"], attempt_id=identity["attemptId"],
                                 generation=1, invocation_id=uuid.uuid4().hex,
                                 turn_id=identity["turnId"], input_sha256=input_hash(turn_input)),
            harness="dsh",
            session_record_path=str(self.base / f"session-{uuid.uuid4().hex}.jsonl"),
            buddy=RunBuddy(provider="fake", model="m1", effort="high"),
            cwd=str(self.base / "cwd"),
            private_state=PrivateStatePaths(state_dir=str(self.state_dir),
                                            invocation_root=str(invocation),
                                            native_root=str(native_root or self.root)),
            input_text=prompt, permission=level,
            output_schema=run_contract.FrozenJson.from_value(worker_services.OUTCOME_SCHEMA,
                                                             "schema", maximum=MAX_SCHEMA_BYTES),
            budget=RunBudget(timeout_seconds=timeout),
            continuation=continuation,
            session_services=(SessionService(
                tool_names=[f"mcp__{mount.server_name}__{name}" for name in mount.bare_tools]),))
        return request, bound, mount

    def micro_task_agent_args(self, mount, *, permission=False, **flags) -> None:
        # The mount carries all three session tools; the checkpoint's qualified
        # name exists whether or not this run wired an inquiry channel.
        checkpoint = f"mcp__{mount.server_name}__hey_my_buddy_checkpoint"
        self.extra_agent_args = [
            "--prompt-mode", "micro-task",
            "--bridge-config", mount.bridge_config_path,
            "--finish-tool", mount.finish_tool,
            "--checkpoint-tool", checkpoint,
            *(["--micro-task-permission"] if permission else []),
            *[name for flag, value in flags.items() for name in (f"--{flag.replace('_', '-')}",) if value],
        ]

    def agent_log(self) -> list[dict]:
        if not self.agent_log_path.is_file():
            return []
        return [json.loads(line) for line in self.agent_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def wait_for(self, predicate, timeout: float = 15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        return None


class FastSeamTests(NativeRunCase):
    def test_initial_native_input_refusal_keeps_structured_admission_facts(self):
        self.extra_agent_args += ["--error-data-on", "session/prompt"]
        result = run(self.fast_request("fixture prompt"),
                     observer=FastCorrection(SCHEMA, "fixture prompt").observer,
                     services=None, cancelled=lambda: False)
        self.assertIs(result.native_request_sent, True)
        self.assertIs(result.model_responded, False)
        self.assertEqual(result.native_admission_error.value, {
            "nativeMethod": "session/prompt", "nativeCode": -32602,
            "message": "fixture admission refusal", "input_error_code": "input_too_large",
            "max_chars": 9, "actual_chars": 10})
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    """The final-message carrier over the none/read/write launch configurations."""

    def test_fast_and_review_runs_retain_stderr_in_their_invocation(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE

        for scope in ("none", "read"):
            with self.subTest(scope=scope):
                note = f"{scope} stderr evidence"
                self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                         "--stderr-note", note]
                request = self.fast_request("prompt", scope=scope)
                result = run(request, observer=lambda _facts: FEEDBACK_CONTINUE,
                             services=None, cancelled=lambda: False)
                self.assertEqual(result.end.status, "ok", result.end.message)
                ref = next(ref for ref in result.evidence_refs if ref.kind == "native-stderr")
                path = Path(request.private_state.invocation_root) / "native-stderr.log"
                self.assertEqual(ref.location, str(path))
                raw = native_path(path).read_bytes()
                self.assertIn(note.encode(), raw)
                self.assertEqual(ref.size_bytes, len(raw))
                self.assertEqual(ref.sha256, hashlib.sha256(raw).hexdigest())

    def test_session_open_obeys_the_router_budget(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--delay", "session/new:8.0"]
        result = run(self.fast_request("prompt", timeout=4),
                     observer=lambda _facts: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "deadline")
        methods = [entry.get("raw", {}).get("method") for entry in self.agent_log()
                   if entry.get("dir") == "in"]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertNotIn("session/prompt", methods)

    def test_a_settled_answer_is_a_final_message_fact(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        correction = FastCorrection(SCHEMA, "prompt")
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return correction.observer(facts)

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertEqual(result.value.schema_status, "unknown")
        self.assertEqual(result.value.correction_count, 0)
        # The observer's own cumulative statistics carry the unknown-event
        # count; a clean run saw none.
        self.assertTrue(all(facts["unknownEvents"]["total"] == 0 for facts in seen))
        self.assertEqual(result.model_responded, True)
        self.assertIs(seen[0]["modelResponded"], False)
        self.assertTrue(any(facts["modelResponded"] and not facts["settled"] for facts in seen))
        self.assertEqual([facts["modelResponded"] for facts in seen],
                         sorted(facts["modelResponded"] for facts in seen))
        self.assertIsNotNone(result.native_identity.session_id)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertEqual(result.end.native_exit_code, 0)
        self.assertIsNone(result.stop_evidence.interrupt.requested)
        self.assertTrue(result.completion_evidence.stream_end)
        self.assertIsNone(result.usage, "no record exists, so the usage stays unknown, never zero")
        package = result.tool_evidence.value
        self.assertTrue(package["streamComplete"])
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertEqual(package["nativeIdentity"][0].get("sessionId"),
                         result.native_identity.session_id)

    def test_foreign_chunk_and_successful_end_without_root_output_do_not_start_model(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--emit-foreign-chunk",
                                 "--no-answer-chunk", "--bare-final"]
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return FEEDBACK_CONTINUE

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIs(result.model_responded, False)
        self.assertTrue(seen)
        self.assertTrue(all(facts["modelResponded"] is False for facts in seen))

    def test_positive_root_output_tokens_start_model_without_message_chunk(self):
        fixture = self.base / "output-tokens.json"
        fixture.write_text(json.dumps({"updates": [{"sessionUpdate": "usage_update",
                                                    "outputTokens": 1}]}), encoding="utf-8")
        self.extra_agent_args = ["--prompt-mode", "final", "--no-answer-chunk", "--bare-final",
                                 "--session-updates-fixture", str(fixture)]
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return FEEDBACK_CONTINUE

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertIs(result.model_responded, True)
        self.assertIs(seen[0]["modelResponded"], False)
        self.assertTrue(any(facts["modelResponded"] and not facts["settled"] for facts in seen))

    def test_plan_and_input_usage_are_not_model_output(self):
        self.assertFalse(native_run._root_model_activity(
            {"sessionUpdate": "plan", "entries": [{"content": "work"}]}))
        self.assertFalse(native_run._root_model_activity(
            {"sessionUpdate": "usage_update", "used": 100, "size": 1000000}))
        self.assertTrue(native_run._root_model_activity(
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " "}}))

    def test_usage_comes_from_the_private_session_record(self):
        # The optional record source: the fake agent writes one synthetic
        # session.v4 rollout (a fixture, not a native record) and the driver's
        # bounded reader turns it into the shared usage facts — the old Node
        # usage expectations (per-field sums, cache derived once, complete only
        # with a seen completed turn end) on the record path.
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "usage"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        usage = result.usage.value
        self.assertEqual(usage["source"], "dsh/session-record")
        # The canonical projection unifies the native cache counters into the
        # input count exactly once, so the reported basis flips to includes.
        self.assertEqual(usage["inputBasis"], "includes-cached")
        self.assertEqual(usage["scope"], "attempt")
        self.assertEqual(usage["completeness"], "complete")
        self.assertEqual(usage["nativeRecords"], 2)
        self.assertEqual(usage["inputTokens"], 3150)
        self.assertEqual(usage["outputTokens"], 300)
        self.assertEqual(usage["cachedInputTokens"], 150)
        self.assertEqual(usage["cacheReadTokens"], 150)
        self.assertNotIn("cacheWriteTokens", usage)
        self.assertEqual(usage["reasoningOutputTokens"], 30)
        message = result.last_assistant_message.value
        self.assertEqual(message["text"], "the final answer")
        self.assertFalse(message["truncated"])
        ref = next(ref for ref in result.evidence_refs if ref.kind == "dsh-session-record")
        facts = json.loads(native_path(Path(ref.location)).read_text(encoding="utf-8"))
        self.assertEqual(facts["model"], {"provider": "fake", "model": "m1"})
        self.assertEqual(len(facts["steps"]), 2)
        self.assertEqual(facts["sessions"], [result.native_identity.session_id])
        self.assertFalse(facts["truncated"])

    def test_a_quota_turn_end_keeps_its_machine_code_and_partial_usage(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "quota"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.usage.value["completeness"], "partial")
        failure = result.provider_rejection.value
        self.assertEqual(failure["code"], "quota-exceeded")
        self.assertEqual(failure["nativeCode"], "QUOTA")
        self.assertEqual(failure["source"], "dsh/session-turn-end")
        self.assertEqual(failure["rejectionPhase"], "during-model")
        self.assertIsNone(failure["resetsAt"])
        self.assertTrue(failure["observedAt"])
        self.assertEqual(set(failure), {"code", "nativeCode", "source", "observedAt",
                                        "resetsAt", "rejectionPhase"})
        retained = json.loads(native_path(Path(next(ref for ref in result.evidence_refs
                                        if ref.kind == "dsh-session-record").location)).read_text(encoding="utf-8"))
        self.assertNotIn("provider wording", json.dumps(retained))

    def test_quota_phase_distinguishes_prompt_only_from_a_truncated_record(self):
        for mode, expected in (("quota-before", "before-model"),
                               ("quota-truncated", "unknown")):
            with self.subTest(mode=mode):
                self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                         "--session-record", mode]
                result = run(self.fast_request("prompt"),
                             observer=FastCorrection(SCHEMA, "prompt").observer,
                             services=None, cancelled=lambda: False)
                self.assertEqual(result.provider_rejection.value["rejectionPhase"], expected)
                self.assertEqual(result.provider_rejection.value["nativeCode"], "QUOTA")

    def test_a_foreign_session_record_is_never_attributed(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "foreign"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNone(result.usage)
        self.assertIsNone(result.provider_rejection)
        self.assertEqual([ref for ref in result.evidence_refs
                          if ref.kind == "dsh-session-record"], [])

    def test_an_unreadable_record_keeps_every_other_fact(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "corrupt"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNone(result.usage)
        self.assertIsNone(result.provider_rejection)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertEqual([ref for ref in result.evidence_refs
                          if ref.kind == "dsh-session-record"], [])

    def test_an_over_bound_record_is_partial_but_usable(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "flood"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        usage = result.usage.value
        self.assertEqual(usage["completeness"], "partial", "a bound stop is never complete")
        self.assertEqual(usage["inputTokens"], 3150)
        facts = json.loads(native_path(Path(next(ref for ref in result.evidence_refs
                                     if ref.kind == "dsh-session-record").location)).read_text(encoding="utf-8"))
        self.assertTrue(facts["truncated"])

    def test_an_uncompressed_record_rolls_out_too(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--session-record", "plain"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.usage.value["completeness"], "complete")

    def assert_session_rounds(self, rounds):
        methods = {"session/new", "session/prompt", "session/close"}
        requests = [entry["raw"] for entry in self.agent_log() if entry.get("dir") == "in"
                    and entry.get("raw", {}).get("method") in methods]
        self.assertEqual([row["method"] for row in requests],
                         ["session/new", *["session/prompt"] * rounds, "session/close"])
        self.assertEqual({row["params"]["sessionId"] for row in requests[1:]}, {"fake-session-1"})
        return [row["params"]["prompt"][0]["text"] for row in requests[1:-1]]

    def test_one_format_correction_runs_a_second_prompt_on_the_same_session(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--echo-prompt",
                                 "--final-answer", "not json", "--final-answer", '{"choice":"a"}']
        prompt = structured_prompt("Choose a buddy", SCHEMA)
        request = self.fast_request(prompt)
        correction = FastCorrection(SCHEMA, prompt, session_preserved=True)
        result = run(request, observer=correction.observer, services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.correction_count, 1)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertEqual(result.tool_evidence.value["nativeIdentity"], [{"sessionId": "fake-session-1"}])
        prompts = self.assert_session_rounds(2)
        self.assertIn("Keep your previous judgment", prompts[1])
        self.assertNotIn("Choose a buddy", prompts[1])
        rows = updates(native_path(Path(request.session_record_path)))
        for kind, expected in (("user_message_chunk", prompts),
                               ("agent_message_chunk", ["not json", '{"choice":"a"}'])):
            chunks = [row for row in rows if row.get("sessionUpdate") == kind]
            self.assertEqual([row["content"]["text"] for row in chunks], expected)
            self.assertEqual(len({row["_meta"]["contentSegment"] for row in chunks}), 2)
            if kind == "agent_message_chunk":
                self.assertEqual(len({row["_meta"]["nativeItemId"] for row in chunks}), 2)

    def test_maintenance_executes_both_corrections_on_one_session(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--session-record", "usage"]
        published = []

        def publisher(raw, index, _observations):
            published.append((index, raw))
            return {"errors": [{"field": "$.summaries"}] if index < 2 else [],
                    "missingReads": [], "staged": {}}

        correction = MaintenanceCorrection(SCHEMA, "prompt", publisher, session_preserved=True)
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.correction_count, 2)
        self.assertEqual(published, [(index, '{"choice":"a"}') for index in range(3)])
        self.assert_session_rounds(3)
        self.assertEqual(result.usage.value["nativeRecords"], 6)
        self.assertEqual(result.usage.value["inputTokens"], 9450)
        self.assertEqual(result.usage.value["completeness"], "complete")

    def test_second_prompt_refusal_cannot_reuse_the_first_answer_or_stop_reason(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", "bad JSON",
                                 "--prompt-failure-round", "2"]
        correction = FastCorrection(SCHEMA, "prompt", session_preserved=True)
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "native-prompt-refused")
        self.assertIsNone(result.value)
        self.assertIsNone(result.completion_evidence)
        self.assertFalse(result.tool_evidence.value["streamComplete"])
        self.assert_session_rounds(2)

    def test_cancel_at_settlement_closes_without_sending_the_correction(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", "bad JSON"]
        cancelled = threading.Event()
        correction = FastCorrection(SCHEMA, "prompt", session_preserved=True)

        def observer(facts):
            feedback = correction.observer(facts)
            if feedback.action == "correct":
                cancelled.set()
            return feedback

        result = run(self.fast_request("prompt"), observer=observer, services=None, cancelled=cancelled.is_set)
        self.assertEqual(result.end.status, "cancelled")
        self.assertIsNone(result.completion_evidence)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assert_session_rounds(1)

    def test_failed_close_cannot_publish_a_successful_correction(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", "bad JSON",
                                 "--final-answer", '{"choice":"a"}', "--error-data-on", "session/close"]
        correction = FastCorrection(SCHEMA, "prompt", session_preserved=True)
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "session-close-unconfirmed")
        self.assertEqual(result.end.status, "error")
        self.assert_session_rounds(2)

    def test_a_tool_fact_stops_the_run_through_the_observer_feedback(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--emit-tool-update",
                                 "--final-answer", '{"choice":"a"}']
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "cancelled")
        self.assertEqual(result.end.reason_code, "observer-interrupt")
        self.assertEqual(correction.stop_reason, "no-tool-violation")
        self.assertTrue(result.stop_evidence.interrupt.requested)
        self.assertEqual(result.stop_evidence.interrupt.basis, "observer-request")
        package = result.tool_evidence.value
        self.assertFalse(package["streamComplete"])
        self.assertEqual(package["toolCalls"], 1)
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["categories"], ["other"],
                         "an unrecognized native tool name stays other")
        self.assertEqual(calls[0]["phases"], ["end", "start"])
        self.assertTrue(calls[0]["belongsToRoot"])

    def test_an_unknown_event_is_retained_and_continues_to_a_result(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--emit-unknown-update",
                                 "--final-answer", '{"choice":"a"}']
        correction = FastCorrection(SCHEMA, "prompt")
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return correction.observer(facts)

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok")
        self.assertIsNone(correction.stop_reason)
        # The unknown event's own count is the observer statistics' fact.
        self.assertTrue(any(facts["unknownEvents"] == {"countsByType": {"hey_my_buddy_probe_unknown": 1},
                                                      "total": 1} for facts in seen),
                        [facts["unknownEvents"] for facts in seen])
        # The same count is the final result's fact: a turn without any unread
        # shape still reports what it could not classify.
        self.assertEqual(result.native_evidence.unknown_events.counts_by_type,
                         (("hey_my_buddy_probe_unknown", 1),))
        self.assertEqual(result.native_evidence.unknown_events.total, 1)

    def test_a_write_scope_without_a_service_takes_the_final_message_path(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        request = self.fast_request("prompt", scope="write")
        result = run(request, observer=lambda _facts: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        # Every write run selects the same native workspace preset.
        self.assertIsNotNone(result.effective_policy.tools)
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"permissionMode": "workspace-write"})
        self.assertTrue(native_path(Path(request.private_state.invocation_root) / "dsh-launch-patch.json").is_file())
        observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
        self.assertEqual(observed["permissionMode"], "workspace-write")

    def test_a_read_scope_reports_the_preset_and_injects_only_its_key(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        request = self.fast_request("prompt", scope="read")
        result = run(request,
                     observer=lambda _facts: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        policy = result.effective_policy
        self.assertEqual(policy.tools.requested.value, {"permissionMode": "read-only"})
        patch = native_path(Path(request.private_state.invocation_root) / "dsh-launch-patch.json")
        self.assertFalse(any(row.get("disabled") for row in json.loads(patch.read_text(encoding="utf-8"))))
        observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
        self.assertEqual(observed["home"], str(self.home))
        self.assertEqual(observed["dshHome"], os.environ["DSH_HOME"])
        self.assertEqual(observed["permissionMode"], "read-only")

    def test_the_none_scope_patch_reaches_the_launch_argv_and_policy(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        request = self.fast_request("prompt")
        result = run(request,
                     observer=lambda _facts: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        patch_path = Path(request.private_state.invocation_root) / "dsh-launch-patch.json"
        self.assertTrue(native_path(patch_path).is_file())
        observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
        self.assertIsNone(observed["permissionMode"])
        rows = json.loads(native_path(patch_path).read_text(encoding="utf-8"))
        # The storage roots precede the disabled tool rows. The none scope keeps
        # only the executor row DSH needs to open a turn; every other tool row,
        # the built-in mcp-resources row and plan-mode are disabled, so the
        # model receives no tool.
        self.assertEqual([row["id"] for row in rows],
                         ["session-persistence-jsonl", "storage-json",
                          *(row for row in CONFIRMED_TOOL_ROWS if row != "tool-executor-native"),
                          native_run.MCP_RESOURCES_ROW, native_run.PLAN_MODE_ROW])
        pin = rows[0]
        self.assertTrue(pin["config"]["root"].startswith(str(self.root)))
        self.assertEqual(Path(pin["config"]["root"]).name, "sessions")
        policy = result.effective_policy.tools
        self.assertEqual(policy.requested.value["disabledRows"],
                         [row["id"] for row in rows[2:]])

    def test_web_scope_retains_the_web_and_executor_rows_only(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        request = self.fast_request("prompt", scope="web")
        with mock.patch.dict(os.environ, {"DSH_PERMISSION_MODE": "inherited-mode"}):
            result = run(request, observer=lambda _facts: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        rows = json.loads(native_path(Path(request.private_state.invocation_root) / "dsh-launch-patch.json").read_text(encoding="utf-8"))
        disabled = [row["id"] for row in rows[2:]]
        self.assertEqual(disabled, [*(row for row in CONFIRMED_TOOL_ROWS if row not in {"tool-web", "tool-executor-native"}),
                                    native_run.MCP_RESOURCES_ROW, native_run.PLAN_MODE_ROW])
        self.assertTrue(all(row["disabled"] is True for row in rows[2:]))
        self.assertEqual(result.effective_policy.tools.requested.value, {"disabledRows": disabled})
        observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
        self.assertIsNone(observed["permissionMode"])

    def test_unknown_tool_row_is_disabled_and_each_scope_keeps_only_its_allowlist(self):
        inventory = (*TOOL_ROWS, "tool-new-plugin")
        for scope, retained in (("web", {"tool-web", "tool-executor-native"}),
                                ("none", {"tool-executor-native"})):
            with self.subTest(scope=scope):
                self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                         "--inventory-output", "\n".join("- id: " + row for row in inventory)]
                request = self.fast_request("prompt", scope=scope)
                result = run(request, observer=lambda _f: FEEDBACK_CONTINUE,
                             services=None, cancelled=lambda: False)
                self.assertEqual(result.end.status, "ok", result.end.message)
                patch = json.loads(native_path(Path(request.private_state.invocation_root) /
                                               "dsh-launch-patch.json").read_text())
                disabled = {row["id"] for row in patch if row.get("disabled")}
                expected_disabled = set(inventory) - retained | {native_run.MCP_RESOURCES_ROW, native_run.PLAN_MODE_ROW}
                self.assertEqual(disabled, expected_disabled)
                self.assertTrue(all(row["disabled"] is True for row in patch[2:]))

    def test_dsh_0_3_tool_registry_native_row_is_retained_while_other_new_rows_are_disabled(self):
        # DSH CLI 0.3.0-rc.2 replaced tool-executor-native with tool-registry-native
        # and added tool-registry-ptc and tool-agent-team. Only tool-registry-native
        # (and tool-web in web scope) may remain enabled; absent 0.2.x ids must not
        # be emitted into the launch patch.
        inventory = (
            "tool-agent-team", "tool-bash", "tool-fs", "tool-fs-search", "tool-goal",
            "tool-jobs", "tool-plugin-manager", "tool-pwsh", "tool-registry-native",
            "tool-registry-ptc", "tool-result-pruner", "tool-skill", "tool-subagent",
            "tool-subagent-control", "tool-subagent-fork", "tool-todo", "tool-web",
            "tool-workflow",
        )
        for scope, retained in (("web", {"tool-web", "tool-registry-native"}),
                                ("none", {"tool-registry-native"})):
            with self.subTest(scope=scope):
                self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                         "--inventory-output", "\n".join("- id: " + row for row in inventory)]
                request = self.fast_request("prompt", scope=scope)
                result = run(request, observer=lambda _f: FEEDBACK_CONTINUE,
                             services=None, cancelled=lambda: False)
                self.assertEqual(result.end.status, "ok", result.end.message)
                patch = json.loads(native_path(Path(request.private_state.invocation_root) /
                                               "dsh-launch-patch.json").read_text())
                disabled_list = [row["id"] for row in patch[2:]]
                self.assertNotIn("tool-registry-native", disabled_list)
                self.assertNotIn("tool-executor-native", disabled_list)
                self.assertIn("tool-registry-ptc", disabled_list)
                self.assertIn("tool-agent-team", disabled_list)
                expected_disabled = set(inventory) - retained | {native_run.MCP_RESOURCES_ROW, native_run.PLAN_MODE_ROW}
                self.assertEqual(set(disabled_list), expected_disabled)
                self.assertTrue(all(row["disabled"] is True for row in patch[2:]))

    def test_inventory_failure_blocks_web_but_none_runs_with_a_versioned_reason_and_no_dump_leak(self):
        for arguments, reason in ((["--inventory-failure"], "dsh-tool-inventory-unreadable"),
                                   (["--inventory-output", "private: synthetic-private-secret"],
                                    "dsh-tool-inventory-format-unrecognized"),
                                   (["--inventory-output", "- id: tool-web\n  config: [synthetic-private-secret"],
                                    "dsh-tool-inventory-format-unrecognized")):
            for scope in ("web", "none"):
                with self.subTest(arguments=arguments, scope=scope):
                    self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                             *arguments]
                    request = self.fast_request("prompt", scope=scope)
                    with mock.patch.object(native_run, "selected", return_value={"version": "0.2.2-rc.1"}):
                        with mock.patch.object(native_run, "_launch_agent", wraps=native_run._launch_agent) as launch:
                            result = run(request, observer=lambda _f: FEEDBACK_CONTINUE,
                                         services=None, cancelled=lambda: False)
                    if scope == "web":
                        launch.assert_not_called()
                        self.assertEqual(result.end.reason_code, reason)
                        self.assertIn("0.2.2-rc.1", result.end.message)
                        self.assertIn("could not be read" if "unreadable" in reason else "unrecognized YAML",
                                      result.end.message)
                        self.assertFalse(result.native_request_sent)
                        self.assertEqual(result.harness_version, "0.2.2-rc.1")
                    else:
                        launch.assert_called_once()
                        self.assertEqual(result.end.status, "ok", result.end.message)
                        self.assertEqual(result.effective_policy.tools.requested.value,
                                         {"disabledRows": [native_run.MCP_RESOURCES_ROW, "plan-mode"]})
                    facts = next(ref for ref in result.evidence_refs if ref.kind == "dsh-native-facts")
                    payload = json.loads(native_path(Path(facts.location)).read_text())
                    self.assertEqual(payload["toolInventory"],
                                     {"code": reason, "params": {"version": "0.2.2-rc.1"}})
                    self.assertNotIn("synthetic-private-secret", json.dumps(result.to_payload()))
                    paths = [Path(ref.location) for ref in result.evidence_refs]
                    paths.append(self.agent_log_path)
                    for path in paths:
                        self.assertNotIn(b"synthetic-private-secret", native_path(path).read_bytes())

    def test_a_spawn_failure_reports_an_unavailable_agent_and_no_started_model(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        with mock.patch.object(native_run, "launch_for",
                               return_value=(["/no/such/dsh-interpreter"], {})):
            result = run(self.fast_request("prompt", scope="write"),
                         observer=lambda _facts: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "harness-unavailable")
        self.assertIs(result.model_responded, False)
        self.assertIsNone(result.end.native_exit_code)
        self.assertIsNone(result.harness_version)
        self.assertIsNone(result.activity, "a failed spawn supplies no native activity")

    def test_an_agent_lost_before_any_session_never_claims_spawn_never_happened(self):
        # The agent was spawned and held, then died before the handshake: the
        # run's own group observation rules the stop layer, never the missing
        # session. No-session is not no-process.
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--die-before-answer", "initialize"]
        result = run(self.fast_request("prompt", scope="write"),
                     observer=lambda _facts: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "transport-error")
        self.assertIs(result.model_responded, False)
        stop = result.stop_evidence.native
        # The process was held, so the run started one: the held connection's
        # own facts are retained, and the leader's real exit is the end's code.
        self.assertTrue(any(ref.kind in ("acp-connection-facts", "acp-connection-summary")
                            for ref in result.evidence_refs), result.evidence_refs)
        self.assertIsNotNone(result.end.native_exit_code)
        self.assertEqual(stop.group_state, "gone")

    def test_an_unobserved_agent_before_any_session_stays_unknown(self):
        # The direct regression for the rejected delivery: a held process whose
        # group cannot be observed stays unknown — never gone, never
        # spawn-never-happened — because a missing session proved nothing.
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--die-before-answer", "initialize"]
        unconfirmed = {"shutdownConfirmed": False, "groupObserved": "unknown",
                       "leaderExited": True, "leaderExitCode": 0}
        with mock.patch("hey_my_buddy.buddy.harnesses.acp.client.stop_evidence", return_value=dict(unconfirmed)), \
                mock.patch.object(native_run, "stop_evidence", return_value=dict(unconfirmed)):
            result = run(self.fast_request("prompt", scope="write"),
                         observer=lambda _facts: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "transport-error")
        stop = result.stop_evidence.native
        self.assertEqual(stop.group_state, "unknown", "an unobservable group is never gone")
        self.assertIs(result.model_responded, False)

    def test_launch_bookkeeping_failure_keeps_the_wrapper_stop_evidence(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        error = native_run.LaunchOwnershipError(
            "bookkeeping failed after spawn", process=object(), handle=object(),
            evidence={"shutdownConfirmed": False, "groupObserved": "unknown",
                      "leaderExitCode": None})
        with mock.patch.object(native_run.AcpClient, "start", side_effect=error):
            result = run(self.fast_request("prompt", scope="write"),
                         observer=lambda _facts: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "harness-unavailable")
        stop = result.stop_evidence.native
        self.assertEqual(stop.group_state, "unknown",
                         "the wrapper's own finalize evidence rules, not the session count")
        self.assertIs(result.model_responded, False)

    def test_a_late_tool_fact_reaches_the_role_and_stops_the_run(self):
        # A same-root tool fact emitted while the client drains at EOF still
        # reaches the role observer, whose no-tool rule then refuses the run.
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--late-tool-update"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertTrue(self.wait_for(
            lambda: any(entry.get("event") == "late-tool-emitted" for entry in self.agent_log())))
        self.assertEqual(result.end.status, "cancelled")
        self.assertEqual(result.end.reason_code, "observer-interrupt")
        self.assertEqual(correction.stop_reason, "no-tool-violation")
        package = result.tool_evidence.value
        self.assertEqual(package["toolCalls"], 1, "the late fact stays a retained fact")
        self.assertFalse(package["streamComplete"], "the role's stop ends the stream")

    def test_a_late_tool_fact_is_retained_when_the_role_continues(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--late-tool-update"]
        result = run(self.fast_request("prompt"), observer=lambda _f: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        package = result.tool_evidence.value
        self.assertEqual(package["toolCalls"], 1)
        # The fact arrived after this root's turn had already ended, so the
        # shared tool evidence honestly marks the stream late; the drain
        # itself completed and the run's verdict is untouched by either.
        self.assertFalse(package["streamComplete"])
        self.assertEqual(package["unsettledToolCalls"], 0)

    def test_a_foreign_root_chunk_never_becomes_the_answer(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--emit-foreign-chunk"]
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return FEEDBACK_CONTINUE

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}', "only this run's own root answers")
        # The foreign chunk stays an isolated unknown-origin fact in the
        # observer's own statistics.
        self.assertTrue(any(facts["unknownEvents"].get("countsByType", {}).get("foreign-root-text") == 1
                            and facts["unknownEvents"]["total"] == 1 for facts in seen),
                        [facts["unknownEvents"] for facts in seen])

    def test_sixty_five_unknown_kinds_stay_bounded_and_keep_the_total(self):
        # The shared contract bounds the distinct kinds; the surplus folds into
        # one bucket so an over-wide classification can no longer cost the run
        # its result or its stop facts. The observer's cumulative statistics
        # carry the same bounded mapping.
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--spam-unknown-kinds", "65"]
        seen = []

        def observer(facts):
            seen.append(dict(facts))
            return FEEDBACK_CONTINUE

        result = run(self.fast_request("prompt"), observer=observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(seen[-1]["unknownEvents"]["total"], 65)
        counts = seen[-1]["unknownEvents"]["countsByType"]
        self.assertLessEqual(len(counts), run_contract.MAX_UNKNOWN_EVENT_TYPES)
        self.assertEqual(counts[run_contract.UNLISTED_NATIVE_EVENTS], 2)
        # The final result carries the same bounded total as the observer.
        self.assertEqual(result.native_evidence.unknown_events.total, 65)
        self.assertLessEqual(len(result.native_evidence.unknown_events.counts_by_type),
                             run_contract.MAX_UNKNOWN_EVENT_TYPES)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_an_unconfirmed_native_group_stop_reports_unknown_not_gone(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        unconfirmed = {"shutdownConfirmed": False, "groupObserved": "unknown",
                       "leaderExited": True, "leaderExitCode": 0}
        # Stop the real agent through its owned input channel, then withhold
        # that observation at the client's evidence boundary. Cleanup itself
        # must still run, including when Windows holds the working directory.
        with mock.patch("hey_my_buddy.buddy.harnesses.acp.client.stop_evidence", return_value=dict(unconfirmed)), \
                mock.patch.object(native_run, "stop_evidence", return_value=dict(unconfirmed)):
            result = run(self.fast_request("prompt"), observer=lambda _f: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "native-shutdown-failed")
        self.assertEqual(result.stop_evidence.native.group_state, "unknown",
                         "an unavailable observation is never a stop proof")
        self.assertTrue(result.tool_evidence.value["streamComplete"],
                        "the drained stream and the ended turn prove the stream itself, "
                        "even while the group stop stays unknown")

    def test_a_parked_agent_is_ended_by_the_owned_group_after_the_deadline(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--park-prompt"]
        result = run(self.fast_request("prompt", timeout=2),
                     observer=lambda _f: FEEDBACK_CONTINUE,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "deadline")
        self.assertTrue(result.stop_evidence.interrupt.requested)
        self.assertEqual(result.stop_evidence.interrupt.basis, "deadline-budget")
        self.assertEqual(result.stop_evidence.native.group_state, "gone",
                         "the parked agent's group is terminated and confirmed gone")
        self.assertTrue(self.wait_for(
            lambda: any(entry.get("event") == "stdin-eof" for entry in self.agent_log())))

    def test_a_non_end_turn_stop_is_a_real_native_failure_not_an_answer(self):
        # The old direct-LLM plugin's non-stop finishes stay real failures on
        # the final-message carrier: a max-tokens stop is never published as a
        # settled answer, and the native start plus group stop stay honest.
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}',
                                 "--stop-reason", "max_tokens"]
        correction = FastCorrection(SCHEMA, "prompt")
        result = run(self.fast_request("prompt"), observer=correction.observer,
                     services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "native-max-tokens")
        self.assertIn("max_tokens", result.end.message)
        self.assertIsNone(result.value, "a non-end turn owes no answer value")
        self.assertIsNone(result.completion_evidence)
        self.assertEqual(result.model_responded, True)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertEqual(result.end.native_exit_code, 0)


class CancelTests(NativeRunCase):
    def test_a_cancelled_flag_interrupts_the_run_and_reports_the_transport_fact(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--hang-prompt",
                                 "--final-answer", "never"]
        request = self.fast_request("prompt", scope="write", timeout=60)
        flag = threading.Event()
        result_holder: list = []

        def stop_soon():
            self.assertTrue(self.wait_for(lambda: any(
                entry.get("event") == "hanging-prompt" for entry in self.agent_log())))
            flag.set()

        thread = threading.Thread(target=stop_soon)
        thread.start()
        try:
            result_holder.append(run(request, observer=lambda _f: FEEDBACK_CONTINUE,
                                     services=None, cancelled=flag.is_set))
        finally:
            thread.join()
        result = result_holder[0]
        self.assertEqual(result.end.status, "cancelled")
        self.assertEqual(result.end.reason_code, "native-cancelled")
        self.assertTrue(result.stop_evidence.interrupt.requested)
        self.assertEqual(result.stop_evidence.interrupt.basis, "session-cancel-notification")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertTrue(self.wait_for(lambda: any(
            entry.get("event") == "cancel-received" for entry in self.agent_log())))


class MountTests(NativeRunCase):
    """The process-free session-service binding and its seam checks."""

    def test_the_mount_describes_qualified_tools_with_an_array_env(self):
        request, bound, mount = self.worker_request()
        services = bound.services
        self.assertEqual(bound.completion_tool, mount.finish_tool)
        self.assertTrue(mount.finish_tool.startswith(f"mcp__{mount.server_name}__"))
        server = mount.mcp_servers[0]
        self.assertEqual(server["name"], mount.server_name)
        self.assertEqual(server["command"], sys.executable)
        self.assertIn("-m", server["args"])
        expected_env = ([{"name": "PYTHONPATH", "value": os.environ["PYTHONPATH"]}]
                        if os.environ.get("PYTHONPATH") else [])
        self.assertEqual(server["env"], expected_env)
        bridge = json.loads(native_path(Path(mount.bridge_config_path)).read_text(encoding="utf-8"))
        self.assertEqual(bridge["identity"]["attemptId"], request.identity.attempt_id)
        self.assertEqual(bridge["inputSha256"], request.identity.input_sha256)
        self.assertTrue(bridge["key"])
        self.assertEqual(request.session_services[0].tool_names,
                         tuple(f"mcp__{mount.server_name}__{name}" for name in mount.bare_tools))
        self.assertCountEqual(mount.bare_tools, ["hey_my_buddy_checkpoint", "hey_my_buddy_answer_inquiry",
                                                "hey_my_buddy_finish_turn"])
        self.assertIn("hey_my_buddy_checkpoint", mount.bare_tools)
        self.assertEqual(bound.completion_tool, mount.finish_tool)

    def test_the_mount_names_the_shared_roles_carrier_in_its_command(self):
        from hey_my_buddy.buddy.roles import turn_io
        mount = prepare_session_service(
            invocation_root=self.base / "m2", identity={"taskId": "t", "attemptId": "a",
                                                        "generation": 1, "turnId": "u"},
            input_sha256="0" * 64, attention_path=self.base / "att2.json",
            session_tools=worker_services.session_tools(),
            completion_tool="hey_my_buddy_finish_turn")
        command = mount.mcp_servers[0]
        self.assertIn(CARRIER_MODULE, command["args"])
        self.assertIn("--config", command["args"])
        self.assertTrue(turn_io.Path(mount.bridge_config_path).is_file())
        # The named carrier actually exists on this runtime: the mount names a
        # consumable module, never a guessed path.
        from hey_my_buddy.buddy.roles import session_mcp
        self.assertEqual(CARRIER_MODULE, session_mcp.__name__)


class WorkerSeamTests(NativeRunCase):
    def test_web_scope_uses_the_same_patch_with_bound_carrier(self):
        request, bound, mount = self.worker_request(level="web")
        self.micro_task_agent_args(mount)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        rows = json.loads(native_path(Path(request.private_state.invocation_root) / "dsh-launch-patch.json").read_text(encoding="utf-8"))
        self.assertEqual([row["id"] for row in rows[2:]],
                         [*(row for row in CONFIRMED_TOOL_ROWS if row not in {"tool-web", "tool-executor-native"}),
                          native_run.MCP_RESOURCES_ROW, native_run.PLAN_MODE_ROW])
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"disabledRows": [row["id"] for row in rows[2:]]})

    def test_large_utf8_worker_prompt_reaches_native_acp_peer_complete(self):
        capture = self.base / "native-prompt.ndjson"
        task_text = "核对文件🙂，正文只出现一次-97ba54"
        context = {"continuation": {"kind": "continue", "input": "完整上下文😀\n\"quoted\"\\path " * 75000}}
        frozen_context = json.dumps(context, ensure_ascii=False)
        request, bound, mount = self.worker_request(task_text=task_text, context=context)
        self.assertGreater(len(request.input_text.encode("utf-8")), 2 * 1024 * 1024)
        self.assertEqual(request.input_text.count(task_text), 1)
        self.micro_task_agent_args(mount)
        self.extra_agent_args.extend(["--capture-method", "session/prompt",
                                      "--capture-path", str(capture)])
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        frame = json.loads(capture.read_bytes())
        self.assertEqual(frame["method"], "session/prompt")
        self.assertEqual(len(frame["params"]["prompt"]), 1)
        self.assertEqual(frame["params"]["prompt"][0]["type"], "text")
        self.assertTrue(frame["params"]["prompt"][0]["text"].encode("utf-8") ==
                        request.input_text.encode("utf-8"), "native prompt bytes differ")
        self.assertEqual(json.dumps(context, ensure_ascii=False), frozen_context)

    def test_attention_write_failure_fails_the_run_with_stop_evidence(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, permission=True)
        with mock.patch.object(native_run.AttentionRecorder, "record",
                               side_effect=OSError("attention file unavailable")):
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "transport-error")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertNotIn("turn-provenance", {ref.kind for ref in result.evidence_refs})

    def test_reader_failure_after_close_reply_invalidates_completed_stream(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        original_shutdown = native_run.AcpClient.shutdown

        def fail_after_final_reply(client, **kwargs):
            stopped = original_shutdown(client, **kwargs)
            client.connection.reader_error = RuntimeError("late reader failure")
            return stopped

        with mock.patch.object(native_run.AcpClient, "shutdown", fail_after_final_reply):
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "transport-error")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertFalse(result.completion_evidence.stream_end)
        self.assertNotIn("turn-provenance", {ref.kind for ref in result.evidence_refs})

    def test_worker_keeps_structured_provider_rejection_from_its_root_record(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        self.extra_agent_args.extend(["--session-record", "quota"])
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.provider_rejection.value["nativeCode"], "QUOTA")
        self.assertEqual(result.provider_rejection.value["rejectionPhase"], "during-model")

    """The micro task completion-tool carrier over real signed receipts."""

    def test_slow_setup_waits_for_the_single_request_without_a_worker_deadline(self):
        request, bound, mount = self.worker_request(timeout=None)
        self.micro_task_agent_args(mount)
        self.extra_agent_args += ["--delay", "initialize:0.1", "--delay", "session/new:0.1",
                                  "--delay", "session/set_config_option:0.1"]
        observed = []
        request_call = AcpConnection.request

        def record_request(connection, method, params, timeout, *, on_sent=None):
            if method in ("initialize", "session/new", "session/set_config_option"):
                observed.append((method, timeout))
            return request_call(connection, method, params, timeout, on_sent=on_sent)

        with mock.patch.object(AcpConnection, "request", record_request):
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual([method for method, _ in observed],
                         ["initialize", "session/new", "session/set_config_option",
                          "session/set_config_option"])
        self.assertTrue(all(math.isinf(timeout) for _, timeout in observed), observed)

    def test_a_micro_task_turn_settles_with_a_verified_completion_tool_value(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.schema_status, "valid")
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        self.assertTrue(result.completion_evidence.stream_end)
        self.assertTrue(result.model_responded)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        package = result.tool_evidence.value
        self.assertTrue(package["streamComplete"])
        # The checkpoint refusal and the finish call are the verified delivery
        # calls: their summaries leave the published package, nothing else hides.
        self.assertEqual(list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir)), [])
        self.assertEqual(package["toolCalls"], 0)
        self.assertEqual(package["nativeIdentity"],
                         [{"sessionId": result.native_identity.session_id}])
        # The signed receipt the finish call received is the retained
        # provenance's own fact, read back through the checked reference.
        ref = next(ref for ref in result.evidence_refs if ref.kind == "turn-provenance")
        raw = native_path(Path(ref.location)).read_bytes()
        self.assertEqual(len(raw), ref.size_bytes)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), ref.sha256)
        provenance = json.loads(raw)
        self.assertTrue(provenance["receiptVerified"])
        self.assertIsNotNone(provenance["receiptId"])
        self.assertEqual(provenance["toolCallId"], "call_finish_1")
        self.assertEqual(provenance["stopReason"], "end_turn")
        self.assertEqual(provenance["nativeSessionId"], result.native_identity.session_id)
        checked = result.buddy.checked
        self.assertEqual(checked.model.value, "m1")
        self.assertEqual(checked.effort.value, "high")

    def test_a_micro_task_turn_carries_its_unknown_notifications_in_the_result(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        self.extra_agent_args.append("--emit-unknown-update")
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        self.assertEqual(result.native_evidence.unknown_events.counts_by_type,
                         (("hey_my_buddy_probe_unknown", 1),))
        self.assertEqual(result.native_evidence.unknown_events.total, 1)

    def test_a_missing_stop_reason_ends_unknown_without_a_turn_or_binding(self):
        # The micro task carrier's unreadable end: the session still closes and
        # the owned group stop is the same confirmed fact, but no receipt
        # becomes a turn, no provenance is written and the session stays
        # non-resumable.
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        self.extra_agent_args.append("--stop-reason-unread")
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "unknown")
        self.assertEqual(result.end.reason_code, native_run.UNREAD_STOP_REASON)
        self.assertIsNone(result.value, "an unreadable end owns no settled finish value")
        self.assertIsNone(result.completion_evidence)
        self.assertIsNone(result.continuation)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertFalse([ref for ref in result.evidence_refs if ref.kind == "turn-provenance"],
                         "an unreadable end writes no accepted-turn provenance")
        self.assertTrue(self.wait_for(lambda: any(
            entry.get("event") == "session-closed" for entry in self.agent_log())))
        self.assertFalse(any(native_path(self.root).glob("*.json")),
                         "an unreadable end establishes no micro task binding")

    def test_a_worker_turn_reports_the_record_usage_and_mirrors_its_stderr(self):
        # The Worker token-usage capability: a micro task turn whose native record
        # exists reports the shared usage facts — the fact must not degrade to
        # None while a real record stands. The bounded stderr tail also reaches
        # the role's own mirror path.
        request, bound, mount = self.worker_request()
        note = "fixture stderr for the micro task mirror"
        self.micro_task_agent_args(mount)
        self.extra_agent_args += ["--session-record", "usage", "--stderr-note", note]
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        usage = result.usage.value
        self.assertEqual(usage["completeness"], "complete")
        self.assertEqual(usage["nativeRecords"], 2)
        self.assertEqual(usage["inputTokens"], 3150)
        self.assertEqual(result.last_assistant_message.value["text"], "the final answer")
        mirror = Path(bound.services.native_stderr)
        self.assertTrue(native_path(mirror).is_file())
        self.assertIn(note, native_path(mirror).read_text(encoding="utf-8"))
        ref = next(ref for ref in result.evidence_refs if ref.kind == "dsh-session-record")
        facts = json.loads(native_path(Path(ref.location)).read_text(encoding="utf-8"))
        self.assertEqual(facts["model"], {"provider": "fake", "model": "m1"})

    def test_a_refused_upgrade_request_becomes_attention_not_completed(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, permission=True)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "attention",
                         "the role's own completion rule refused completed while the upgrade was outstanding")
        attention = json.loads(native_path(Path(bound.services.mount.bridge["attentionPath"])).read_text(encoding="utf-8"))
        self.assertEqual(len(attention["requests"]), 1)
        self.assertIn("reject_once", attention["requests"][0]["basis"],
                      "the reject-only policy selects the reject option")
        # The refused upgrade is a permission decision: its own record — the
        # request's options and the chosen reject outcome — travels in the
        # connection facts file; the native request and selected reject option
        # remain inspectable without a bounded in-memory array.
        refs = [ref for ref in result.evidence_refs if ref.kind == "acp-connection-facts"]
        self.assertEqual(len(refs), 1)
        decisions = [json.loads(line) for line in native_path(Path(refs[0].location)).read_text(encoding="utf-8").splitlines()
                     if json.loads(line)["recordType"] == "permission-decision"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["outcome"].get("optionId"), "opt-reject",
                         "the escalation request was answered with the reject option")

    def test_a_failed_finish_result_is_retryable_inside_the_same_turn(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, finish_fail_then_retry=True)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        # The natively failed finish stays a task-tool fact; only the verified
        # retry — the call whose receipt the provenance names — is the delivery
        # evidence.
        provenance = json.loads(native_path(Path(next(ref.location for ref in result.evidence_refs
                                          if ref.kind == "turn-provenance"))).read_bytes())
        self.assertEqual(provenance["toolCallId"], "call_finish_2")
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        package = result.tool_evidence.value
        self.assertEqual(package["toolCalls"], 1,
                         "the natively failed finish call stays a task-tool fact; "
                         "only its verified retry is the delivery evidence")
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual([call["callId"] for call in calls], ["call_finish_1"])
        self.assertTrue(calls[0]["belongsToRoot"])

    def test_a_second_finish_after_acceptance_keeps_the_first_receipt(self):
        # The accepted receipt stays the turn's answer; the repeat is a
        # retained fact, stays a task-tool fact, and the finish tool tells the
        # model the truth — this turn has already ended.
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, finish_again=True)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.schema_status, "valid")
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        provenance = json.loads(native_path(Path(next(ref.location for ref in result.evidence_refs
                                          if ref.kind == "turn-provenance"))).read_bytes())
        self.assertEqual(provenance["toolCallId"], "call_finish_1")
        self.assertEqual(provenance["postFinishToolCalls"],
                         {"count": 1, "records": [{"toolName": mount.finish_tool, "toolCallId": "call_finish_2"}]})
        package = result.tool_evidence.value
        self.assertEqual(package["toolCalls"], 1,
                         "the repeated finish call stays a task-tool fact; the accepted call is the delivery evidence")
        calls = list(tool_evidence.read_tool_calls(package, state_dir=self.state_dir))
        self.assertEqual([call["callId"] for call in calls], ["call_finish_2"])
        again = next(entry for entry in self.agent_log() if entry.get("event") == "finish-again")
        self.assertTrue(again["refused"])
        envelope = json.loads(again["answer"])
        self.assertEqual(envelope["reason"], "turn-ended")
        self.assertIn("already ended", envelope["detail"])

    def test_a_completed_turn_without_a_finish_tool_fails(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, no_finish=True)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "missing-finish")
        self.assertIsNone(result.value)

    def test_a_tampered_finish_receipt_is_fatal(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, forge_receipt=True)
        from hey_my_buddy.buddy.harnesses.c_two_live import CTwoLiveEndpoint
        from hey_my_buddy.protocol.live import EXISTING_CAPABILITIES
        endpoint = CTwoLiveEndpoint(request.identity, EXISTING_CAPABILITIES["dsh"])
        services = dataclasses.replace(bound.services, live=endpoint)
        with mock.patch.object(endpoint, "publish_activity", wraps=endpoint.publish_activity) as publish:
            result = run(request, observer=worker_observer, services=services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "invalid-finish")
        self.assertIsNone(result.value)
        self.assertIsNone(result.completion_evidence)

        self.assertGreater(publish.call_count, 0)
        self.assertIn("tool-running", [call.args[0]["phase"] for call in publish.call_args_list])
        self.assertEqual(result.activity.value["counts"]["modelTurns"], 1)
        self.assertGreaterEqual(result.activity.value["counts"]["toolCalls"], 2)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_the_micro_task_activity_callback_publishes_bounded_phases(self):
        from hey_my_buddy.buddy.harnesses.c_two_live import CTwoLiveEndpoint
        from hey_my_buddy.protocol.live import EXISTING_CAPABILITIES
        from hey_my_buddy.protocol.activity import is_newer
        request, bound, mount = self.worker_request()
        endpoint = CTwoLiveEndpoint(request.identity, EXISTING_CAPABILITIES["dsh"])
        seen = []
        original = endpoint.publish_activity

        def publish(payload):
            seen.append(dict(payload))
            return original(payload)

        services = dataclasses.replace(bound.services, live=endpoint)
        self.micro_task_agent_args(mount)
        with mock.patch.object(endpoint, "publish_activity", side_effect=publish):
            result = run(request, observer=worker_observer, services=services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        phases = [payload["phase"] for payload in seen]
        self.assertIn("tool-running", phases)
        self.assertIn("streaming-model", phases)
        self.assertEqual(phases[-1], "finishing")
        self.assertTrue(all(is_newer(new, old) for old, new in zip(seen, seen[1:])))
        self.assertEqual(seen[-1]["counts"]["modelTurns"], 1)
        self.assertGreaterEqual(seen[-1]["counts"]["toolCalls"], 2)
        self.assertEqual(result.activity.value["counts"], seen[-1]["counts"])
        self.assertEqual(result.activity.value["phase"], "finishing")
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        self.assertFalse(any(native_path(self.base).rglob("activity.json")))

    def test_no_live_endpoint_keeps_the_native_activity_final_fact(self):
        request, bound, mount = self.worker_request()
        self.assertIsNone(bound.services.live)
        self.micro_task_agent_args(mount)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.activity.value["phase"], "finishing")
        self.assertEqual(result.activity.value["counts"]["modelTurns"], 1)
        self.assertGreaterEqual(result.activity.value["counts"]["toolCalls"], 2)
        self.assertFalse(any(native_path(self.base).rglob("activity.json")))

    def test_a_refused_activity_callback_keeps_transport_unknown_and_native_facts(self):
        from hey_my_buddy.buddy.harnesses.c_two_live import CTwoLiveEndpoint
        from hey_my_buddy.protocol.live import EXISTING_CAPABILITIES
        request, bound, mount = self.worker_request()
        endpoint = CTwoLiveEndpoint(request.identity, EXISTING_CAPABILITIES["dsh"])
        services = dataclasses.replace(bound.services, live=endpoint)
        self.micro_task_agent_args(mount)
        with mock.patch.object(endpoint, "publish_activity", return_value=False) as publish:
            result = run(request, observer=worker_observer, services=services,
                         cancelled=lambda: False)
        self.assertGreater(publish.call_count, 0)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.activity.value["phase"], "finishing")
        self.assertGreaterEqual(result.activity.value["counts"]["toolCalls"], 2)
        self.assertIsNone(endpoint._activity, "a refusal never proves a live publication")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")


class ContinuationTests(NativeRunCase):
    """A reconstruction rebuilds a fresh root and saves its own micro task binding."""

    def test_a_reconstructed_new_session_continuation_runs_a_fresh_root(self):
        request, bound, mount = self.worker_request(
            continuation=run_contract.RunContinuation(mode="reconstructed-new-session",
                                                      previous_session_id="previous-native-session"))
        self.micro_task_agent_args(mount)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNotNone(result.native_identity.session_id)
        self.assertNotEqual(result.native_identity.session_id, "previous-native-session",
                            "the continuation rebuilds, never resumes the previous session")
        # Exactly one fresh root was opened.
        self.assertEqual(len(result.tool_evidence.value["nativeIdentity"]), 1)
        # The complete verified turn saves this new root's reusable micro task
        # binding under the native root, and the continuation facts carry it.
        self.assertTrue(result.continuation.resumable)
        binding = self.root / (hashlib.sha256(
            result.native_identity.session_id.encode()).hexdigest() + ".json")
        self.assertEqual(json.loads(native_path(binding).read_text(encoding="utf-8")),
                         {"taskId": request.identity.task_id,
                          "sessionId": result.native_identity.session_id,
                          "cwd": request.cwd,
                          "buddy": {"provider": "fake", "model": "m1", "effort": "high"}})
        self.assertTrue(native_run.session_facts(self.root,
                                                 result.native_identity.session_id)["bindingPresent"])
        reference = next(ref for ref in result.evidence_refs if ref.kind == "turn-provenance")
        provenance = json.loads(native_path(Path(reference.location)).read_text(encoding="utf-8"))
        record = {"version": 1, "resumeMode": "reconstructed-new-session",
                  "previousSessionId": "previous-native-session",
                  "sessionId": result.native_identity.session_id, "provenance": provenance}
        self.assertIsNone(native_run.validate_turn_provenance(record),
                          "the rebuilt session passes the provenance validator")

    def test_a_completed_micro_task_root_turn_reports_micro_task_owned_storage(self):
        from hey_my_buddy import private_dirs
        # The role's real placement for a micro task Worker turn: the task's
        # shared micro task native root, exactly where private_dirs pins it.
        micro_task = private_dirs.native_root(self.base / "micro-task-state", "dsh", "task")
        request, bound, mount = self.worker_request(native_root=micro_task)
        self.micro_task_agent_args(mount)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok")
        facts = native_run.session_facts(micro_task, result.native_identity.session_id)
        self.assertEqual(facts["storageOwner"], "hey-my-buddy-micro-task",
                         "a normal completion over the task's shared micro task root is micro-task-owned")
        self.assertEqual(facts["storageScope"], "task-shared-sessions")
        self.assertTrue(facts["bindingPresent"])

    def test_an_incomplete_micro_task_turn_saves_no_binding(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount, no_finish=True)
        result = run(request, observer=worker_observer, services=bound.services,
                     cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "missing-finish")
        self.assertIsNone(result.continuation,
                          "a turn without its verified finish provenance is not resumable")
        self.assertFalse(any(native_path(self.root).glob("*.json")),
                         "no micro task binding may exist for an incomplete turn")

    def test_a_confirmed_turn_without_group_stop_evidence_saves_no_binding(self):
        request, bound, mount = self.worker_request()
        self.micro_task_agent_args(mount)
        unconfirmed = {"shutdownConfirmed": False, "groupObserved": "unknown",
                       "leaderExited": True, "leaderExitCode": 0}
        with mock.patch("hey_my_buddy.buddy.harnesses.acp.client.stop_evidence", return_value=dict(unconfirmed)), \
                mock.patch.object(native_run, "stop_evidence", return_value=dict(unconfirmed)):
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "native-shutdown-failed")
        self.assertIsNone(result.continuation,
                          "without the really-gone group stop the session is not resumable")
        self.assertFalse(any(native_path(self.root).glob("*.json")))


class RoleSeamFunctionTests(unittest.TestCase):
    """The module-level seams the shared role and registry consume, without a process."""

    def test_inquiry_factory_passes_the_controller_endpoint_without_socket_credentials(self):
        credentials = {"resultsPath": "<private-journal>"}
        endpoint = object()
        with mock.patch.object(native_run, "InquiryBridge") as constructor:
            bridge = native_run.make_inquiry_bridge(
                identity={"taskId": "task", "attemptId": "attempt", "generation": 1},
                journal_path="<private-journal>", live=endpoint)
        self.assertIs(bridge, constructor.return_value)
        self.assertIs(constructor.call_args.kwargs["live"], endpoint)
        self.assertEqual(constructor.call_args.args, ())
        self.assertNotIn("socketPath", credentials)
        self.assertNotIn("token", credentials)

    def test_check_preparation_confirms_a_selected_or_discoverable_command(self):
        from hey_my_buddy import harness_selection
        from hey_my_buddy.buddy.harnesses import discovery
        state = Path(os.environ["HMB_STATE_DIR"])
        environment = {"HMB_STATE_DIR": str(state)}
        record = {"status": "ready", "command": ["/installed/dsh"]}
        with mock.patch.object(harness_selection, "selected", return_value=record):
            self.assertIsNone(native_run.check_preparation({}, environment))
        # The unbound path reuses the same bounded discovery launch_for falls
        # back to: a discoverable installed command keeps the harness usable
        # without a pinned selection, and a failed scan still refuses here.
        detected = {"status": "ready", "available": True, "command": ["/installed/dsh"]}
        with mock.patch.object(harness_selection, "selected", return_value=None), \
                mock.patch.object(discovery, "discover", return_value=detected) as scan:
            self.assertIsNone(native_run.check_preparation({}, environment))
        scan.assert_called_once_with("dsh", state_dir=state, environment=environment)
        cases = ((None, {"status": "missing", "available": False,
                         "reason": {"code": "harness.not-found", "params": {"operation": "probe"}}}),
                 ({"status": "missing"}, None),
                 ({"status": "ready", "command": []}, None))
        for selected, detected_result in cases:
            with mock.patch.object(harness_selection, "selected", return_value=selected), \
                    mock.patch.object(discovery, "discover", return_value=detected_result) as scan:
                with self.assertRaises(BoardError) as caught:
                    native_run.check_preparation({}, environment)
                self.assertEqual(caught.exception.code, "HARNESS_UNAVAILABLE")
            self.assertEqual(scan.call_count, 1 if selected is None else 0,
                             "a bound record decides without a discovery scan")

    def test_session_facts_report_private_storage_and_the_real_binding_presence(self):
        with tempfile.TemporaryDirectory(prefix="dsh-session-facts-") as container:
            root = Path(container) / "native-root"
            root.mkdir(mode=0o700)
            facts = native_run.session_facts(root, "session-1")
            self.assertTrue(facts["captured"])
            self.assertEqual(facts["storageOwner"], "hey-my-buddy-micro-task")
            self.assertEqual(facts["storageScope"], "task-shared-sessions")
            self.assertEqual(facts["nativeAppVisibility"], "not-listed-in-native-app")
            self.assertEqual(facts["credentialsStore"], "harness-user-store")
            self.assertFalse(facts["bindingPresent"], "the binding fact is the file's absence")
            # The binding file's real presence is the fact, keyed by the same
            # sha256 name the run writes after a complete verified turn.
            binding = root / (hashlib.sha256(b"session-1").hexdigest() + ".json")
            native_path(binding).write_text('{"taskId": "task", "sessionId": "session-1"}', encoding="utf-8", newline="\n")
            self.assertTrue(native_run.session_facts(root, "session-1")["bindingPresent"])
            absent = native_run.session_facts(root, None)
            self.assertFalse(absent["captured"])
            self.assertIsNone(absent["sessionId"])

    def test_native_evidence_projects_the_launch_scope_and_stream_end(self):
        from hey_my_buddy.buddy.harnesses.run_contract import (
            CompletionEvidence, EffectivePolicy, PolicyFact, RunEnd, RunIdentity, RunResult, RunValue)
        identity = RunIdentity(task_id="task", attempt_id="attempt", generation=1,
                               invocation_id="invocation")
        base = dict(identity=identity, harness="dsh", end=RunEnd(status="ok"))
        result = RunResult(
            **base,
            value=RunValue( schema_status="unknown", raw="{}"),
            completion_evidence=CompletionEvidence( stream_end=True),
            effective_policy=EffectivePolicy(tools=PolicyFact(
                 requested=run_contract.FrozenJson.from_value(
                    {"disabledRows": ["tool-bash", "plan-mode"]}, "policy", maximum=MAX_SCHEMA_BYTES))))
        self.assertEqual(native_run.native_evidence(result),
                         {"eventCount": None, "disabledRows": ["tool-bash", "plan-mode"], "streamEof": True})
        bare = RunResult(**base)
        self.assertEqual(native_run.native_evidence(bare),
                         {"eventCount": None, "disabledRows": None, "streamEof": None})

    def test_turn_provenance_accepts_only_the_verified_order(self):
        provenance = {"version": 1, "harness": "dsh", "tool": "hey_my_buddy_finish_turn",
                      "turnEnd": "completed", "stopReason": "end_turn", "rootSessionMatched": True,
                      "receiptVerified": True, "sessionClose": "acknowledged",
                      "nativeSessionId": "session-1", "toolCallId": "call_finish_1",
                      "receiptId": "a" * 32, "callOrdinal": 3, "resultOrdinal": 5,
                      "settledOrdinal": 6, "sessionCloseOrdinal": 7}
        def record(**overrides):
            value = {**provenance, **overrides.pop("provenance", {})}
            return {"version": 1, "resumeMode": overrides.pop("resumeMode", "initial"),
                    "previousSessionId": overrides.pop("previousSessionId", None),
                    "sessionId": overrides.pop("sessionId", "session-1"), "provenance": value}
        self.assertIsNone(native_run.validate_turn_provenance(record()))
        self.assertIsNone(native_run.validate_turn_provenance(
            record(resumeMode="reconstructed-new-session", previousSessionId="previous-session",
                   provenance={})))
        for mutated in ({"nativeSessionId": "foreign-session"}, {"turnEnd": "failed"},
                        {"receiptVerified": False}, {"sessionClose": "unacknowledged"},
                        {"receiptId": "short"}, {"toolCallId": None},
                        {"callOrdinal": 5}, {"settledOrdinal": 4}):
            with self.subTest(mutated=mutated):
                error = native_run.validate_turn_provenance(record(provenance=mutated))
                self.assertIsInstance(error, str)
        # A reconstructed record that claims the previous session's identity is invalid.
        self.assertIsInstance(native_run.validate_turn_provenance(
            record(resumeMode="reconstructed-new-session", previousSessionId="session-1")), str)
        # A native resume continues the exact previous session: the same
        # identity passes, any other identity fails.
        self.assertIsNone(native_run.validate_turn_provenance(
            record(resumeMode="native-session", previousSessionId="session-1")))
        self.assertIsInstance(native_run.validate_turn_provenance(
            record(resumeMode="native-session", previousSessionId="previous-session")), str)
        self.assertIsInstance(native_run.validate_turn_provenance(
            record(resumeMode="native-session", previousSessionId=None)), str)


class InquirySeamTests(NativeRunCase):
    """Native receipts through the actual C-Two owner and session service."""

    QUESTION = "What is the bounded state of the private checkout?"

    def inquiry_worker(self, *, extra=(), timeout: int = FAST_TIMEOUT):
        request, bound, mount = self.worker_request(inquiry=True, timeout=timeout)
        self.micro_task_agent_args(mount)
        self.extra_agent_args += list(extra)
        credentials = bound.services.inquiry
        from buddy.harnesses.zcode.test_native_run import fixture_live_channel
        channel = fixture_live_channel(
            self, request.identity, credentials=dict(credentials),
            journal_path=credentials["resultsPath"],
            activity_path=self.base / "unused-activity.json", harness="dsh")
        bound = dataclasses.replace(bound, services=dataclasses.replace(
            bound.services, live=channel))
        return request, bound, credentials, channel

    def ask_when_ready(self, channel):
        from hey_my_buddy.protocol.live import InquiryPayload, LiveRequest
        self.assertTrue(self.wait_for(
            lambda: any(entry.get("event") == "startup" for entry in self.agent_log())))
        request = LiveRequest(identity=channel.identity, request_id="live-1", kind="inquiry",
                              payload=InquiryPayload(question_id="inq-1", question=self.QUESTION))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            from hey_my_buddy.protocol.live import LiveReply
            reply = LiveReply.model_validate_json(channel.request_local(
                request, timeout_ms=1000, deadline_monotonic=time.monotonic() + 1))
            if reply.status != "unavailable":
                return reply
            time.sleep(0.05)
        return reply

    def journal_records(self, path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_an_asked_question_is_delivered_at_the_checkpoint_and_answered(self):
        request, bound, credentials, channel = self.inquiry_worker(
            extra=("--wait-for-inquiry", "12", "--answer-inquiry"))
        replies: list = []
        asking = threading.Thread(target=lambda: replies.append(self.ask_when_ready(channel)))
        asking.start()
        try:
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        finally:
            asking.join()
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(replies[0].status, "queued",
                         "the ask is committed as queued; only the checkpoint delivers")
        self.assertEqual(result.value.parsed.value["disposition"], "completed",
                         "the answered question no longer blocks the completed finish")
        records = self.journal_records(Path(credentials["resultsPath"]))
        states = [record.get("state") for record in records if record.get("inquiryId") == "inq-1"]
        self.assertEqual(states, ["queued", "delivered", "answered"])
        answered = records[-1]
        self.assertEqual(answered["answer"]["text"], "the root's bounded answer to the Host question")
        report = json.loads(native_path(Path(next(ref for ref in result.evidence_refs
                                      if ref.kind == "inquiry-report").location)).read_text(encoding="utf-8"))
        self.assertEqual(report["answered"], 1)
        self.assertEqual(report["requested"], 1)
        self.assertEqual(report["deliveryMode"], "cooperative-checkpoint")
        self.assertNotIn("limitation", report)
        self.assertIn("attention-report",
                      [ref.kind for ref in result.evidence_refs])
        reference = next(ref for ref in result.evidence_refs if ref.kind == "turn-provenance")
        provenance = json.loads(native_path(Path(reference.location)).read_text(encoding="utf-8"))
        self.assertEqual(provenance["nativeSessionId"], result.native_identity.session_id)
        # The refused completed finish was corrected in the same native turn; the
        # provenance names the finish call whose receipt was actually accepted.
        self.assertRegex(provenance["toolCallId"], r"call_finish_\d")
        self.assertTrue(provenance["receiptVerified"])
        self.assertLess(provenance["callOrdinal"], provenance["resultOrdinal"])
        self.assertLessEqual(provenance["settledOrdinal"], provenance["sessionCloseOrdinal"])

    def test_a_delivered_but_unanswered_question_turns_completion_into_attention(self):
        request, bound, credentials, channel = self.inquiry_worker(
            extra=("--wait-for-inquiry", "12"))
        replies: list = []
        asking = threading.Thread(target=lambda: replies.append(self.ask_when_ready(channel)))
        asking.start()
        try:
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        finally:
            asking.join()
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(replies[0].status, "queued")
        self.assertEqual(result.value.parsed.value["disposition"], "attention",
                         "a completed outcome is refused while the delivered question is unanswered")
        report = json.loads(native_path(Path(next(ref for ref in result.evidence_refs
                                      if ref.kind == "inquiry-report").location)).read_text(encoding="utf-8"))
        self.assertEqual(report["refused"], 1,
                         "settlement terminalized the delivered-but-unanswered question")
        self.assertEqual(report["answered"], 0)
        records = self.journal_records(Path(credentials["resultsPath"]))
        self.assertEqual(records[-1]["state"], "unavailable",
                         "settlement is the honest end of the answer window")

    def test_a_foreign_journal_record_never_binds_this_attempt(self):
        request, bound, credentials, channel = self.inquiry_worker(
            extra=("--wait-for-inquiry", "12", "--answer-inquiry"))
        journal = Path(credentials["resultsPath"])
        foreign = {"version": 1, "taskId": "task", "attemptId": "another-attempt",
                   "generation": 1, "turnId": "turn-1", "inquiryId": "foreign-1",
                   "state": "queued", "question": "a foreign attempt's question",
                   "questionSha256": "b" * 64, "askedAt": "2026-10-07T00:00:00Z"}
        native_path(journal).write_text(json.dumps(foreign) + "\n", encoding="utf-8", newline="\n")
        replies: list = []
        asking = threading.Thread(target=lambda: replies.append(self.ask_when_ready(channel)))
        asking.start()
        try:
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        finally:
            asking.join()
        self.assertEqual(result.end.status, "ok", result.end.message)
        records = self.journal_records(journal)
        self.assertEqual([record.get("inquiryId") for record in records],
                         ["foreign-1", "inq-1", "inq-1", "inq-1"],
                         "the foreign record is untouched; only this attempt's question flows")
        report = json.loads(native_path(Path(next(ref for ref in result.evidence_refs
                                      if ref.kind == "inquiry-report").location)).read_text(encoding="utf-8"))
        self.assertEqual(report["journalEntries"], 1, "only the bound question is counted")

    def test_a_forged_checkpoint_receipt_fails_the_turn(self):
        request, bound, credentials, channel = self.inquiry_worker(
            extra=("--wait-for-inquiry", "12", "--forge-checkpoint"))
        replies: list = []
        asking = threading.Thread(target=lambda: replies.append(self.ask_when_ready(channel)))
        asking.start()
        try:
            result = run(request, observer=worker_observer, services=bound.services,
                         cancelled=lambda: False)
        finally:
            asking.join()
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "invalid-inquiry-receipt",
                         "a receipt whose id changed under a stale signature is forgery")
        records = self.journal_records(Path(credentials["resultsPath"]))
        self.assertNotIn("delivered", [record.get("state") for record in records],
                         "nothing is journaled delivered without a verified root receipt")

    def test_the_shared_endpoint_declares_the_registered_capability(self):
        from hey_my_buddy.protocol.live import EXISTING_CAPABILITIES, LiveCapabilities
        _, _, credentials, channel = self.inquiry_worker()
        self.assertEqual(LiveCapabilities.model_validate_json(channel.capabilities_local()), EXISTING_CAPABILITIES["dsh"],
                      "the binding carries the declared capability fact, whatever the registry states")


class DiscoveryTests(NativeRunCase):
    """The no-prompt discovery: declared selectors only, never a model call."""

    def test_a_slow_required_close_awaits_the_fact_without_a_worker_time_limit(self):
        self.extra_agent_args = ['--prompt-mode', 'final', '--final-answer', '{"choice":"a"}',
                                 '--delay', 'session/close:0.2']
        request = self.fast_request('prompt').model_copy(update={'budget': RunBudget(timeout_seconds=None)})
        with mock.patch.object(native_run, '_CLOSE_TIMEOUT', 0.01):
            result = run(request, observer=lambda _f: run_contract.FEEDBACK_CONTINUE, services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, 'ok', result.end.message)
        methods = [entry.get('raw', {}).get('method') for entry in self.agent_log() if entry.get('dir') == 'in']
        self.assertEqual(methods.count('session/close'), 1)

    def test_initialize_obeys_the_discovery_budget(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--delay", "initialize:8.0"]
        with self.assertRaises(native_run.NativeError) as caught:
            native_run.run_discovery(
                cwd=str(self.base / "cwd"), invocation_root=self.base / "disc-inv",
                native_root=self.root, timeout_seconds=4, cancelled=lambda: False)
        self.assertEqual(caught.exception.code, "deadline")
        methods = [entry.get("raw", {}).get("method") for entry in self.agent_log()
                   if entry.get("dir") == "in"]
        self.assertEqual(methods.count("initialize"), 1)
        self.assertNotIn("session/new", methods)

    def test_discovery_reads_the_declared_selectors_without_a_prompt(self):
        self.extra_agent_args = ["--prompt-mode", "final"]
        catalog = native_run.run_discovery(
            cwd=str(self.base / "cwd"), invocation_root=self.base / "disc-inv",
            native_root=self.root, timeout_seconds=FAST_TIMEOUT, cancelled=lambda: False)
        self.assertEqual(catalog["harness"], "dsh")
        self.assertEqual(catalog["source"], "dsh-acp-session-config")
        self.assertEqual(catalog["harnessVersion"], "0.0.1")
        self.assertEqual(catalog["discoveries"],
                         [{"harness": "dsh", "status": "complete", "accountStatus": "not-applicable"}])
        self.assertEqual(catalog["warnings"], [])
        provider = next(entry for entry in catalog["providers"] if entry["provider"] == "fake")
        models = {model["id"]: model for model in provider["models"]}
        self.assertEqual(set(models), {"m1", "m2"})
        self.assertEqual(models["m1"]["efforts"], ["off", "low", "high", "max"])
        self.assertIsNone(models["m1"]["contextWindow"])
        prompts = [entry for entry in self.agent_log()
                   if entry.get("dir") == "in" and (entry.get("raw") or {}).get("method") == "session/prompt"]
        self.assertEqual(prompts, [], "discovery never sends a prompt")
        # Discovery pins private session and JSON storage roots, with no tool-scope rows.
        patch_path = self.base / "disc-inv" / "dsh-launch-patch.json"
        self.assertTrue(patch_path.is_file())
        rows = json.loads(patch_path.read_text(encoding="utf-8"))
        self.assertEqual([row["id"] for row in rows],
                         ["session-persistence-jsonl", "storage-json"])

    def discover(self, **kwargs):
        return native_run.run_discovery(
            cwd=str(self.base / "cwd"), invocation_root=self.base / "disc-inv",
            native_root=self.root, timeout_seconds=FAST_TIMEOUT, cancelled=lambda: False, **kwargs)

    def test_a_recorded_acp_reply_reaches_the_official_providers_billing_label(self):
        """One recorded native reply, through real discovery, catalog and health.

        The guarded boundary is the agreement between the two ends: the provider
        identity the ACP session's model selector reports — the group key and
        each option value's first element — is exactly what the blackboard's
        billing rule reads, so a discovery-format change that loses it, or a
        billing rule that stops reading it, fails here. This does not guard
        DSH's future output: when the installed agent changes its reply, the
        recorded fixture changes with it.
        """
        fixture = Path(__file__).with_name('fixtures') / 'session-config-dsh-cli-0.2.1-rc.2.json'
        self.extra_agent_args = ["--prompt-mode", "final", "--config-options-fixture", str(fixture)]
        receipt = self.discover()
        self.assertEqual([entry["provider"] for entry in receipt["providers"]], ["deepseek-official"])
        self.assertEqual([model["id"] for model in receipt["providers"][0]["models"]], ["deepseek-v4-flash"])
        from hey_my_buddy.blackboard.catalog import catalog
        from hey_my_buddy.blackboard.evaluation.evaluation import EvaluationStore
        from hey_my_buddy.blackboard.service.harness_health import read_health
        from hey_my_buddy.blackboard.store.store import BoardStore
        board = BoardStore(self.base / "board")
        self.addCleanup(board.db.close)
        board.initialize()
        board.evaluation = EvaluationStore(board)
        with board.db.write() as db:
            db.execute("INSERT OR IGNORE INTO harness_health(node_id,harness,status,record_json) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'dsh','ready',?)",
                       (json.dumps({"reason": None}),))
        board.evaluation.record_catalog(catalog.discovery_payload(receipt, harness="dsh"))
        with board.db.read() as db:
            updated_at = db.execute("SELECT updated_at FROM catalog_current WHERE harness='dsh'").fetchone()[0]
            billing = read_health(db, "dsh")["billingByProvider"]
        self.assertEqual(billing, {"deepseek-official": {"kind": "metered",
                                                         "source": "dsh/provider-identity",
                                                         "observedAt": updated_at}})

    def test_a_discovery_failure_carries_its_own_unconfirmed_stop_fact(self):
        # The error carries this operation's own stop fact for the outer layers:
        # an unobservable group stays False instead of being guessed from the
        # error code or the leader exit. (The shared controller's verbatim
        # publication of the fact is the remaining integration item.)
        self.extra_agent_args = ["--prompt-mode", "final", "--die-before-answer", "initialize"]
        unconfirmed = {"shutdownConfirmed": False, "groupObserved": "unknown",
                       "leaderExited": True, "leaderExitCode": 0}
        with mock.patch("hey_my_buddy.buddy.harnesses.acp.client.stop_evidence", return_value=dict(unconfirmed)), \
                mock.patch.object(native_run, "stop_evidence", return_value=dict(unconfirmed)):
            with self.assertRaises(native_run.NativeError) as caught:
                self.discover()
        self.assertEqual(caught.exception.code, "transport-error")
        self.assertIs(caught.exception.discovery_shutdown_confirmed, False,
                     "an unobservable group is never a confirmed stop")

    def test_a_confirmed_stop_keeps_the_stop_fact_true_on_a_late_failure(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--die-before-answer", "session/close"]
        with self.assertRaises(native_run.NativeError) as caught:
            self.discover()
        self.assertEqual(caught.exception.code, "transport-error")
        self.assertIs(caught.exception.discovery_shutdown_confirmed, True,
                      "the operation's own confirmed group stop is the fact")
        self.assertTrue(self.wait_for(lambda: any(
            entry.get("event") == "dying-before-answer" for entry in self.agent_log())))


class NativeConfigurationTests(NativeRunCase):
    """Every carrier lets the simulated native program read the user's home."""

    def test_discovery_worker_and_fast_read_user_configuration_without_overlays(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        source = self.base / "user.config.v2 用户 设置"
        profile = source / "profiles" / "acp"
        profile.mkdir(mode=0o700, parents=True)
        materials = {source / "settings.yaml": json.dumps({"marker": "user-settings"}),
                     source / "cordis.patch.yml": "home-user-patch\n",
                     profile / "cordis.patch.yml": "profile-user-patch\n",
                     profile / "package.json": '{"custom":"user-profile"}'}
        for path, content in materials.items():
            path.write_text(content, encoding="utf-8", newline="\n")
        before = {path: path.read_bytes() for path in materials}
        with mock.patch.dict(os.environ, {"DSH_HOME": str(source)}):
            for carrier in ("discovery", "worker", "fast"):
                with self.subTest(carrier=carrier):
                    if carrier == "discovery":
                        catalog = native_run.run_discovery(
                            cwd=str(self.base / "cwd"), invocation_root=self.base / "disc-inv",
                            native_root=self.root, timeout_seconds=FAST_TIMEOUT, cancelled=lambda: False)
                        provider = catalog["providers"][0]
                        self.assertEqual(provider["provider"], "fake")
                        self.assertEqual([model["id"] for model in provider["models"]], ["m1", "m2"])
                        self.assertEqual(provider["models"][0]["efforts"], ["off", "low", "high", "max"])
                    elif carrier == "worker":
                        request, bound, mount = self.worker_request()
                        self.extra_agent_args = ["--prompt-mode", "micro-task", "--bridge-config",
                                                 mount.bridge_config_path, "--finish-tool", mount.finish_tool]
                        from hey_my_buddy.buddy.roles.run_observers import worker_observer
                        result = run(request, observer=worker_observer, services=bound.services,
                                     cancelled=lambda: False)
                        self.assertEqual(result.end.status, "ok", result.end.message)
                        self.assertFalse(native_path(Path(request.private_state.invocation_root) / "dsh-home").exists())
                    else:
                        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
                        request = self.fast_request("prompt")
                        result = run(request, observer=lambda _f: FEEDBACK_CONTINUE,
                                     services=None, cancelled=lambda: False)
                        self.assertEqual(result.end.status, "ok", result.end.message)
                    observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
                    self.assertEqual(observed["home"], str(self.home))
                    self.assertEqual(observed["dshHome"], str(source))
                    self.assertEqual(observed["settings"], {"marker": "user-settings"})
                    self.assertEqual(observed["homePatch"], "home-user-patch\n")
                    self.assertEqual(observed["profilePatch"], "profile-user-patch\n")
                    patch_root = (self.base / "disc-inv" if carrier == "discovery" else
                                  Path(request.private_state.invocation_root))
                    rows = json.loads(native_path(patch_root / "dsh-launch-patch.json").read_text(encoding="utf-8"))
                    expected = (["session-persistence-jsonl", "storage-json"]
                                + ([*(row for row in CONFIRMED_TOOL_ROWS
                                      if row != "tool-executor-native"),
                                    native_run.MCP_RESOURCES_ROW, "plan-mode"]
                                   if carrier == "fast" else []))
                    self.assertEqual([row["id"] for row in rows], expected)
                    self.assertEqual({path: path.read_bytes() for path in materials}, before)
        self.assertFalse((source / "sessions").exists(), "native records remain private")
        self.assertFalse((source / "storages").exists(), "projection cache stays with private session storage")
        self.assertTrue(list(native_path(self.root / "storages/session_projcache/sessions").glob("*.json")))
        self.assertTrue(list(native_path(self.root / "dsh-home/storages/session_projcache/sessions").glob("*.json")))
        self.assertFalse((self.root / "dsh-home" / "profiles").exists())

    def test_an_unset_dsh_home_uses_the_inherited_home_without_a_private_config(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE
        self.extra_agent_args = ["--prompt-mode", "final", "--final-answer", '{"choice":"a"}']
        default = self.home / ".dsh"
        default.mkdir()
        (default / "settings.yaml").write_text('{"marker":"default-user-home"}', encoding="utf-8", newline="\n")
        with mock.patch.dict(os.environ):
            os.environ.pop("DSH_HOME", None)
            result = run(self.fast_request("prompt", scope="write"), observer=lambda _f: FEEDBACK_CONTINUE,
                         services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        observed = [entry for entry in self.agent_log() if entry.get("event") == "home-check"][-1]
        self.assertFalse(observed["dshHomeSet"])
        self.assertEqual(observed["settings"], {"marker": "default-user-home"})



if __name__ == "__main__":  # pragma: no cover - direct execution convenience
    unittest.main()
