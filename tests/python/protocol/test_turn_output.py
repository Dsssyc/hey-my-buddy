"""Current Worker outcomes and immutable historical projections."""
from __future__ import annotations

import unittest

from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.turn_output import (
    HISTORICAL_TURN_OUTPUT_VERSION, MAX_OUTCOME_BYTES, SEALED_V2_TURN_OUTPUT_VERSION, TURN_OUTPUT_VERSION,
    checkpoint_summary, legacy_request_needed, outcome_needed, validate_outcome,
    validate_sealed_outcome,
)


class TurnOutputTests(unittest.TestCase):
    def test_v3_dispositions_and_exact_fields(self):
        completed = {"disposition": "completed", "summary": "Wrote output.txt and checked it", "needed": None}
        attention = {"disposition": "attention", "summary": "Tried the write; access was denied", "needed": "Host must grant write access"}
        waiting = {"disposition": "waiting", "summary": "Owned task is still running", "needed": None}
        self.assertIsNone(validate_outcome(completed))
        self.assertIsNone(validate_outcome(attention))
        self.assertIsNone(validate_outcome(waiting, delegation_authority=True))
        self.assertIsNotNone(validate_outcome(waiting))
        self.assertIsNotNone(validate_outcome({**waiting, "needed": "Extra"}, delegation_authority=True))
        for outcome in ({**completed, "needed": "Extra"}, {**attention, "needed": None},
                        {**attention, "needed": ""}, {**attention, "needed": " \t"},
                        {**attention, "needed": "x\0y"},
                        {**completed, "summary": "\0"}, {**completed, "remaining": []}):
            with self.subTest(outcome=outcome):
                self.assertIsNotNone(validate_outcome(outcome))

    def test_v3_byte_bound_and_json_boundary(self):
        outcome = {"disposition": "attention", "summary": "界", "needed": "Decide the scope."}
        spare_bytes = MAX_OUTCOME_BYTES - len(canonical_json(outcome).encode("utf-8"))
        outcome["needed"] += "x" * spare_bytes
        self.assertEqual(len(canonical_json(outcome).encode("utf-8")), 65536)
        self.assertIsNone(validate_outcome(outcome))
        outcome["needed"] += "x"
        self.assertIn("byte bound", validate_outcome(outcome))
        outcome["summary"] = "done"
        outcome["needed"] = {"invalid": object()}
        self.assertIn("finite JSON", validate_outcome(outcome))

    def test_sealed_versions_keep_their_own_validation(self):
        request = {"summary": "Review access", "attempted": "Tried write", "neededWork": "Authorize write",
                   "expectedArtifacts": ["output.txt"], "acceptance": "File is checked"}
        v2 = {"disposition": "attention", "summary": "Blocked", "remaining": ["Check output"],
              "decisions": [], "artifacts": [], "request": request}
        v1 = {"disposition": "assistance", "summary": "Blocked", "request": request}
        v3 = {"disposition": "attention", "summary": "Blocked", "needed": "Authorize write"}
        for version, value in ((HISTORICAL_TURN_OUTPUT_VERSION, v1),
                               (SEALED_V2_TURN_OUTPUT_VERSION, v2), (TURN_OUTPUT_VERSION, v3)):
            with self.subTest(version=version):
                self.assertIsNone(validate_sealed_outcome(version, value))
        self.assertIsNotNone(validate_outcome(v2))
        self.assertIsNotNone(validate_sealed_outcome(2, v3))
        self.assertIsNotNone(validate_sealed_outcome(3, v1))
        self.assertIsNotNone(validate_sealed_outcome(4, v3))
        waiting_v2 = {**v2, "disposition": "waiting", "request": None}
        self.assertIsNotNone(validate_sealed_outcome(2, waiting_v2))
        self.assertIsNone(validate_sealed_outcome(2, waiting_v2, delegation_authority=True))
        self.assertIsNotNone(validate_sealed_outcome(2, {**v2, "request": None}))
        waiting_v1 = {"disposition": "waiting", "summary": "Owned work is pending", "request": None}
        self.assertIsNotNone(validate_sealed_outcome(1, waiting_v1))
        self.assertIsNone(validate_sealed_outcome(1, waiting_v1, delegation_authority=True))

    def test_historical_request_and_checkpoint_projection(self):
        request = {"summary": "Review access", "neededWork": ["Authorize write", "Review access"],
                   "attempted": "Tried write", "expectedArtifacts": ["output.txt", "output.txt"],
                   "acceptance": "File is checked"}
        expected = ("Review access\n\nNeeded work:\n- Authorize write\n\nAttempted:\n- Tried write\n\n"
                    "Expected artifacts:\n- output.txt\n\nAcceptance:\n- File is checked")
        self.assertEqual(legacy_request_needed(None, request), expected)
        self.assertEqual(legacy_request_needed("Host decision", request), "Host decision\n\n" + expected)
        self.assertEqual(legacy_request_needed("  Host decision  ", {"summary": "Host decision"}),
                         "  Host decision  \n\nHost decision")
        for version in (1, 2):
            value = {"disposition": "assistance" if version == 1 else "attention", "summary": "Blocked",
                     "remaining": ["Check output"], "request": request}
            self.assertEqual(outcome_needed(version, value), expected)
            self.assertEqual(checkpoint_summary(version, value), "Blocked\n\nRemaining work:\n- Check output")
        self.assertEqual(checkpoint_summary(1, {"summary": "Done", "remaining": [" ", "  Keep indent  ", None]}),
                         "Done\n\nRemaining work:\n-   Keep indent  ")
        value = {"disposition": "attention", "summary": "Blocked", "needed": "Authorize write"}
        self.assertEqual(outcome_needed(3, value), "Authorize write")
        self.assertEqual(checkpoint_summary(3, value), "Blocked")


if __name__ == "__main__":
    unittest.main()
