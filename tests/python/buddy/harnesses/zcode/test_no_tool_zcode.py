"""No paid model calls: a fake ZCode app-server and native-event adversarial cases.

The fake app-server and its harness moved to ``test_zcode_tool_evidence`` so the
unified tool-evidence wiring runs against the same server; every no-tool case
here keeps asserting the native no-tool parameters and the refusal behavior.
The unit cases pin the step 2-B boundary: the driver's protocol checks stay
fatal, while tool markers and unknown legal events become retained facts the
role observer decides over (tools stop the fast call; unknown events continue).
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from hey_my_buddy.buddy.harnesses.zcode.native_run import NoToolProtocol
from hey_my_buddy.buddy.harnesses.zcode import native_run
from hey_my_buddy.buddy.harnesses.zcode.protocol import NativeError
from hey_my_buddy.buddy.roles.run_observers import NoToolObserver, worker_observer
from hey_my_buddy.protocol import tool_evidence

from buddy.harnesses.zcode.test_zcode_tool_evidence import FakeAppServerTests


class NoToolPolicyTests(unittest.TestCase):
    def event(self, kind, payload=None, *, session="root", turn="turn", seq=2):
        return {"method": "session/event", "params": {"sessionId": session, "turnId": turn,
                "seq": seq, "type": kind, "payload": payload or {}}}

    def chain(self):
        facts = native_run._RunFacts()
        classifier = native_run._Classifier(facts)
        classifier.admitted = True
        return facts, classifier

    def test_all_tool_event_forms_are_facts_the_fast_rule_stops_on(self):
        from hey_my_buddy.buddy.harnesses.run_contract import FEEDBACK_CONTINUE, FEEDBACK_STOP
        for kind, payload, session in (
            ("tool.updated", {"kind": "scheduled", "toolName": "shell"}, "root"),
            ("tool.updated", {"kind": "result", "toolName": "mcp"}, "root"),
            ("tool.updated", {"kind": "scheduled", "source": "child", "toolName": "search"}, "child"),
            ("agent.started", {}, "root"),
            ("part.started", {"part": {"type": "tool", "name": "Read"}}, "root"),
            ("message.upserted", {"message": {"parts": [{"type": "tool_use"}]}}, "root"),
        ):
            with self.subTest(kind=kind, session=session):
                facts, classifier = self.chain()
                correction = NoToolObserver()
                self.assertTrue(classifier.observe(self.event(kind, payload, session=session)))
                mapping = facts.mapping(tool_calls=0, settled=False, raw_answer=None)
                self.assertEqual(correction.observer(mapping), FEEDBACK_STOP)
                self.assertEqual(correction.stop_reason, "no-tool-violation")
                # The Worker rule keeps the run running over the same fact.
                self.assertEqual(worker_observer(mapping), FEEDBACK_CONTINUE)

    def test_unknown_events_are_counts_the_fast_rule_continues_on(self):
        facts, classifier = self.chain()
        protocol = NoToolProtocol("root")
        protocol.start_prompt("input")
        protocol.observe(self.event("turn.started", {"inputId": "input"}, seq=1), 1)
        self.assertTrue(classifier.observe(self.event("future.event")))
        correction = NoToolObserver()
        self.assertEqual(correction.observer(
            facts.mapping(tool_calls=0, settled=False, raw_answer=None)).action, "continue")
        self.assertIsNone(correction.stop_reason)
        self.assertFalse(protocol.settled)

    def test_projected_metadata_never_proves_completion_and_marked_kinds_stop_the_fast_rule(self):
        for method, key, kind in (
            ("computer-use/operation-event", "sequenceNumber", "tool-scheduled"),
            ("computer-use/operation-event", "sequenceNumber", "tool-started"),
            ("v4/telemetry/event", "eventSeq", "tool.lifecycle"),
            ("v4/telemetry/event", "eventSeq", "permission.lifecycle"),
            ("v4/telemetry/event", "eventSeq", "subagent.lifecycle"),
            ("v4/telemetry/event", "eventSeq", "workflow.lifecycle"),
        ):
            with self.subTest(kind=kind):
                facts, classifier = self.chain()
                correction = NoToolObserver()
                self.assertTrue(classifier.observe({"method": method, "params": {
                    "sessionId": "child", "turnId": "other", "kind": kind, key: 1}}))
                self.assertEqual(correction.observer(
                    facts.mapping(tool_calls=0, settled=False, raw_answer=None)).action, "stop")
                self.assertEqual(correction.stop_reason, "no-tool-violation")
        facts, classifier = self.chain()
        evidence = NoToolProtocol("root")
        evidence.start_prompt("input")
        evidence.observe({"method": "computer-use/operation-event", "params": {
            "sessionId": "root", "turnId": "turn", "kind": "turn-completed", "sequenceNumber": 1}}, 1)
        self.assertFalse(evidence.completed)
        self.assertFalse(evidence.settled)
        evidence.observe(self.event("turn.started", {"inputId": "input"}, turn="turn", seq=1), 2)
        with self.assertRaises(NativeError) as caught:
            evidence.observe(self.event("turn.completed", {"inputId": "input"}, turn="foreign", seq=2), 3)
        self.assertEqual(caught.exception.code, "wrong-native-turn")

    def test_decision_submission_allows_missing_or_empty_terminal_text(self):
        for response in ({}, {"response": ""}):
            with self.subTest(response=response):
                unknown = []
                protocol = NoToolProtocol("root", submits_decision=True, on_unknown=unknown.append)
                protocol.start_prompt("input")
                protocol.observe(self.event("turn.started", {"inputId": "input"}, seq=1), 1)
                protocol.observe(self.event("turn.completed",
                    {"inputId": "input", "resultType": "success", **response}, seq=2), 2)
                self.assertTrue(protocol.completed)
                self.assertEqual(unknown, [])

    def test_metadata_does_not_decide_the_no_tool_turn(self):
        unknown = []
        evidence = NoToolProtocol("root", on_unknown=unknown.append)
        evidence.observe({"method": "v4/telemetry/event", "params": {
            "sessionId": "root", "turnId": "turn", "kind": "compaction.terminal", "eventSeq": 1}}, 1)
        self.assertEqual(unknown, [])
        self.assertFalse(evidence.completed)
        for kinds in (("usage.delta", "usage.delta"),):
            evidence = NoToolProtocol("root")
            for kind in kinds:
                evidence.observe({"method": "v4/telemetry/event", "params": {
                    "sessionId": "root", "turnId": "turn", "kind": kind, "eventSeq": 1}}, 1)
            self.assertFalse(evidence.completed)


class NoToolFakeProtocolTests(FakeAppServerTests):

    def test_out_of_bounds_choice_is_not_corrected(self):
        outcome = self.execute("enum")
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        self.assertEqual(outcome.result["correctionCount"], 0)

    def test_unknown_event_keeps_a_valid_answer(self):
        outcome = self.execute("unknown")
        self.assertEqual(outcome.status, "ok", outcome.to_report())

    def test_snapshot_tool_stream_is_rejected_without_a_mount(self):
        outcome = self.execute("unmounted-stream")
        self.assertEqual(outcome.status, "failed", outcome.to_report())
        self.assertEqual(outcome.result["code"], "no-tool-violation")
        package = outcome.result["toolEvidence"]
        self.assertEqual(package["toolCalls"], 0)
        self.assertFalse(package["streamComplete"])

    def test_tool_and_truncated_stream_fail_closed(self):
        for case, code in (("tool", "no-tool-violation"), ("post-close-tool", "no-tool-violation"),
                           ("truncated", "transport-error")):
            with self.subTest(case=case):
                outcome = self.execute(case)
                self.assertEqual(outcome.status, "failed")
                self.assertEqual(outcome.result["code"], code)
                if code == "no-tool-violation":
                    self.assertEqual(outcome.result["usage"]["toolCalls"], 0)
                    self.assertFalse(outcome.result["toolEvidence"]["streamComplete"])
                    calls = list(tool_evidence.read_tool_calls(outcome.result["toolEvidence"], state_dir=self.state_dir))
                    self.assertTrue(calls)

    def test_cancel(self):
        outcome = self.execute("timeout", timeout=10, cancel=True)
        self.assertEqual(outcome.status, "cancelled", outcome.to_report())
        self.assertTrue(outcome.shutdown_confirmed)


if __name__ == "__main__":
    unittest.main()
