"""The Antigravity native-shape projection: the start guard, tool names and the permission policy.

No process and no model call: these cases pin the pure rules the driver relies on. Every tool
frame here has the shape of the installed agent (Antigravity CLI 1.5.22, raw frames observed on
2026-12-03): the canonical tool name in ``name``, a human summary of different text in ``title``
and, for a file tool, the target as the PascalCase ``Path`` of the raw input and again as the
lowercase ``path`` of each location.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path

from hey_my_buddy.buddy.harnesses.antigravity import native_run, protocol
from hey_my_buddy.buddy.harnesses.antigravity.native_run import prepare_session_service
from hey_my_buddy.buddy.harnesses.antigravity.protocol import (
    ALLOWED, HARNESS, MCP_SEPARATOR, UPDATE_KINDS, WRITE_TOOLS,
    AntigravityPermissionPolicy, NativeError, RootTurnEvidence, model_responded, text_blocks,
)
from hey_my_buddy.buddy.harnesses.session_receipts import ReceiptError
from hey_my_buddy.buddy.roles import worker_services
from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.protocol.turn_output import validate_outcome

SERVER = "hey_my_buddy_0123456789abcdef"
FINISH = f"mcp_{SERVER}_hey_my_buddy_finish_turn"
ANSWER = f"mcp_{SERVER}_hey_my_buddy_answer_inquiry"

ALLOWED_OUTCOME = {"outcome": "selected", "optionId": "allow"}

#: A completed outcome that carries a Host action: the finish tool's signed refusal.
INVALID_OUTCOME = {"disposition": "completed", "summary": "done", "needed": "a completed turn needs no action"}
COMPLETED_OUTCOME = {"disposition": "completed", "summary": "done", "needed": None}


def update(session_update, **fields):
    return {"sessionUpdate": session_update, **fields}


def message(session_id, update_value):
    return {"jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": session_id, "update": update_value}}


def human_title(name: str) -> str:
    """A human summary of the kind the installed agent writes in ``title``: never the tool name."""
    return "echo hi" if name == "run_command" else f"File {name}.txt"


def permission(name, call_id="call-1", *, raw=None, locations=None, options=None, session_id="session-1",
               title=None):
    tool_call = {"toolCallId": call_id, "kind": "other", "name": name,
                 "title": human_title(name) if title is None else title,
                 "rawInput": raw if raw is not None else {}}
    if locations is not None:
        tool_call["locations"] = locations
    return {"sessionId": session_id, "toolCall": tool_call,
            "options": options if options is not None else [
                {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                {"optionId": "reject", "kind": "reject_once", "name": "Reject"}]}


def refused(outcome):
    """The shared rule's refusal: the agent's own reject option, or its cancellation."""
    return outcome == {"outcome": "cancelled"} or (
        outcome.get("outcome") == "selected" and outcome.get("optionId") == "reject")


class StartGuardTests(unittest.TestCase):
    def test_the_signals_a_turn_opens_with_never_mean_the_model_started(self):
        """Antigravity CLI 1.5.22 opens every turn with these before the model runs."""
        for value in (update("usage_update", used=0, size=1000000),
                      update("session_info_update", title="a title"),
                      update("config_option_update", id="mode", value="default"),
                      update("available_commands_update", availableCommands=[]),
                      update("current_mode_update", currentModeId="default"),
                      update("user_message_chunk", content={"type": "text", "text": "the prompt"})):
            with self.subTest(value=value):
                self.assertFalse(model_responded(value))

    def test_only_content_tool_plan_or_positive_usage_counts_as_a_start(self):
        for value in (update("agent_message_chunk", content={"type": "text", "text": "working"}),
                      update("agent_thought_chunk", content={"type": "text", "text": "thinking"}),
                      update("tool_call", toolCallId="call-1", name="read_file", title="File a.txt",
                             status="in_progress"),
                      update("tool_call_update", toolCallId="call-1", status="completed"),
                      update("plan", entries=[{"content": "finish", "status": "pending", "priority": "high"}]),
                      update("usage_update", used=12, size=1000000),
                      update("usage_update", used=0, outputTokens=3),
                      update("usage_update", used=0, reasoningTokens=1)):
            with self.subTest(value=value):
                self.assertTrue(model_responded(value))

    def test_an_unreadable_update_is_never_a_start(self):
        for value in ({}, update("tool_call", name="read_file", title="File a.txt"),
                      update("tool_call_update", status="completed"),
                      update("agent_message_chunk", content={"type": "text", "text": ""}),
                      update("agent_message_chunk", content="plain"),
                      update("agent_thought_chunk", content={"type": "image", "data": "x"}),
                      update("plan", entries="later"), update("plan"),
                      update("usage_update", used="5"), update("usage_update", used=-1, size=1),
                      update("usage_update", used=0, outputTokens=0, reasoningTokens=0),
                      update("future_kind", used=99)):
            with self.subTest(value=value):
                self.assertFalse(model_responded(value))

    def test_the_declared_kinds_are_the_public_ones_and_the_sessions_own_bookkeeping(self):
        self.assertEqual(HARNESS, "antigravity")
        self.assertEqual(MCP_SEPARATOR, "_")
        self.assertEqual(set(UPDATE_KINDS), {
            "user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call",
            "tool_call_update", "plan", "available_commands_update", "current_mode_update",
            "usage_update", "session_info_update", "config_option_update"})

    def test_text_blocks_reduce_only_text(self):
        self.assertEqual(text_blocks({"type": "text", "text": "a"}), ["a"])
        self.assertEqual(text_blocks([{"type": "content", "content": {"type": "text", "text": "b"}},
                                      {"type": "diff", "path": "x", "newText": "c"},
                                      {"type": "text", "text": ""}, "plain", None]), ["b", ""])
        self.assertEqual(text_blocks(None), [])


class PermissionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "inside.txt").write_text("before", encoding="utf-8")
        self.policy = AntigravityPermissionPolicy()

    def test_an_unarmed_policy_refuses_everything_and_counts_it(self):
        outcome, basis = self.policy.decide(permission(FINISH), operation="test")
        self.assertTrue(refused(outcome))
        self.assertEqual(basis, "reject_once")
        self.assertEqual((self.policy.allowances, self.policy.refusals), (0, 1))
        # Without a reject option the agent's own cancellation is the refusal.
        self.assertEqual(self.policy.decide(permission(FINISH, options=[]), operation="test"),
                         ({"outcome": "cancelled"}, "no reject-kind option; unknown kinds are never selected"))

    def test_a_mounted_tool_is_allowed_only_through_the_agents_allow_once_option(self):
        self.policy.arm(tools=(FINISH,))
        outcome, basis = self.policy.decide(permission(FINISH), operation="test")
        self.assertEqual((outcome, basis), (ALLOWED_OUTCOME, ALLOWED))
        # An allowance the agent would keep in the user's own settings is never selected.
        self.assertTrue(refused(self.policy.decide(permission(FINISH, options=[
            {"optionId": "always", "kind": "allow_always", "name": "Always"}]), operation="test")[0]))
        self.assertTrue(refused(self.policy.decide(permission(FINISH, options=[
            {"optionId": "weird", "kind": "future-kind", "name": "Future"}]), operation="test")[0]))
        # Another mounted server's tool is not this run's mount.
        self.assertTrue(refused(self.policy.decide(permission(f"mcp_{SERVER}_hey_my_buddy_answer_inquiry"),
                                                  operation="test")[0]))
        self.assertTrue(refused(self.policy.decide(permission("mcp_other_server_tool"), operation="test")[0]))
        self.assertEqual((self.policy.allowances, self.policy.refusals), (1, 4))

    def test_read_tools_are_this_levels_business_and_writes_commands_and_mcp_are_refused(self):
        self.policy.arm(tools=(FINISH, ANSWER))
        for name in ("read_file", "write_file", "edit_file", "run_command", "search_web", "Task"):
            with self.subTest(name=name):
                self.assertTrue(refused(self.policy.decide(permission(name), operation="test")[0]))
        self.assertEqual((self.policy.allowances, self.policy.refusals), (0, 6))

    def test_the_human_title_never_decides_a_permission(self):
        self.policy.arm(tools=(FINISH,), commands=True, writes=True, cwd=str(self.workspace))
        outside, inside = [{"path": "/outside.txt"}], [{"path": "inside.txt"}]
        for name, raw, locations, title, allowed in (
                # A call this level refuses stays refused under a permitted tool's name as its summary.
                ("search_web", {"Query": "x"}, None, "run_command", False),
                ("search_web", {"Query": "x"}, None, FINISH, False),
                ("write_file", {"Path": "/outside.txt"}, outside, FINISH, False),
                ("write_file", {"Path": "/outside.txt"}, outside, "run_command", False),
                # A call this level permits stays permitted under a refused tool's name as its summary.
                (FINISH, {}, None, "search_web", True),
                ("run_command", {"CommandLine": "echo inside"}, None, FINISH, True),
                ("write_file", {"Path": "inside.txt"}, inside, "search_web", True)):
            with self.subTest(name=name, title=title):
                outcome = self.policy.decide(permission(name, raw=raw, locations=locations, title=title),
                                             operation="test")[0]
                self.assertEqual(outcome == ALLOWED_OUTCOME, allowed, (name, title, outcome))
        # A request without a name is refused whatever its summary says.
        unnamed = permission(FINISH)
        unnamed["toolCall"].pop("name")
        self.assertTrue(refused(self.policy.decide(unnamed, operation="test")[0]))
        self.assertEqual((self.policy.allowances, self.policy.refusals), (3, 5))

    def test_the_accept_edits_fallback_admits_commands_and_workspace_writes_only(self):
        self.policy.arm(tools=(FINISH,), commands=True, writes=True, cwd=str(self.workspace))
        nested = str(self.workspace / "nested" / "new.txt")
        for name, raw, locations in (
                ("run_command", {"CommandLine": "echo inside", "WaitMsBeforeAsync": 5000,
                                 "toolSummary": "Echo inside"}, None),
                ("write_file", {"Path": "inside.txt"}, [{"path": "inside.txt"}]),
                ("write_file", {"Content": "after", "Path": nested}, [{"path": nested}]),
                ("edit_file", {"Path": "./inside.txt", "Replacement": "after", "Target": "before"},
                 [{"path": "./inside.txt"}]),
                # A multi-file editor repeats every target in its locations.
                ("multi_edit_file", {"Path": "inside.txt"}, [{"path": "inside.txt"}, {"path": "nested/new.txt"}]),
                (FINISH, {}, None)):
            with self.subTest(name=name, raw=raw):
                self.assertEqual(self.policy.decide(permission(name, raw=raw, locations=locations),
                                                    operation="test")[0], ALLOWED_OUTCOME)
        sibling = str(self.workspace.parent / "sibling.txt")
        for name, raw, locations in (
                ("write_file", {"Path": "../outside.txt"}, [{"path": "../outside.txt"}]),
                ("write_file", {"Path": "/outside/workspace.txt"}, [{"path": "/outside/workspace.txt"}]),
                # One target outside refuses the whole call, whichever of the two names it.
                ("write_file", {"Path": "inside.txt"}, [{"path": "inside.txt"}, {"path": "/outside.txt"}]),
                ("write_file", {"Path": "/outside.txt"}, [{"path": "inside.txt"}]),
                ("edit_file", {"Path": sibling}, [{"path": sibling}]),
                # The target is named twice, each time as a non-empty string.
                ("write_file", {}, [{"path": "inside.txt"}]),
                ("write_file", {}, [{"path": "inside.txt"}, {"path": "nested/new.txt"}]),
                ("write_file", {"Path": "inside.txt"}, [{"path": "inside.txt"}, None]),
                ("write_file", {"Path": "inside.txt"}, None),
                ("write_file", {"Path": "inside.txt"}, []),
                ("write_file", {"Path": "inside.txt"}, [{}]),
                ("write_file", {"Path": "inside.txt"}, [{"path": ""}]),
                ("write_file", {"Path": 7}, [{"path": "inside.txt"}]),
                ("write_file", {"Path": ""}, [{"path": "inside.txt"}]),
                ("write_file", None, [{"path": "inside.txt"}]),
                # The lowercase spelling alone is not the declared input.
                ("write_file", {"path": "inside.txt"}, [{"path": "inside.txt"}]),
                ("search_web", {"Query": "x"}, None)):
            with self.subTest(name=name, raw=raw, locations=locations):
                outcome = self.policy.decide(permission(name, raw=raw, locations=locations), operation="test")[0]
                self.assertTrue(refused(outcome), (name, raw, locations, outcome))
        self.assertEqual((self.policy.allowances, self.policy.refusals), (6, 17))

    def test_a_symlink_that_leaves_the_workspace_is_outside(self):
        target = self.root / "linked-target.txt"
        target.write_text("target", encoding="utf-8")
        try:
            (self.workspace / "link.txt").symlink_to(target)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest("Windows requires symlink privilege")
            raise
        self.policy.arm(tools=(), commands=True, writes=True, cwd=str(self.workspace))
        self.assertTrue(refused(self.policy.decide(permission(
            "write_file", raw={"Path": "link.txt"}, locations=[{"path": "link.txt"}]), operation="test")[0]))

    def test_the_auto_mode_admits_the_mounted_tools_alone_and_full_admits_everything(self):
        self.policy.arm(tools=(FINISH,))
        self.assertTrue(refused(self.policy.decide(permission("run_command"), operation="test")[0]))
        self.policy.allow_everything()
        for name in ("run_command", "write_file", "search_web", "Task", "mcp_other_tool"):
            with self.subTest(name=name):
                self.assertEqual(self.policy.decide(permission(name), operation="test")[0], ALLOWED_OUTCOME)
        self.assertEqual((self.policy.allowances, self.policy.refusals), (5, 1))

    def test_a_malformed_request_is_refused_by_the_shared_rule_even_under_full(self):
        self.policy.allow_everything()
        for params in ("text", {"sessionId": "s", "toolCall": ["bad"], "options": 3},
                       {"sessionId": "s", "toolCall": {"name": FINISH}, "options": 4},
                       {"sessionId": "s", "toolCall": {"name": FINISH, "title": 7}, "options": [
                           {"optionId": "allow", "kind": "allow_once"}]},
                       {"sessionId": "s", "toolCall": {"name": FINISH}, "options": [{"kind": "allow_once"}]},
                       {"sessionId": "s", "toolCall": {"name": FINISH},
                        "options": [{"optionId": "always", "kind": "allow_always"}]}):
            with self.subTest(params=params):
                outcome, basis = self.policy.decide(params, operation="test")
                self.assertTrue(refused(outcome), outcome)
                self.assertNotEqual(basis, ALLOWED)
        self.assertEqual((self.policy.allowances, self.policy.refusals), (0, 6))

    def test_the_write_tools_are_the_native_file_editors(self):
        self.assertEqual(set(WRITE_TOOLS), {"write_file", "edit_file", "multi_edit_file"})


class RootTurnEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.identity = {"taskId": "task", "attemptId": "attempt-" + uuid.uuid4().hex[:8],
                         "generation": 1, "turnId": "turn-1"}
        self.turn_input = {"version": 3, **self.identity, "context": {}}
        self.mount = prepare_session_service(
            invocation_root=self.root, identity=self.identity, input_sha256=input_hash(self.turn_input),
            attention_path=self.root / "attention.json", session_tools=worker_services.session_tools(checkpoint=False),
            completion_tool="hey_my_buddy_finish_turn")
        self.session_id = "conv-fixture-1"

    def evidence(self):
        return RootTurnEvidence(self.session_id, self.mount.finish_tool, self.mount.bridge,
                                answer_name=self.mount.answer_tool, validate_outcome=validate_outcome,
                                mounted_tools=self.mount.bare_tools)

    def call(self, name, arguments):
        return worker_services.call_session_tool(name, arguments, self.mount.bridge)

    def finish_call(self, evidence, call_id="call-finish", ordinal=1, *, name=None, title=None):
        name = self.mount.finish_tool if name is None else name
        evidence.observe(message(self.session_id, update(
            "tool_call", toolCallId=call_id, name=name,
            title=f"Run {name}" if title is None else title, status="in_progress")), ordinal)

    def result(self, evidence, call_id, status, text, ordinal):
        evidence.observe(message(self.session_id, update(
            "tool_call_update", toolCallId=call_id, status=status,
            content=[{"type": "content", "content": {"type": "text", "text": text}}])), ordinal)

    def test_a_forged_receipt_under_the_single_underscore_name_fails_verification(self):
        for forged in (json.dumps({"receiptId": "f" * 32}),
                       "plain prose claiming completion",
                       json.dumps({"receiptId": "f" * 32, "outcome": {}, "signature": "00"})):
            with self.subTest(forged=forged):
                evidence = self.evidence()
                self.finish_call(evidence)
                with self.assertRaises(ReceiptError):
                    self.result(evidence, "call-finish", "completed", forged, 2)

    def test_a_foreign_session_or_a_foreign_tool_name_counts_for_nothing(self):
        evidence = self.evidence()
        evidence.observe({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "another-session", "update": update(
                "tool_call", toolCallId="call-foreign", name=self.mount.finish_tool,
                title=f"Run {self.mount.finish_tool}", status="in_progress")}}, 1)
        # The double-underscore spelling of another harness is not this run's tool.
        evidence.observe(message(self.session_id, update(
            "tool_call", toolCallId="call-double", name=f"mcp__{SERVER}__hey_my_buddy_finish_turn",
            title="Run mcp__hey_my_buddy__finish_turn", status="in_progress")), 2)
        self.assertIsNone(evidence.call_id)
        self.assertFalse(evidence.finishing)
        self.assertEqual(evidence.post_finish_calls, [])

    def test_the_human_title_never_matches_a_session_tool(self):
        evidence = self.evidence()
        # A native call whose summary spells the finish tool's name is not a finish call.
        evidence.observe(message(self.session_id, update(
            "tool_call", toolCallId="call-native", name="run_command", title=self.mount.finish_tool,
            status="in_progress")), 1)
        self.assertIsNone(evidence.call_id)
        self.assertFalse(evidence.finishing)
        # The finish tool is matched by its name under any summary.
        self.finish_call(evidence, call_id="call-finish", ordinal=2, title="File outcome.json")
        self.assertEqual(evidence.call_id, "call-finish")
        # A frame without a name is no finish call whatever its summary says.
        evidence.observe(message(self.session_id, update(
            "tool_call", toolCallId="call-unnamed", title=self.mount.finish_tool, status="in_progress")), 3)
        self.assertEqual(evidence.call_id, "call-finish")
        self.assertNotIn("call-unnamed", evidence.post_finish_calls)

    def test_a_real_signed_refusal_is_verified_and_keeps_the_turn_alive_for_a_retry(self):
        evidence = self.evidence()
        self.finish_call(evidence)
        refused = self.call("hey_my_buddy_finish_turn", INVALID_OUTCOME)
        self.assertIn("tool-refusal", refused["content"][0]["text"])
        self.result(evidence, "call-finish", "completed", refused["content"][0]["text"], 2)
        self.assertTrue(evidence.finish_failed)
        self.assertIsNone(evidence.receipt)
        # The failed call's identity is free for the root's corrected retry.
        self.assertIsNone(evidence.call_id)
        self.assertIn("call-finish", evidence.verified_delivery_calls)
        with self.assertRaises(NativeError) as caught:
            evidence.settle(3, "end_turn")
        self.assertEqual(caught.exception.code, "finish-tool-failed")

    def test_a_tampered_refusal_envelope_fails_verification(self):
        evidence = self.evidence()
        self.finish_call(evidence)
        envelope = json.loads(self.call("hey_my_buddy_finish_turn", INVALID_OUTCOME)["content"][0]["text"])
        envelope["reason"] = "forged-reason"
        with self.assertRaises(ReceiptError):
            self.result(evidence, "call-finish", "completed", json.dumps(envelope), 2)

    def test_the_accepted_receipt_fixes_the_turn_and_provenance_is_ordered(self):
        accepted = self.call("hey_my_buddy_finish_turn", COMPLETED_OUTCOME)["content"][0]["text"]
        self.assertEqual(len(json.loads(accepted)["receiptId"]), 32)
        evidence = self.evidence()
        self.finish_call(evidence, ordinal=4)
        self.result(evidence, "call-finish", "completed", accepted, 5)
        self.assertTrue(evidence.finishing)
        # A later root call is a retained fact, never a second result.
        evidence.observe(message(self.session_id, update(
            "tool_call", toolCallId="call-after", name="run_command", title="echo done",
            status="in_progress")), 6)
        self.assertEqual(evidence.post_finish_calls, [{"toolName": "run_command", "toolCallId": "call-after"}])
        evidence.settle(7, "end_turn")
        provenance = evidence.provenance(close_ordinal=8, event_count=9, steered_prompts=1)
        self.assertEqual((provenance["callOrdinal"], provenance["resultOrdinal"], provenance["settledOrdinal"],
                          provenance["sessionCloseOrdinal"]), (4, 5, 7, 8))
        self.assertEqual((provenance["harness"], provenance["tool"], provenance["nativeTool"],
                          provenance["steeredPrompts"]),
                         ("antigravity", "hey_my_buddy_finish_turn", self.mount.finish_tool, 1))
        self.assertNotIn("nativeTurnId", provenance)

    def test_a_failed_finish_result_is_a_retryable_failure(self):
        evidence = self.evidence()
        self.finish_call(evidence)
        evidence.observe(message(self.session_id, update(
            "tool_call_update", toolCallId="call-finish", status="failed")), 2)
        self.assertTrue(evidence.finish_failed)
        self.assertIsNone(evidence.receipt)
        self.assertIsNone(evidence.call_id)
        with self.assertRaises(NativeError) as caught:
            evidence.settle(3, "end_turn")
        self.assertEqual(caught.exception.code, "finish-tool-failed")


class ToolFactsTests(unittest.TestCase):
    def test_tool_facts_name_the_mounted_tools_with_the_single_underscore_separator(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binding = {"harness": HARNESS, "taskId": "task", "attemptId": "attempt", "generation": 1}
        facts = protocol.AntigravityToolFacts(binding, state_dir=state, session_tools=(FINISH,))
        facts.add_root("session-1")
        facts.observe(message("session-1", update(
            "tool_call", toolCallId="call-1", name="read_file", title="File a", status="in_progress",
            rawInput={"Path": "a"}, locations=[{"path": "a"}])))
        facts.observe(message("session-1", update(
            "tool_call_update", toolCallId="call-1", name="read_file", title="File a",
            status="completed", rawOutput="text")))
        facts.observe(message("session-1", update(
            "tool_call", toolCallId="call-2", name=FINISH, title=f"Run {FINISH}", status="in_progress",
            rawInput={"disposition": "completed"})))
        facts.observe(message("session-1", update(
            "tool_call_update", toolCallId="call-2", status="completed", rawOutput="{}", rawInput={})))
        # A native call whose summary spells the mounted tool's name is not a session call.
        facts.observe(message("session-1", update(
            "tool_call", toolCallId="call-3", name="run_command", title=FINISH, status="in_progress",
            rawInput={"CommandLine": "echo hi"})))
        facts.observe(message("session-1", update(
            "tool_call_update", toolCallId="call-3", status="completed", rawOutput="hi")))
        self.assertEqual((facts.tool_calls, facts.session_tool_calls), (3, 1))
        package = facts.finish(True)
        self.assertEqual(package["toolCalls"], 3)
        rows = facts.snapshot_calls.calls()
        self.assertEqual([(row["toolName"], row["callId"], row["started"], row["completed"], row["arguments"])
                          for row in rows], [(FINISH, "call-2", True, True, {"disposition": "completed"})])
        self.assertEqual(facts.roots, [{"sessionId": "session-1"}])

    def test_call_mcp_tool_wrapper_resolves_only_exact_mounted_server_and_tool(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        binding = {"harness": HARNESS, "taskId": "task", "attemptId": "attempt", "generation": 1}
        submit = "mcp_hey_my_buddy_snapshot_submit_decision"
        routes = {("hey_my_buddy_snapshot", "submit_decision"): submit}
        decision = {"buddyId": None, "domainNodeId": None, "taskType": "change", "note": "ok", "evidence": []}
        facts = protocol.AntigravityToolFacts(binding, state_dir=state, session_tools=(submit,), mcp_routes=routes)
        facts.add_root("session-1")
        facts.observe(message("session-1", update(
            "tool_call", toolCallId="call-ok", name="call_mcp_tool", title="MCP Tool submit_decision",
            status="in_progress", rawInput={"ServerName": "hey_my_buddy_snapshot", "ToolName": "submit_decision",
                                            "Arguments": decision})))
        facts.observe(message("session-1", update(
            "tool_call_update", toolCallId="call-ok", status="completed", rawOutput={"response": {"data": {"accepted": True}}})))
        # Underscore-split spoofing and foreign servers must stay unresolved.
        for cid, server, tool in (
                ("call-spoof", "hey_my_buddy", "snapshot_submit_decision"),
                ("call-foreign", "other_server", "submit_decision")):
            facts.observe(message("session-1", update(
                "tool_call", toolCallId=cid, name="call_mcp_tool", title="MCP Tool submit_decision",
                status="in_progress", rawInput={"ServerName": server, "ToolName": tool, "Arguments": decision})))
            facts.observe(message("session-1", update("tool_call_update", toolCallId=cid, status="failed")))
        self.assertEqual((facts.tool_calls, facts.session_tool_calls), (3, 1))
        rows = facts.snapshot_calls.calls()
        self.assertEqual([(r["toolName"], r["callId"], r["arguments"]) for r in rows], [(submit, "call-ok", decision)])

        policy = protocol.AntigravityPermissionPolicy()
        policy.arm(tools=(submit,), mcp_routes=routes)
        options = [{"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                   {"optionId": "deny", "kind": "reject_once", "name": "Deny"}]
        ok_outcome, ok_basis = policy.decide({"sessionId": "session-1", "options": options, "toolCall": {
            "toolCallId": "call-ok", "name": "call_mcp_tool",
            "rawInput": {"ServerName": "hey_my_buddy_snapshot", "ToolName": "submit_decision", "Arguments": decision}}},
            operation="session/request_permission")
        self.assertEqual((ok_outcome, ok_basis), ({"outcome": "selected", "optionId": "allow"}, protocol.ALLOWED))
        for server, tool in (("hey_my_buddy", "snapshot_submit_decision"), ("other_server", "submit_decision")):
            _, basis = policy.decide({"sessionId": "session-1", "options": options, "toolCall": {
                "toolCallId": "call-bad", "name": "call_mcp_tool",
                "rawInput": {"ServerName": server, "ToolName": tool, "Arguments": decision}}},
                operation="session/request_permission")
            self.assertNotEqual(basis, protocol.ALLOWED)


class ActivityTests(unittest.TestCase):
    def test_the_last_tool_name_is_the_canonical_name_never_the_human_title(self):
        activity = protocol.AntigravityActivity("session-1")
        activity.note(message("session-1", update(
            "tool_call", toolCallId="call-1", name="run_command",
            title="echo a line of shell that must stay out of activity",
            rawInput={"CommandLine": "echo a line of shell that must stay out of activity"},
            status="in_progress")), 1)
        self.assertEqual(activity.tool_name, "run_command")
        self.assertNotIn("line of shell", json.dumps(activity.payload()))
        # A frame without a name names no tool, whatever its summary says.
        activity.tool_name = None
        activity.note(message("session-1", update(
            "tool_call", toolCallId="call-2", title="read_file", status="in_progress")), 2)
        self.assertIsNone(activity.tool_name)


class InquiryEventMetadataTests(unittest.TestCase):
    def test_the_live_view_keeps_the_canonical_name_and_never_the_title(self):
        metadata = native_run._inquiry_event_metadata(message("session-1", update(
            "tool_call", toolCallId="call-1", name="run_command", title="echo not-for-the-live-view",
            rawInput={"CommandLine": "echo not-for-the-live-view"}, status="in_progress")))
        self.assertEqual(metadata, {"kind": "tool_call", "toolName": "run_command"})
        self.assertEqual(native_run._inquiry_event_metadata(message("session-1", update(
            "tool_call_update", toolCallId="call-1", title="read_file", status="completed"))),
            {"kind": "tool_call_update", "toolName": None})
        self.assertEqual(native_run._inquiry_event_metadata(message("session-1", update(
            "agent_message_chunk", content={"type": "text", "text": "private prose"}))),
            {"kind": "agent_message_chunk", "toolName": None})


if __name__ == "__main__":
    unittest.main()
