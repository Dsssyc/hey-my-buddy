"""A Host question that arrives while the root turn runs is steered into that same turn.

``inquiry_delivery`` is ``realtime`` for this harness (Antigravity CLI 1.5.22): the driver
sends the question as a concurrent ``session/prompt`` on the same connection; the agent ends
the superseded prompt at once with ``end_turn`` and the usage so far, keeps the running command
going, and carries the question into the next model call. Both prompts' usage is the attempt's.
"""
from __future__ import annotations

import dataclasses
import json
import queue
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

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
        updates = [json.loads(line).get("update", {}) for line in
                   native_path(request.session_record_path).read_text(encoding="utf-8").splitlines()]
        steered_input = next(update for update in updates if update.get("sessionUpdate") == "user_message_chunk"
                             and "Which fixture file did you read?" in update["content"]["text"])
        self.assertEqual(steered_input["_meta"]["contentSegment"], f'{accepted["steeringId"]}/input')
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

    def test_a_refused_steering_request_never_journals_delivery(self):
        self.extra_agent_args = ["--fact-case", "steering-refused"]
        request, bound, _mount = self.worker_request()
        live = FakeLive(request.identity)
        results: list = []
        thread = self.start(request, self.with_live(bound.services, live), results)
        self.assertTrue(self.wait_for(lambda: self.agent_events("command-running")))
        live.ask("Was the steering request accepted?")
        thread.join(timeout=40)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].end.reason_code, "native-prompt-refused")
        journal = native_path(bound.services.inquiry["resultsPath"]).read_text(encoding="utf-8")
        states = [json.loads(line)["state"] for line in journal.splitlines() if json.loads(line).get("inquiryId")]
        self.assertIn("queued", states)
        self.assertNotIn("delivered", states)
        self.assertNotIn("answered", states)

    def test_missing_usage_from_a_superseded_prompt_marks_attempt_partial(self):
        self.extra_agent_args = ["--fact-case", "steering-without-usage"]
        request, bound, _mount = self.worker_request()
        live = FakeLive(request.identity)
        results: list = []
        thread = self.start(request, self.with_live(bound.services, live), results)
        self.assertTrue(self.wait_for(lambda: self.agent_events("command-running")))
        live.ask("Which fixture file did you read?")
        thread.join(timeout=40)
        self.assertFalse(thread.is_alive())
        result = results[0]
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual((result.usage.value["nativeRecords"], result.usage.value["completeness"]), (1, "partial"))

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
        release_file = self.base / "release-finish-hold"
        self.extra_agent_args = ["--steer-wait", "30", "--hold-release-file", str(release_file)]
        request, bound, mount = self.worker_request(level="write")
        live = FakeLive(request.identity)
        results: list = []
        thread = self.start(request, self.with_live(bound.services, live), results)
        finish_accepted = Path(mount.bridge["finishAcceptedPath"])
        journal = Path(bound.services.inquiry["resultsPath"])
        try:
            self.assertTrue(
                self.wait_for(lambda: bool(self.agent_events("turn-holding")) and native_path(finish_accepted).exists()),
                "the turn never held after fixing the finish receipt",
            )
            live.ask("A question that arrives after the finish call?")
            self.assertTrue(
                self.wait_for(lambda: native_path(journal).is_file() and any(
                    json.loads(line).get("state") == "queued"
                    for line in native_path(journal).read_text(encoding="utf-8").splitlines() if line.strip())),
                "the Host question was not journaled as queued while the turn held",
            )
            # Let the prompt loop poll at least once while the held turn is still open.
            time.sleep(0.15)
        finally:
            native_path(release_file).write_text("release\n", encoding="utf-8")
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
        states = [json.loads(line)["state"] for line in native_path(journal).read_text(encoding="utf-8").splitlines()
                  if line.strip() and json.loads(line).get("inquiryId")]
        self.assertEqual(states, ["queued", "unavailable"])


class PromptLoopTests(unittest.TestCase):
    def setup_loop(self):
        state = native_run._RunState()
        prompt = mock.Mock(written=True, settled=False, result={})
        prompt.pending.message = None
        prompt.pending.event = threading.Event()
        start = self.enterContext(mock.patch.object(native_run, "_Prompt", return_value=prompt))
        bridge = mock.Mock(error=None)
        bridge.pending_inquiries.return_value = []
        pump = mock.Mock()
        pump.empty.return_value = True
        cancel = native_run.CancelFlag(lambda: False)
        arguments = dict(
            client=mock.Mock(), pump=pump, session_id="root", input_text="Work", deadline=1.0,
            cancel=cancel, state=state, facts=native_run._RunFacts(state.unknown_counts),
            fold=mock.Mock(return_value=True), notify=mock.Mock(), activity=native_run.AntigravityActivity(),
            denied=lambda: 0, send_cancel=mock.Mock(), session=None, initial=True, inquiry_bridge=bridge,
            answer_tool="answer", evidence=mock.Mock(finishing=False))
        return arguments, start, prompt

    def test_cancel_and_deadline_block_steering_while_waiting_for_native_acknowledgement(self):
        for reason in ("cancelled", "deadline"):
            with self.subTest(reason=reason):
                args, start, root = self.setup_loop()
                remaining = 1
                polls = 0

                def cancel_prompt(_session_id):
                    args["inquiry_bridge"].pending_inquiries.return_value = [
                        {"inquiryId": "question-after-cancel", "question": "Has it stopped?"}]

                def poll(*, timeout):
                    nonlocal remaining, polls
                    polls += 1
                    if polls == 1:
                        if reason == "cancelled":
                            args["cancel"].set()
                        else:
                            remaining = 0
                    elif polls == 3:
                        root.result["value"] = {"stopReason": "cancelled"}
                        root.pending.message = {"result": root.result["value"]}
                        root.pending.event.set()
                        root.settled = True
                    return None

                args["pump"].get.side_effect = poll
                args["send_cancel"].side_effect = cancel_prompt
                with mock.patch.object(native_run, "_remaining", side_effect=lambda _: remaining):
                    result = native_run._prompt_turn(**args)
                self.assertEqual(result["stopReason"], "cancelled")
                args["send_cancel"].assert_called_once_with("root")
                start.assert_called_once()

    def test_answer_receipt_records_delivery_before_either_prompt_settles(self):
        args, start, root = self.setup_loop()
        steering = mock.Mock(written=True, settled=False, result={}, inquiry={"inquiryId": "question"})
        steering.pending.message = None
        steering.pending.event = threading.Event()
        steering.pending.request_id = 2
        start.side_effect = [root, steering]
        args["deadline"] = float("inf")
        bridge = args["inquiry_bridge"]
        bridge.pending_inquiries.return_value = [{"inquiryId": "question", "question": "Which file?"}]
        receipt = {"inquiryId": "question", "answer": "probe.txt"}

        def fold(_message):
            bridge.deliver_native.assert_not_called()
            args["evidence"].on_answer(receipt, "tool-call")
            for prompt in (root, steering):
                prompt.result["value"] = {"stopReason": "end_turn"}
                prompt.pending.message = {"result": prompt.result["value"]}
                prompt.pending.event.set()
                prompt.settled = True
            return True

        args["pump"].get.return_value = {"method": "session/update"}
        args["fold"].side_effect = fold
        native_run._prompt_turn(**args)
        self.assertEqual(bridge.method_calls, [
            mock.call.pending_inquiries(),
            mock.call.deliver_native("question", {"sessionId": "root", "method": "session/prompt", "requestId": 2}),
            mock.call.record_answer(receipt, "tool-call"),
        ])

    def test_reply_usage_survives_observer_interrupt_before_collector_returns(self):
        args, _start, root = self.setup_loop()
        usage = {"inputTokens": 10, "outputTokens": 4}

        def poll(*, timeout):
            root.pending.message = {"result": {"stopReason": "end_turn", "usage": usage}}
            root.pending.event.set()
            return {"method": "session/update"}

        args["deadline"] = float("inf")
        args["pump"].get.side_effect = poll
        args["notify"].side_effect = native_run.ObserverInterrupt
        with self.assertRaises(native_run.ObserverInterrupt):
            native_run._prompt_turn(**args)
        self.assertEqual(args["state"].usages, [usage])
        self.assertEqual(args["state"].settled_prompts, 1)

    def test_queued_updates_are_folded_before_steering_a_pending_inquiry(self):
        args, start, root = self.setup_loop()
        args["deadline"] = float("inf")
        queued: queue.Queue = queue.Queue()
        queued.put({"method": "session/update", "marker": "ordinary"})
        args["pump"].empty.side_effect = queued.empty
        args["pump"].get.side_effect = lambda *, timeout: queued.get(timeout=0.01)
        polls = 0

        def fold(message):
            nonlocal polls
            marker = message.get("marker")
            if marker == "ordinary":
                # While folding an ordinary frame, the finish frame arrives and a Host
                # inquiry becomes pending while the root prompt is still open.
                queued.put({"method": "session/update", "marker": "finish"})
                args["inquiry_bridge"].pending_inquiries.return_value = [
                    {"inquiryId": "late-question", "question": "Still running?"}]
            elif marker == "finish":
                args["evidence"].finishing = True
                polls += 1
            return True

        def pending_inquiries():
            if args["evidence"].finishing and not root.settled:
                root.result["value"] = {"stopReason": "end_turn"}
                root.pending.message = {"result": root.result["value"]}
                root.pending.event.set()
                root.settled = True
            return args["inquiry_bridge"].pending_inquiries.return_value

        args["inquiry_bridge"].pending_inquiries.side_effect = pending_inquiries
        args["fold"].side_effect = fold
        result = native_run._prompt_turn(**args)
        self.assertEqual(result["stopReason"], "end_turn")
        self.assertEqual(polls, 1)
        start.assert_called_once()
        args["inquiry_bridge"].deliver_native.assert_not_called()


if __name__ == "__main__":
    unittest.main()
