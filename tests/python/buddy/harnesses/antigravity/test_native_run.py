"""The antigravity run seam over a real process: the two carriers, end to end.

These cases drive :func:`hey_my_buddy.buddy.harnesses.antigravity.native_run.run` directly — the
fake ``agy`` spawned as a real child through the same ``launch_for`` seam the installed command
resolves through, a real frozen :class:`RunRequest`, the role's real observation rules and
session-service binding, and a :class:`RunResult` read back as facts. The micro task cases
deliver through the mounted stdio MCP carrier itself: the fake calls ``tools/call`` on the role's
own ``session_mcp`` subprocess, so every verified receipt is one the real carrier minted.
"""
from __future__ import annotations

import hashlib
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from buddy.harnesses.antigravity.support import AntigravityRunCase
from buddy.harnesses.snapshot_support import mount_snapshot
from hey_my_buddy.buddy.harnesses import run_contract
from hey_my_buddy.buddy.harnesses.acp import AcpCancelled, AcpClient, AcpConnectionClosed, AcpTimeout
from hey_my_buddy.buddy.harnesses.acp.connection import AcpConnection
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.buddy.harnesses.antigravity.native_run import CHECKPOINT_NAME, validate_checkpoint, validate_turn_provenance
from hey_my_buddy.buddy.roles import run_execution
from hey_my_buddy.buddy.roles.run_observers import FastCorrection, worker_observer
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol.tool_evidence import judge_tool_evidence, read_tool_calls
from hey_my_buddy.protocol.turn_checkpoint import input_hash

SCHEMA = {"type": "object", "properties": {"choice": {"type": "string", "enum": ["a"]}},
          "required": ["choice"], "additionalProperties": False}


def evidence(result, kind):
    reference = next(ref for ref in result.evidence_refs if ref.kind == kind)
    raw = native_path(Path(reference.location)).read_bytes()
    return reference, json.loads(raw)


class WorkerTurnTests(AntigravityRunCase):
    def test_the_worker_turn_delivers_through_the_single_underscore_mount(self):
        self.login()
        request, bound, mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNone(result.end.reason_code)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        session_id = result.native_identity.session_id
        self.assertTrue(session_id.startswith("conv-"), session_id)
        # An ACP prompt turn has no native turn identity, and none is claimed.
        self.assertIsNone(result.native_identity.turn_id)

        # The launch, the handshake, the three selectors, the one prompt and the close.
        self.assertEqual(self.methods(), [
            "initialize", "session/new", "session/set_config_option", "session/set_config_option",
            "session/set_config_option", "session/prompt", "session/close"])
        configured = [(entry["configId"], entry["value"]) for entry in self.agent_events("config-set")]
        self.assertEqual(configured, [("model", "gemini-4-pro"), ("thought_level", "high"), ("mode", "auto")])
        launch = self.agent_events("launch-face")[0]
        self.assertEqual(launch["flags"], ["--sandbox"])

        # The mount is the role's own stdio carrier, presented with one underscore.
        self.assertEqual(mount.finish_tool, f"mcp_{mount.server_name}_hey_my_buddy_finish_turn")
        self.assertEqual(mount.answer_tool, f"mcp_{mount.server_name}_hey_my_buddy_answer_inquiry")
        servers = self.agent_events("servers-mounted")[0]["servers"]
        self.assertEqual([row["name"] for row in servers], [mount.server_name])
        self.assertIn("hey_my_buddy_finish_turn", servers[0]["tools"])
        # The installed agent's extension probe is answered by a standard server and goes on.
        self.assertEqual(servers[0]["discoverProbe"], -32601)
        self.assertEqual([(row["tool"], row["refusal"]) for row in self.agent_events("mcp-result")],
                         [(mount.finish_tool, False)])
        # The fixture's own tripwire held: the user's real HOME never reached the agent.
        self.assertEqual(self.agent_events("home-check"), [
            {"event": "home-check", "ok": True, "home": str(self.home), "homeSet": True,
             "ts": self.agent_events("home-check")[0]["ts"]}])

        # The checked identity: the provider is the channel's, the model and thought level are
        # the session's own readbacks.
        checked = result.buddy.checked
        self.assertEqual((checked.provider.value, checked.provider.basis), ("antigravity", "catalog-validated"))
        self.assertEqual((checked.model.value, checked.model.basis), ("gemini-4-pro", "native-readback"))
        self.assertEqual((checked.effort.value, checked.effort.basis), ("high", "native-readback"))
        self.assertEqual(result.buddy.session_model, "gemini-4-pro")
        policy = result.effective_policy.tools.requested.value
        self.assertEqual(policy, {"mode": "auto", "sandboxLaunched": True, "sandboxAvailable": True,
                                  "dangerouslySkipPermissions": False})
        self.assertEqual(result.harness_version, "1.5.22")
        self.assertEqual(result.native_requests.permission_denials, 0)

        # Usage comes from the prompt responses alone, cache read and write kept apart.
        usage = result.usage.value
        self.assertEqual({key: usage[key] for key in (
            "inputTokens", "cacheReadTokens", "cacheWriteTokens", "reasoningOutputTokens", "outputTokens",
            "completeness", "source", "nativeRecords")},
            {"inputTokens": 1200 + 800 + 64, "cacheReadTokens": 800, "cacheWriteTokens": 64,
             "reasoningOutputTokens": 120, "outputTokens": 300, "completeness": "complete",
             "source": "antigravity/acp-session-prompt", "nativeRecords": 1})
        _, records = evidence(result, "antigravity-prompt-usage")
        self.assertEqual(records["records"][0]["totalTokens"], 1200 + 800 + 300)
        self.assertEqual(records["inputBasis"], "excludes-cached")

        # The ordered native evidence of the accepted finish.
        _, provenance = evidence(result, "turn-provenance")
        self.assertEqual(provenance, {
            "version": 1, "harness": "antigravity", "tool": "hey_my_buddy_finish_turn",
            "nativeTool": mount.finish_tool, "turnEnd": "completed", "stopReason": "end_turn",
            "rootSessionMatched": True, "nativeSessionId": session_id, "toolCallId": "call_finish_1",
            "receiptId": provenance["receiptId"], "receiptVerified": True,
            "callOrdinal": provenance["callOrdinal"], "resultOrdinal": provenance["resultOrdinal"],
            "settledOrdinal": provenance["settledOrdinal"], "sessionCloseOrdinal": provenance["sessionCloseOrdinal"],
            "nativeEventCount": result.native_event_count, "sessionClose": "acknowledged",
            "steeredPrompts": 0, "postFinishToolCalls": {"count": 0, "records": []}})
        self.assertLess(provenance["callOrdinal"], provenance["resultOrdinal"])
        self.assertLessEqual(provenance["resultOrdinal"], provenance["settledOrdinal"])
        self.assertLessEqual(provenance["settledOrdinal"], provenance["sessionCloseOrdinal"])
        self.assertEqual(len(provenance["receiptId"]), 32)
        record = {"sessionId": session_id, "resumeMode": "initial", "previousSessionId": None,
                  "provenance": provenance}
        self.assertIsNone(validate_turn_provenance(record))
        self.assertIsNotNone(validate_turn_provenance({**record, "provenance": {**provenance, "harness": "dsh"}}))
        self.assertIsNotNone(validate_turn_provenance({**record, "provenance": {**provenance, "receiptVerified": False}}))
        self.assertIsNotNone(validate_turn_provenance({**record, "provenance": {**provenance, "steeredPrompts": None}}))
        self.assertIsNotNone(validate_turn_provenance({**record, "sessionId": "another-session"}))
        reordered = {**provenance, "callOrdinal": provenance["resultOrdinal"] + 1}
        self.assertIsNotNone(validate_turn_provenance({**record, "provenance": reordered}))

        # The binding and the checkpoint the role reads back, and the resumable continuation.
        binding_path = Path(request.private_state.native_root) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")
        self.assertEqual(json.loads(native_path(binding_path).read_text(encoding="utf-8")), {
            "taskId": "task", "sessionId": session_id, "cwd": str(self.cwd),
            "buddy": {"provider": "antigravity", "model": "gemini-4-pro", "effort": "high"}})
        reference, checkpoint = evidence(result, "native-checkpoint")
        self.assertEqual(Path(reference.location).parts[-3:],
                         ("attempts", request.identity.attempt_id, CHECKPOINT_NAME))
        self.assertEqual(checkpoint, {
            "version": 1, "taskId": "task", "attemptId": request.identity.attempt_id, "generation": 1,
            "turnId": "turn-1", "inputSha256": request.identity.input_sha256, "sessionId": session_id,
            "nativeTurnStarted": True, "nativeTurnStatus": "completed", "bindingSaved": True,
            "eventSeq": checkpoint["eventSeq"]})
        turn_input = self.turn_input
        self.assertEqual(request.identity.input_sha256, input_hash(turn_input))
        payload = {"nativeCheckpoint": checkpoint, "sessionId": session_id,
                   "processState": {"shutdownConfirmed": True, "nativeExitCode": result.end.native_exit_code}}
        self.assertEqual(validate_checkpoint(payload, turn_input), checkpoint)
        self.assertIsNone(validate_checkpoint({**payload, "processState": {"shutdownConfirmed": False}}, turn_input))
        self.assertIsNone(validate_checkpoint({**payload, "nativeCheckpoint": {**checkpoint, "attemptId": "other"}},
                                              turn_input))
        self.assertIsNone(validate_checkpoint({**payload, "sessionId": "other"}, turn_input))
        # No native turn id is named for an ACP turn when the role reads the reports back.
        facts = run_execution._worker_facts(result, request)
        self.assertFalse(run_execution._worker_reports(result, facts))
        self.assertEqual(facts["nativeCheckpoint"], checkpoint)
        self.assertNotIn("nativeTurnId", facts)
        self.assertEqual(run_execution._turn_checkpoint(result, facts, turn_input), checkpoint)
        self.assertIs(result.continuation.resumable, True)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertEqual(result.stop_evidence.interrupt.requested, None)
        self.assertEqual(facts["nativeAttention"], {"requests": 0, "last": None})

        # The session record carries the turn's display content, not the bookkeeping kinds.
        lines = [json.loads(line) for line in native_path(request.session_record_path).read_text(
            encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(lines[0], {"projectionVersion": 1, "protocol": "acp", "protocolVersion": 1})
        events = [line["update"] for line in lines[1:] if isinstance(line.get("update"), dict)]
        kinds = [(event.get("sessionUpdate"), (event.get("_meta") or {}).get("reasoning")) for event in events
                 if event.get("sessionUpdate")]
        self.assertIn(("user_message_chunk", None), kinds)
        self.assertIn(("agent_thought_chunk", "text"), kinds)
        self.assertIn(("agent_message_chunk", None), kinds)
        tools = [event for event in events if event.get("sessionUpdate") == "tool_call"]
        # The display title is the agent's human summary; the kind follows the canonical
        # name, and a mounted MCP tool is no native category: it stays ``other`` and is kept.
        self.assertEqual([(tool["title"], tool["kind"]) for tool in tools],
                         [("File probe.txt", "read"), (f"Run {mount.finish_tool}", "other")])
        self.assertEqual(tools[0]["rawInput"], {"Path": str(self.cwd / "probe.txt")})
        self.assertEqual(tools[0]["locations"], [{"path": str(self.cwd / "probe.txt")}])
        # The agent announced the finish under a human summary: the canonical name beside it
        # is what matched, delivered and reached the facts and the activity.
        self.assertEqual([(frame["name"], frame["title"]) for frame in self.announced_tools()],
                         [("read_file", "File probe.txt"), (mount.finish_tool, f"Run {mount.finish_tool}")])
        self.assertEqual(provenance["nativeTool"], mount.finish_tool)
        self.assertEqual([fact["toolName"] for call in read_tool_calls(
            result.tool_evidence.value, state_dir=Path(request.private_state.state_dir))
            for fact in call["facts"]], ["read_file"])
        self.assertEqual(result.activity.value["toolName"], mount.finish_tool)
        self.assertNotIn("usage_update", {event.get("sessionUpdate") for event in events})
        self.assertNotIn("session_info_update", {event.get("sessionUpdate") for event in events})

    def test_a_model_without_thought_levels_sends_only_the_model(self):
        self.login()
        request, bound, _mount = self.worker_request(buddy={"provider": "antigravity",
                                                            "model": "gemini-pro-orchestrator", "effort": "default"})
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual([(entry["configId"], entry["value"]) for entry in self.agent_events("config-set")],
                         [("model", "gemini-pro-orchestrator"), ("mode", "auto")])
        self.assertEqual((result.buddy.checked.effort.value, result.buddy.checked.effort.basis),
                         ("default", "catalog-validated"))
        self.assertEqual((result.buddy.checked.model.value, result.buddy.checked.model.basis),
                         ("gemini-pro-orchestrator", "native-readback"))

    def test_an_undeclared_model_or_thought_level_refuses_before_any_prompt(self):
        self.login()
        for buddy, code in (({"provider": "antigravity", "model": "no-such-model", "effort": "high"}, "buddy-unavailable"),
                            ({"provider": "antigravity", "model": "gemini-4-pro", "effort": "max"}, "invalid-buddy"),
                            ({"provider": "openai", "model": "gemini-4-pro", "effort": "high"}, "invalid-buddy")):
            with self.subTest(buddy=buddy):
                request, bound, _mount = self.worker_request(buddy=buddy)
                result = native_run.run(request, observer=worker_observer, services=bound.services,
                                        cancelled=lambda: False)
                self.assertEqual(result.end.status, "error")
                self.assertEqual(result.end.reason_code, code, result.end.message)
                self.assertNotIn("session/prompt", self.methods())
                self.assertIs(result.model_responded, False)
                self.assertIs(result.native_request_sent, False)
                self.assertIs(result.buddy.checked.model, None)
                self.assertEqual(result.stop_evidence.native.group_state, "gone")
                self.assertIs(result.continuation.resumable, False)

    def test_a_model_readback_that_names_another_model_fails_before_any_prompt(self):
        self.login()
        self.extra_agent_args = ["--fact-case", "model-readback-mismatch"]
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        # The requested value never stands in a session that kept another model.
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "buddy-mismatch", result.end.message)
        self.assertNotIn("session/prompt", self.methods())
        self.assertIs(result.model_responded, False)
        self.assertIs(result.native_request_sent, False)
        self.assertIs(result.buddy.checked.model, None)
        self.assertIs(result.continuation.resumable, False)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_missing_effort_readback_leaves_the_checked_effort_unset(self):
        self.login()
        self.extra_agent_args = ["--fact-case", "effort-readback-unread"]
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIsNone(result.buddy.checked.effort)
        self.assertEqual(result.buddy.requested.effort, "high")

    def test_closed_connection_at_prompt_start_returns_transport_error(self):
        self.login()
        request, bound, _mount = self.worker_request()
        with mock.patch.object(AcpClient, "start_prompt", side_effect=AcpConnectionClosed("EOF")):
            result = native_run.run(request, observer=worker_observer, services=bound.services,
                                    cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "transport-error")
        self.assertIs(result.native_request_sent, False)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_unbounded_worker_budget_still_bounds_and_wires_control_requests(self):
        self.login()
        request, bound, _mount = self.worker_request(timeout=None)
        control_requests = {}
        send = AcpConnection.request

        def observe(connection, method, params, timeout, **kwargs):
            control_requests[method] = (timeout, kwargs["cancel"]())
            return send(connection, method, params, timeout, **kwargs)

        with mock.patch.object(AcpConnection, "request", observe):
            result = native_run.run(request, observer=worker_observer, services=bound.services,
                                    cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(control_requests, {
            "initialize": (native_run.INITIALIZE_TIMEOUT, False),
            "session/new": (native_run.SESSION_TIMEOUT, False),
            "session/set_config_option": (native_run.CONFIG_TIMEOUT, False),
            "session/close": (native_run.CLOSE_TIMEOUT, False),
        })

    def test_worker_can_cancel_while_initialize_waits_without_an_execution_deadline(self):
        self.extra_agent_args = ["--delay", "initialize:2"]
        request, bound, _mount = self.worker_request(timeout=None)
        cancelled = threading.Event()
        results = []
        thread = threading.Thread(target=lambda: results.append(native_run.run(
            request, observer=worker_observer, services=bound.services, cancelled=cancelled.is_set)))
        thread.start()
        try:
            self.assertTrue(self.wait_for(lambda: "initialize" in self.methods()))
        finally:
            cancelled.set()
            thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].end.reason_code, "cancelled")
        self.assertNotIn("session/new", self.methods())
        self.assertEqual(results[0].stop_evidence.native.group_state, "gone")

    def test_control_timeout_is_distinct_from_the_overall_deadline_and_cancel(self):
        for failure, deadline, expected in (
                (AcpTimeout, float("inf"), "harness-unavailable"),
                (AcpTimeout, 0, "deadline"),
                (AcpCancelled, float("inf"), "cancelled")):
            with self.subTest(expected=expected):
                request, bound, _mount = self.worker_request(timeout=None)
                with mock.patch.object(AcpClient, "initialize", side_effect=failure), \
                        mock.patch.object(native_run, "execution_deadline", return_value=deadline):
                    result = native_run.run(request, observer=worker_observer, services=bound.services,
                                            cancelled=lambda: False)
                self.assertEqual(result.end.reason_code, expected)
                self.assertNotIn("session/prompt", self.methods())
                self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_a_turn_without_an_accepted_finish_fails_and_names_the_reason(self):
        self.login()
        for scenario, code in (("no-finish", "missing-finish"), ("finish-fail-then-retry", None)):
            with self.subTest(scenario=scenario):
                self.scenario = scenario
                request, bound, _mount = self.worker_request()
                result = native_run.run(request, observer=worker_observer, services=bound.services,
                                        cancelled=lambda: False)
                if code is None:
                    # A native tool failure keeps the turn alive for the root's corrected retry.
                    self.assertEqual(result.end.status, "ok", result.end.message)
                    self.assertEqual(result.value.parsed.value["disposition"], "completed")
                    self.assertEqual([(row["event"], row["callId"]) for row in self.agent_events("finish-failed")],
                                     [("finish-failed", "call_finish_1")])
                    self.assertIs(result.continuation.resumable, True)
                else:
                    self.assertEqual(result.end.status, "error")
                    self.assertEqual(result.end.reason_code, code)
                    self.assertIsNone(result.value)
                    self.assertIs(result.continuation.resumable, False)
                    # The native turn did run and ended; only the delivery is missing.
                    self.assertIs(result.model_responded, True)
                    self.assertEqual(result.usage.value["completeness"], "partial")
                self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_a_turn_that_only_opens_and_stops_never_claims_a_model_start(self):
        """The ``used: 0`` usage update and the session-info update are not a start."""
        self.login()
        self.extra_agent_args = ["--stop-reason", "max_tokens"]
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "native-max-tokens")
        self.assertIs(result.model_responded, False)
        self.assertIs(result.native_request_sent, True)
        self.assertIsNone(result.native_admission_error)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_an_unread_stop_reason_is_an_unknown_end_never_a_completed_turn(self):
        self.login()
        self.extra_agent_args = ["--stop-reason-unread"]
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "unknown")
        self.assertEqual(result.end.reason_code, "native-stop-reason-unread")
        self.assertIsNone(result.value)
        self.assertIs(result.continuation.resumable, False)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_the_session_record_and_the_user_store_are_never_read_for_usage(self):
        self.login()
        request, bound, _mount = self.worker_request()
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        # The synthetic user store holds the conversation the fake wrote; nothing under the
        # invocation root was read from it, and the usage evidence names its own source.
        conversation = next((self.store / "conversations").glob("*.json"))
        self.assertTrue(conversation.is_file())
        reference, records = evidence(result, "antigravity-prompt-usage")
        self.assertEqual(reference.location, str(Path(request.private_state.invocation_root) / "antigravity-prompt-usage.json"))
        self.assertEqual(reference.sha256, hashlib.sha256(native_path(Path(reference.location)).read_bytes()).hexdigest())
        self.assertEqual(records["source"], "antigravity/acp-session-prompt")
        self.assertNotIn(str(self.store), canonical_json(records))


class FinalMessageCarrierTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.login()
        self.prompt_mode = "final"

    def test_the_fast_call_mounts_the_snapshot_service_under_its_single_underscore_name(self):
        self.extra_agent_args = ["--final-answer", '{"choice":"a"}']
        request = mount_snapshot(self.fast_request("Choose a buddy", scope="none"))
        result = native_run.run(request, observer=lambda _facts: run_contract.FEEDBACK_CONTINUE,
                                services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertEqual(result.value.correction_count, 0)
        self.assertEqual(self.agent_events("launch-face", run=0)[0]["flags"], [])
        self.assertEqual([(entry["configId"], entry["value"]) for entry in self.agent_events("config-set", run=0)],
                         [("model", "gemini-4-pro"), ("thought_level", "high"), ("mode", "default")])
        policy = result.effective_policy.tools.requested.value
        self.assertEqual(policy, {"mode": "default", "sandboxLaunched": False, "dangerouslySkipPermissions": False})
        # No session service is mounted on the value carrier; the snapshot service is.
        servers = self.agent_events("servers-mounted", run=0)[0]["servers"]
        self.assertEqual([row["name"] for row in servers], ["hey_my_buddy_snapshot"])
        self.assertNotIn("mcp_hey_my_buddy_snapshot_hey_my_buddy_finish_turn",
                         [row["tool"] for row in self.agent_events("mcp-result", run=0)])
        # The snapshot calls were announced under human summaries and are verified against
        # the signed ledger under the `_` separator by their canonical names.
        self.assertEqual([(frame["name"], frame["title"]) for frame in self.announced_tools(run=0)],
                         [("mcp_hey_my_buddy_snapshot_query_task", "Run mcp_hey_my_buddy_snapshot_query_task")] * 2)
        tools = result.tool_evidence.value
        self.assertIsNone(judge_tool_evidence(tools, "none", state_dir=Path(request.private_state.state_dir)))
        # Every call of this turn is one the mounted service verified in both directions.
        calls = list(read_tool_calls(tools, state_dir=Path(request.private_state.state_dir)))
        self.assertEqual(len(calls), 2)
        self.assertEqual({call["sessionServiceVerified"] for call in calls}, {True})
        self.assertEqual({call["outcome"] for call in calls}, {"success", "failure"})
        self.assertEqual({tuple(call["categories"]) for call in calls}, {("other",)})
        coverage = next(ref for ref in result.evidence_refs if ref.kind == "snapshot-coverage")
        self.assertEqual(coverage.sha256, hashlib.sha256(native_path(Path(coverage.location)).read_bytes()).hexdigest())
        self.assertEqual(len(json.loads(native_path(Path(coverage.location)).read_text(encoding="utf-8"))), 1)
        # Nothing asked for permission: the none scope mounts the snapshot service alone.
        self.assertEqual(result.native_requests.permission_denials, 0)
        self.assertEqual(result.tool_evidence.value["toolCalls"], 2)
        self.assertEqual(result.usage.value["nativeRecords"], 1)
        self.assertIsNone(result.continuation)
        # Ephemeral Router call cleans up its own conversation after confirmed stop.
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])

    def test_a_correction_is_the_next_prompt_on_the_same_native_session(self):
        self.extra_agent_args = ["--final-answer", "not json", "--final-answer", '{"choice":"a"}']
        request = mount_snapshot(self.fast_request("Choose a buddy", scope="none"))
        correction = FastCorrection(SCHEMA, request.input_text)
        result = native_run.run(request, observer=correction.observer, services=None,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.raw, '{"choice":"a"}')
        self.assertEqual(result.value.correction_count, 1)
        self.assertEqual(self.methods(run=0).count("session/new"), 1)
        self.assertEqual(self.methods(run=0).count("session/prompt"), 2)
        self.assertEqual(self.methods(run=0).count("session/close"), 1)
        # Both prompts' usage counts toward the attempt.
        self.assertEqual(result.usage.value["nativeRecords"], 2)
        self.assertEqual(result.usage.value["inputTokens"], 2 * (1200 + 800 + 64))
        starts = self.agent_events("turn-start", run=0)
        self.assertEqual([(row["sessionId"], row["ordinal"]) for row in starts],
                         [(starts[0]["sessionId"], 1), (starts[0]["sessionId"], 2)])

    def test_a_protocol_fault_makes_settled_router_tool_evidence_incomplete(self):
        self.extra_agent_args = ["--garbage-on", "session/prompt"]
        request = self.fast_request("Choose a buddy")
        result = native_run.run(request, observer=lambda _: run_contract.FEEDBACK_CONTINUE, services=None,
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIs(result.tool_evidence.value["streamComplete"], False)

    def test_shutdown_without_observed_eof_makes_router_tool_evidence_incomplete(self):
        request = self.fast_request("Choose a buddy")
        shutdown = AcpClient.shutdown

        def stop_without_eof(client, **kwargs):
            stop = shutdown(client, **kwargs)
            client.connection.eof.clear()
            return stop

        with mock.patch.object(AcpClient, "shutdown", stop_without_eof):
            result = native_run.run(request, observer=lambda _: run_contract.FEEDBACK_CONTINUE, services=None,
                                    cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertIs(result.tool_evidence.value["streamComplete"], False)

    def test_a_review_run_reads_and_queries_the_frozen_data_under_the_default_mode(self):
        self.scenario = "permissions"
        self.extra_agent_args = ["--final-answer", '{"choice":"a"}']
        request = mount_snapshot(self.fast_request("Review the routing", scope="read"))
        result = native_run.run(request, observer=lambda _facts: run_contract.FEEDBACK_CONTINUE,
                                services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"mode": "default", "sandboxLaunched": False, "dangerouslySkipPermissions": False})
        self.assertEqual([(entry["configId"], entry["value"]) for entry in self.agent_events("config-set", run=0)],
                         [("model", "gemini-4-pro"), ("thought_level", "high"), ("mode", "default")])
        # The inside write, the command and the outside write each asked and were refused.
        refused = [row for row in self.agent_events("native-tool", run=0) if not row["allowed"]]
        self.assertEqual([row["name"] for row in refused], ["write_file", "run_command", "write_file"])
        # The agent's own frames carry human summaries beside the canonical names.
        # (``--permission-path`` keeps the shared fixture's default, ``/outside/native.txt``.)
        self.assertEqual([row["title"] for row in self.agent_events("native-tool", run=0)],
                         ["File inside.txt", "echo inside", "File native.txt"])
        self.assertEqual(result.native_requests.permission_denials, 3)
        self.assertEqual(result.native_requests.unsupported_requests, 0)
        # The canonical names reached the tool facts and the activity; the command line did not.
        tools = result.tool_evidence.value
        calls = list(read_tool_calls(tools, state_dir=Path(request.private_state.state_dir)))
        self.assertEqual(sorted({fact["toolName"] for call in calls for fact in call["facts"]}),
                         ["mcp_hey_my_buddy_snapshot_query_task", "run_command", "write_file"])
        self.assertEqual(result.activity.value["toolName"], "mcp_hey_my_buddy_snapshot_query_task")
        self.assertNotIn("echo inside", canonical_json(result.activity.value))
        # The snapshot calls were verified; the judge still refuses the turn, because a
        # Router at the read scope may not reach for an editing tool at all.
        self.assertEqual(len(calls), 5)
        self.assertEqual(sum(call["sessionServiceVerified"] for call in calls), 2)
        self.assertEqual({call["outcome"] for call in calls if not call["sessionServiceVerified"]}, {"failure"})
        self.assertEqual(judge_tool_evidence(tools, "read", state_dir=Path(request.private_state.state_dir)),
                         "router-tools-forbidden")
        self.assertEqual(judge_tool_evidence(tools, "none", state_dir=Path(request.private_state.state_dir)),
                         "router-tools-forbidden")

    def test_a_fast_turn_whose_model_reaches_for_a_native_tool_is_judged_forbidden(self):
        """The none scope is a convention for this harness; the judge is what holds it."""
        self.scenario = "permissions"
        self.extra_agent_args = ["--final-answer", '{"choice":"a"}']
        request = mount_snapshot(self.fast_request("Choose a buddy", scope="none"))
        result = native_run.run(request, observer=lambda _facts: run_contract.FEEDBACK_CONTINUE,
                                services=None, cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        refused = [row for row in self.agent_events("native-tool", run=0) if not row["allowed"]]
        self.assertEqual([row["name"] for row in refused], ["write_file", "run_command", "write_file"])
        self.assertEqual(result.native_requests.permission_denials, 3)
        self.assertEqual(judge_tool_evidence(result.tool_evidence.value, "none",
                                             state_dir=Path(request.private_state.state_dir)),
                         "router-tools-forbidden")


if __name__ == "__main__":
    unittest.main()
