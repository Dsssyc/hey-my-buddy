"""A Host question that arrives while the root turn runs is steered into that same turn.

``inquiry_delivery`` is ``realtime`` for this harness (Antigravity CLI 1.5.22): the driver
sends the question as a concurrent ``session/prompt`` on the same connection; the agent ends
the superseded prompt at once with ``end_turn`` and the usage so far, keeps the running command
going, and carries the question into the next model call. Both prompts' usage is the attempt's.
"""
from __future__ import annotations

import dataclasses
import json
import threading
import unittest
from pathlib import Path

from buddy.harnesses.antigravity.support import AntigravityRunCase, FakeLive
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol.tool_evidence import read_tool_calls
from hey_my_buddy.buddy.roles.run_observers import worker_observer


def evidence(result, kind):
    return json.loads(native_path(Path(next(ref for ref in result.evidence_refs if ref.kind == kind).location))
                      .read_text(encoding="utf-8"))


class InTurnSteeringTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.login()
        self.scenario = "steer"

    def start(self, request, services, results: list):
        thread = threading.Thread(target=lambda: results.append(native_run.run(
            request, observer=worker_observer, services=services, cancelled=lambda: False)))
        thread.start()
        return thread

    def with_live(self, services, live):
        return dataclasses.replace(services, live=live.endpoint)

    def test_a_host_question_is_steered_into_the_running_turn_and_both_usages_count(self):
        request, bound, mount = self.worker_request(level="write")
        live = FakeLive(request.identity)
        results: list = []
        thread = self.start(request, self.with_live(bound.services, live), results)
        self.assertIsNotNone(self.wait_for(lambda: self.agent_events("command-running")), "the turn never started")
        live.ask("Which fixture file did you read?")
        thread.join(timeout=90)
        self.assertFalse(thread.is_alive(), "the steered turn did not settle")
        result = results[0]
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")

        # One session, two prompts on it: the first ended the moment the second arrived.
        self.assertEqual(self.methods().count("session/new"), 1)
        self.assertEqual(self.methods().count("session/prompt"), 2)
        self.assertEqual(self.methods().count("session/resume"), 0)
        accepted = self.agent_events("steering-accepted")[0]
        self.assertLess(accepted["supersededId"], accepted["steeringId"])
        self.assertEqual(len(self.agent_events("superseded-prompt-ended")), 1)
        self.assertEqual(self.agent_events("turn-start")[1]["ordinal"], 2)
        self.assertEqual(result.native_requests.permission_denials, 0)

        # The superseded prompt's partial usage and the steering prompt's own both count.
        usage = result.usage.value
        self.assertEqual((usage["nativeRecords"], usage["completeness"]), (2, "complete"))
        self.assertEqual(usage["inputTokens"], (900 + 500 + 0) + (700 + 300 + 0))
        self.assertEqual(usage["cacheReadTokens"], 500 + 300)
        self.assertEqual(usage["cacheWriteTokens"], 0)
        self.assertEqual(usage["outputTokens"], 120 + 260)
        self.assertEqual(usage["reasoningOutputTokens"], 50 + 90)
        records = evidence(result, "antigravity-prompt-usage")["records"]
        self.assertEqual([record["totalTokens"] for record in records], [900 + 500 + 120, 700 + 300 + 260])

        # The question was answered through the mounted tool, with a receipt the driver verified.
        self.assertEqual([(row["tool"], row["refusal"]) for row in self.agent_events("mcp-result")],
                         [(mount.answer_tool, False), (mount.finish_tool, False)])
        # Every call was announced under a human summary; the canonical names beside them
        # are what matched the answer tool and the finish tool.
        self.assertEqual([(frame["name"], frame["title"]) for frame in self.announced_tools()],
                         [("run_command", "sleep 3"), (mount.answer_tool, f"Run {mount.answer_tool}"),
                          (mount.finish_tool, f"Run {mount.finish_tool}")])
        provenance = evidence(result, "turn-provenance")
        self.assertEqual(provenance["steeredPrompts"], 1)
        self.assertEqual(provenance["nativeSessionId"], result.native_identity.session_id)
        report = evidence(result, "inquiry-report")
        self.assertEqual((report["deliveryMode"], report["answered"], report["unansweredDelivered"]),
                         ("realtime", 1, 0))
        journal = Path(bound.services.inquiry["resultsPath"])
        states = [(json.loads(line)["inquiryId"], json.loads(line)["state"]) for line in
                  native_path(journal).read_text(encoding="utf-8").splitlines()
                  if line.strip() and json.loads(line).get("inquiryId")]
        self.assertEqual([state for _id, state in states], ["queued", "delivered", "answered"])
        delivered = next(json.loads(line) for line in native_path(journal).read_text(encoding="utf-8").splitlines()
                         if line.strip() and json.loads(line).get("state") == "delivered")
        self.assertEqual(delivered["via"], "native:in-turn")
        self.assertEqual(delivered["nativeCorrelation"]["method"], "session/prompt")
        self.assertEqual(delivered["nativeCorrelation"]["sessionId"], result.native_identity.session_id)
        # The asking Host was answered from the bridge's own committed state.
        self.assertEqual([reply.status for reply in live.replies.values()], ["queued"])
        # The two delivery calls are the carrier's own; the command is the one tool fact.
        tools = result.tool_evidence.value
        self.assertEqual(tools["toolCalls"], 1)
        calls = list(read_tool_calls(tools, state_dir=Path(request.private_state.state_dir)))
        self.assertEqual([(call["categories"], call["facts"]) for call in calls],
                         [(["execute"], [{"toolName": "run_command", "category": "execute"}])])
        # The agent's summary of the command is the command line; it stayed out of the activity.
        self.assertEqual(self.agent_events("command-running")[0]["sessionId"], result.native_identity.session_id)
        self.assertNotIn("sleep 3", canonical_json(result.activity.value))
        self.assertTrue(tools["streamComplete"])
        self.assertIs(result.continuation.resumable, True)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_without_a_question_the_turn_runs_once(self):
        self.extra_agent_args = ["--steer-wait", "1"]
        request, bound, _mount = self.worker_request(level="write")
        live = FakeLive(request.identity)
        result = native_run.run(request, observer=worker_observer,
                                services=self.with_live(bound.services, live),
                                cancelled=lambda: False)
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(self.methods().count("session/prompt"), 1)
        self.assertEqual(self.agent_events("steering-accepted"), [])
        self.assertEqual(evidence(result, "turn-provenance")["steeredPrompts"], 0)
        self.assertEqual(result.usage.value["nativeRecords"], 1)
        self.assertEqual(evidence(result, "inquiry-report")["answered"], 0)

    def test_a_question_after_the_finish_is_fixed_is_never_steered_in(self):
        """The finish call closes the steering window: the agent is never woken for a question."""
        self.scenario = "finish-then-hold"
        request, bound, _mount = self.worker_request(level="write")
        live = FakeLive(request.identity)
        results: list = []
        thread = self.start(request, self.with_live(bound.services, live), results)
        self.assertIsNotNone(self.wait_for(lambda: self.agent_events("turn-holding")), "the turn never held")
        live.ask("A question that arrives after the finish call?")
        thread.join(timeout=90)
        self.assertFalse(thread.is_alive(), "the held turn did not settle")
        result = results[0]
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(self.methods().count("session/prompt"), 1)
        self.assertEqual(self.agent_events("steering-accepted"), [])
        self.assertEqual(evidence(result, "turn-provenance")["steeredPrompts"], 0)
        # The question was never delivered, so it closes as unavailable rather than answered.
        report = evidence(result, "inquiry-report")
        self.assertEqual((report["answered"], report["unansweredDelivered"]), (0, 0))
        journal = Path(bound.services.inquiry["resultsPath"])
        states = [json.loads(line)["state"] for line in native_path(journal).read_text(encoding="utf-8").splitlines()
                  if line.strip() and json.loads(line).get("inquiryId")]
        self.assertEqual(states, ["queued", "unavailable"])


if __name__ == "__main__":
    unittest.main()
