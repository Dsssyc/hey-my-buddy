"""Worker v3 reports and Host actions retain their content within the byte bound."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.protocol.turn_output import TURN_OUTPUT_VERSION, validate_outcome
from hey_my_buddy.buddy.harnesses.registry import worker_format
from hey_my_buddy.buddy.harnesses.run_contract import NativeIdentity
from hey_my_buddy.buddy.harnesses.session_receipts import verify_receipt
from hey_my_buddy.buddy.roles import run_execution, turn_io, worker_services
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json


def outcome(**changes):
    return {"disposition": "completed", "summary": "work done", "needed": None, **changes}


class CompleteOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="hey-my-buddy-outcome-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.turn = {"taskId": "task", "attemptId": "attempt", "generation": 1,
                     "turnId": "turn", "resumeMode": "initial", "previousSessionId": None}
        self.facts = {"nativeTurnId": "native-turn"}

    def result(self, harness, value, *, parsed=True, facts=None):
        wrapper = {"outcome": value} if harness in ("codex", "claude") else value
        kind = "native-turn-facts" if harness in ("codex", "claude") else "turn-provenance"
        path = self.root / "facts.json"
        raw = canonical_json(self.facts if facts is None else facts).encode()
        path.write_bytes(raw)
        ref = SimpleNamespace(kind=kind, location=str(path), size_bytes=len(raw),
                              sha256=hashlib.sha256(raw).hexdigest())
        return SimpleNamespace(harness=harness, end=SimpleNamespace(status="ok"),
            value=SimpleNamespace(raw=canonical_json(wrapper), schema_status="valid",
                                  parsed=SimpleNamespace(value=wrapper) if parsed else None),
            evidence_refs=[ref], completion_evidence=None, native_identity=NativeIdentity(session_id="native-session"))

    def record(self, result):
        path = self.root / "output.json"
        path.unlink(missing_ok=True)
        record = run_execution._worker_result(result, {"outputFile": str(path)}, self.turn, "prompt")
        return record, path.read_bytes()

    def test_waiting_native_outcome_is_bound_to_the_lead_turn(self):
        for harness in ("codex", "claude"):
            value = outcome(disposition="waiting")
            with self.subTest(harness=harness):
                with self.assertRaises(BoardError):
                    self.record(self.result(harness, value))
                self.turn["context"] = {"delegationAuthority": True}
                record, _ = self.record(self.result(harness, value))
                self.assertEqual(record["outcome"], value)
                self.turn.pop("context")

    def test_native_reports_preserve_long_utf8_text_and_provenance(self):
        value = outcome(summary="汉😀" * 7000 + "\n<oai-mem-citation>reference</oai-mem-citation>")
        for harness in ("codex", "claude", "dsh", "zcode"):
            with self.subTest(harness=harness):
                record, raw = self.record(self.result(harness, value, parsed=harness in ("dsh", "zcode")))
                self.assertEqual(record["outcome"], value)
                self.assertEqual(json.loads(raw)["outcome"], value)
                self.assertNotIn("outcomeTruncated", record)
                expected = ({**self.facts, "turnEnd": "completed", worker_format(harness).validation_key: True}
                            if harness in ("codex", "claude") else self.facts)
                self.assertEqual(record["provenance"], expected)

    def test_record_is_byte_identical(self):
        value = outcome(disposition="attention", summary="Tried a write; denied.", needed="Host must grant access.")
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                record, raw = self.record(self.result(harness, value))
                expected = {"version": TURN_OUTPUT_VERSION, **self.turn, "inputSha256": input_hash(self.turn),
                    "promptSha256": hashlib.sha256(b"prompt").hexdigest(), "sessionId": "native-session",
                    "outcome": value, "provenance": {**self.facts, "turnEnd": "completed",
                                                       worker_format(harness).validation_key: True}}
                self.assertEqual(raw, canonical_json(expected).encode())
                self.assertEqual(record["outcome"], value)

    def test_invalid_combinations_and_old_fields_are_rejected(self):
        invalid = [outcome(summary=" "), outcome(summary="NUL\0"), outcome(extra=True),
                   outcome(disposition="unknown"), outcome(needed="unexpected"),
                   outcome(disposition="attention"), outcome(disposition="attention", needed=" \t"),
                   outcome(disposition="assistance", needed="Host action"),
                   outcome(remaining=[]), outcome(request=None)]
        for harness in ("codex", "claude"):
            for case, value in enumerate(invalid):
                with self.subTest(harness=harness, case=case):
                    with self.assertRaises(BoardError) as caught:
                        self.record(self.result(harness, value))
                    self.assertEqual(caught.exception.code, "invalid-result")

    def test_outcome_and_record_byte_bounds(self):
        for value in (outcome(summary="s" * 65536),
                      outcome(disposition="attention", needed="汉" * 22000)):
            with self.assertRaises(BoardError):
                self.record(self.result("codex", value))
        oversized = {"nativeData": "x" * turn_io.MAX_RECORD_BYTES}
        with mock.patch.object(run_execution, "worker_delivery", return_value=(outcome(), oversized)):
            with self.assertRaises(BoardError) as caught:
                self.record(self.result("codex", outcome()))
        self.assertIn("byte bound", caught.exception.message)

    def test_controller_attention_includes_attempt_and_host_action(self):
        for harness, facts in (("codex", {"nativeRequestMethod": "interaction/request"}),
                               ("claude", {"deniedControlRequestIds": ["denied-1"],
                                           "deniedToolNames": ["Bash"], "deniedOperationSummary": "write file"})):
            with self.subTest(harness=harness):
                value = worker_format(harness).attention_outcome(facts)
                self.assertIsNone(validate_outcome(value))
                self.assertIn("controller", value["summary"])
                self.assertIn("Host", value["needed"])
                record, _ = self.record(self.result(harness, outcome(), facts=facts))
                self.assertEqual(record["outcome"], value)

    def test_completion_tool_refuses_oversize_then_accepts_corrected_value(self):
        configuration = {"identity": self.turn, "inputSha256": "a" * 64, "key": "b" * 64,
                         "attentionPath": str(self.root / "attention.json"),
                         "finishAcceptedPath": str(self.root / "finish-accepted.json")}
        for field in ("summary", "needed"):
            with self.subTest(field=field):
                base = outcome(disposition="attention", needed="Host action")
                value = {**base, field: "汉" * 22000}
                refused = worker_services.call_session_tool("hey_my_buddy_finish_turn", value, configuration)
                self.assertTrue(refused["isError"])
                self.assertEqual(json.loads(refused["content"][0]["text"])["reason"], "invalid-arguments")
                corrected = {**base, field: "汉" * 1366}
                accepted = worker_services.call_session_tool("hey_my_buddy_finish_turn", corrected, configuration)
                receipt = verify_receipt(accepted["content"][0]["text"], configuration, validate_outcome)
                self.assertEqual(receipt["outcome"], corrected)


if __name__ == "__main__":
    unittest.main()
