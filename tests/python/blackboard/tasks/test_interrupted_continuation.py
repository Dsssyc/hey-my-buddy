"""A proven-stopped interrupted turn keeps its partial work for explicit continuation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from blackboard.tasks.test_workflow import NONCE, WorkflowTestCase
from support import prove_node_stop
from hey_my_buddy.buddy.node.interruption import interrupted_native_facts
from hey_my_buddy.buddy.harnesses.dsh.session_records import session_record_facts
from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.blackboard.tasks.worker_sessions import deletable_sessions
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import attempt_root, native_root
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json
from hey_my_buddy.protocol import process_identity as processes
from hey_my_buddy.protocol.workspace_manifest import artifact_manifest, turn_manifest


IDENTITY = {"bootId": "macos:00000000-0000-0000-0000-000000000001", "pid": 123,
            "startedAt": 123250000, "jobName": None}


class InterruptedContinuationTests(WorkflowTestCase):
    def native_facts(self, document):
        return interrupted_native_facts(self.directory, document["context"]["buddy"]["harness"],
                                        document["taskId"], document["attemptId"], document,
                                        turn_manifest(self.directory, document))

    def interrupted(self, board, claim, *, receipt_rejection=None):
        attempt = claim["claim"]["attempt"]
        attempt_id = attempt["attemptId"]
        with board.store.db.read() as connection:
            stored = board.store._attempt_row(connection, attempt_id)
            status = "cancelled" if stored["cancel_requested_at"] or stored["force_requested_at"] else "interrupted"
        with patch.object(self.workspace, "_validate_output_record", return_value=None, create=True):
            settled = prove_node_stop(board, attempt_id, status=status, receipt_rejection=receipt_rejection)
        self.assertEqual(len(settled), 1)
        self.assertEqual(self.workspace.seal_calls[-1], (attempt["taskId"], attempt_id))

    def test_rejected_receipt_keeps_the_recovery_seal_without_publishing_it(self):
        board = self.board()
        submitted = self.submit(board)
        claim = self.claim(board)
        attempt = claim["claim"]["attempt"]
        root = attempt_root(self.directory, "dsh", submitted["runId"], attempt["attemptId"])
        native_path(root).mkdir(parents=True, exist_ok=True)
        fsync_json(root / RECEIPT, {
            "taskId": submitted["runId"], "attemptId": attempt["attemptId"],
            "generation": attempt["generation"], "createdAt": board.store.now(),
            "report": {"status": "invalid-status", "result": {"turn": self.turn_record(claim)}},
        })
        self.interrupted(board, claim, receipt_rejection={"code": "INVALID_ARGUMENT", "message": "invalid-status"})
        result = board.call("task_result", {"runId": submitted["runId"]})["result"]
        self.assertEqual(result["receiptRejection"]["code"], "INVALID_ARGUMENT")
        self.assertNotIn("microTaskError", result)
        self.assertIn("partialWorkspaceSeal", result)
        self.assertNotIn("turn", result)
        view = board.call("workflow_get", {"runId": submitted["runId"]})
        self.assertEqual(view["state"], "failed")
        self.assertFalse(any(row["kind"] in ("output", "partial-output") for row in view["artifacts"]))

    def test_stopped_turn_is_interrupted_and_explicit_continue_uses_partial_commit(self):
        board = self.board()
        self.register(board)
        submitted = self.submit(board)
        first = self.claim(board)
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["currentTurn"]["state"], "interrupted")
        self.assertEqual(failed["task"]["interruptionEvidence"]["kind"], "identity-absent")
        self.assertEqual(failed['task']['interruptionEvidence']['kind'], 'identity-absent')
        partial = next(item for item in failed["artifacts"] if item["kind"] == "partial-output")
        self.assertFalse(partial["verified"])
        self.continue_run(board, failed)
        second = self.claim(board, claim_request_id="c2")
        document = second["claim"]["turn"]["input"]
        with board.store.db.read() as connection:
            row = connection.execute("SELECT * FROM workflow_artifacts WHERE artifact_id=?", (partial["artifactId"],)).fetchone()
        sealed = artifact_manifest(self.directory, row)
        self.assertEqual(turn_manifest(self.directory, document)["baseCommit"], sealed["commit"])
        self.assertEqual(document["resumeMode"], "reconstructed-new-session")
        self.assertEqual(document["context"]["interruptedTurn"]["evidence"]["kind"], "identity-absent")
        self.assertEqual(document["context"]["interruptedTurn"]["turnId"], first["claim"]["turn"]["turnId"])
        self.assertEqual(partial["artifactId"], document["context"]["latestHandoff"]["artifactId"])

    def test_codex_terminal_checkpoint_selects_native_before_next_turn(self):
        self.executors["codex"].native_resume = True
        board = self.board()
        submitted = self.submit(board, harness="codex", provider="openai", model="fixture-model", effort="low")
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        attempt_id = document["attemptId"]
        session_id = "terminal-codex-thread"
        native_turn_id = "terminal-codex-turn"
        checkpoint = {"version": 1,
                      **{key: document[key] for key in ("taskId", "attemptId", "generation", "turnId")},
                      "inputSha256": input_hash(document), "sessionId": session_id,
                      "nativeTurnId": native_turn_id, "nativeTurnStarted": True,
                      "nativeTurnStatus": "interrupted", "eventSeq": 3, "bindingSaved": True}
        root = attempt_root(self.directory, "codex", submitted["runId"], attempt_id)
        native_path(root).mkdir(parents=True)
        native_path(root / "native-checkpoint.json").write_text(json.dumps(checkpoint), encoding="utf-8", newline="\n")
        binding_root = native_root(self.directory, "codex", submitted["runId"])
        native_path(binding_root).mkdir(parents=True)
        binding = {"taskId": submitted["runId"], "threadId": session_id,
                   "cwd": turn_manifest(self.directory, document)["path"],
                   "buddy": {key: document["context"]["buddy"][key]
                             for key in ("provider", "model", "effort")},
                   "lastTurnId": native_turn_id, "lastAttemptId": attempt_id,
                   "lastInputSha256": checkpoint["inputSha256"]}
        native_path(binding_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")).write_text(
            json.dumps(binding), encoding="utf-8", newline="\n")
        native = self.native_facts(document)
        self.assertEqual(native["nativeCheckpoint"], checkpoint)
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        with board.store.db.read() as connection:
            result = json.loads(board.store._attempt_row(connection, attempt_id)["result_json"])["result"]
        self.assertEqual(result["nativeCheckpoint"], checkpoint)
        self.assertEqual([row["sessionId"] for row in deletable_sessions(board.store, {submitted["runId"]})],
                         [session_id])
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "native-session")
        self.assertEqual(resumed["previousSessionId"], session_id)
        self.assertEqual(resumed["context"]["nativeResume"]["nativeTurnId"], native_turn_id)

    def test_incomplete_codex_record_reconstructs(self):
        self.executors["codex"].native_resume = True
        board = self.board()
        submitted = self.submit(board, harness="codex", provider="openai", model="fixture-model", effort="low")
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        root = attempt_root(self.directory, "codex", submitted["runId"], document["attemptId"])
        native_path(root).mkdir(parents=True)
        native_path(root / "native-checkpoint.json").write_text(json.dumps({
            "version": 1, **{key: document[key] for key in ("taskId", "attemptId", "generation", "turnId")},
            "inputSha256": input_hash(document), "sessionId": "unfinished", "nativeTurnId": "turn",
            "nativeTurnStarted": True, "nativeTurnStatus": "incomplete", "eventSeq": 3,
            "bindingSaved": False,
        }), encoding="utf-8", newline="\n")
        self.assertEqual(self.native_facts(document), {})
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "reconstructed-new-session")

    def antigravity_records(self, submitted, document, *, status="interrupted", binding=True, started=True):
        """The checkpoint and the micro task binding a stopped Antigravity attempt leaves.

        ``binding`` writes the matching record, ``False`` writes none and a dict is
        written in place of the matching record.
        """
        attempt_id = document["attemptId"]
        session_id = "terminal-agy-conversation"
        checkpoint = {"version": 1,
                      **{key: document[key] for key in ("taskId", "attemptId", "generation", "turnId")},
                      "inputSha256": input_hash(document), "sessionId": session_id,
                      "nativeTurnStarted": started, "nativeTurnStatus": status, "eventSeq": 3,
                      "bindingSaved": True}
        root = attempt_root(self.directory, "antigravity", submitted["runId"], attempt_id)
        native_path(root).mkdir(parents=True)
        native_path(root / "native-checkpoint.json").write_text(json.dumps(checkpoint), encoding="utf-8", newline="\n")
        if binding is not False:
            binding_root = native_root(self.directory, "antigravity", submitted["runId"])
            native_path(binding_root).mkdir(parents=True)
            record = {"taskId": submitted["runId"], "sessionId": session_id,
                      "cwd": turn_manifest(self.directory, document)["path"],
                      "buddy": {key: document["context"]["buddy"][key]
                                for key in ("provider", "model", "effort")}}
            if binding is not True:
                record.update(binding)
            native_path(binding_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")).write_text(
                json.dumps(record), encoding="utf-8", newline="\n")
        return session_id, checkpoint

    def test_antigravity_terminal_checkpoint_and_binding_select_native(self):
        self.executors["antigravity"].native_resume = True
        board = self.board()
        submitted = self.submit(board, harness="antigravity", provider="antigravity", model="fixture-model", effort="low")
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        session_id, checkpoint = self.antigravity_records(submitted, document)
        native = self.native_facts(document)
        # An ACP session checkpoint names no native turn; the session is the whole identity.
        self.assertEqual(native, {"nativeCheckpoint": checkpoint, "sessionId": session_id,
                                  "processState": {"shutdownConfirmed": True},
                                  "nativeSession": {"harness": "antigravity", "sessionId": session_id,
                                                    "storageOwner": "harness-user-store", "resumable": True,
                                                    "captured": True, "resumeMode": "initial"}})
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        with board.store.db.read() as connection:
            result = json.loads(board.store._attempt_row(connection, document["attemptId"])["result_json"])["result"]
        self.assertEqual(result["nativeCheckpoint"], checkpoint)
        self.assertEqual(result["nativeSession"]["resumable"], True)
        self.assertEqual([row["sessionId"] for row in deletable_sessions(board.store, {submitted["runId"]})],
                         [session_id])
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "native-session")
        self.assertEqual(resumed["previousSessionId"], session_id)
        self.assertNotIn("nativeResume", resumed["context"])

    def assert_antigravity_reconstructs(self, **changes):
        self.executors["antigravity"].native_resume = True
        board = self.board()
        submitted = self.submit(board, harness="antigravity", provider="antigravity", model="fixture-model", effort="low")
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        self.antigravity_records(submitted, document, **changes)
        self.assertEqual(self.native_facts(document), {})
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "reconstructed-new-session")
        self.assertIsNone(resumed["previousSessionId"])

    def test_antigravity_checkpoint_without_prompt_start_never_resumes(self):
        self.assert_antigravity_reconstructs(started=False)

    def test_incomplete_antigravity_checkpoint_reconstructs(self):
        self.assert_antigravity_reconstructs(status="incomplete")

    def test_failed_antigravity_turn_is_not_resumed_natively(self):
        self.assert_antigravity_reconstructs(status="failed")

    def test_unbound_antigravity_record_reconstructs(self):
        self.assert_antigravity_reconstructs(binding=False)

    def test_binding_of_another_buddy_reconstructs(self):
        self.assert_antigravity_reconstructs(binding={"buddy": {"provider": "antigravity", "model": "another-model",
                                                               "effort": "low"}})

    def test_binding_of_another_workspace_reconstructs(self):
        self.assert_antigravity_reconstructs(binding={"cwd": str(self.directory / "another-checkout")})

    def test_antigravity_without_records_reconstructs(self):
        self.assert_interrupted_reconstructs("antigravity")

    def test_dsh_terminal_record_and_binding_select_native(self):
        self.executors["dsh"].native_resume = True
        board = self.board()
        self.register(board)
        submitted = self.submit(board)
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        session_id = "terminal-dsh-session"
        root = native_root(self.directory, "dsh", submitted["runId"])
        sessions = root / "sessions"
        record_path = sessions / "--encoded-cwd--" / session_id / "session.v3.jsonl"
        native_path(record_path.parent).mkdir(parents=True)
        events = [
            {"type": "session", "version": 3, "id": session_id},
            {"type": "turn/start", "seq": 1, "data": {"turn": 1}},
            {"type": "turn/end", "seq": 2, "data": {"turn": 1, "reason": {"kind": "error"}}},
        ]
        native_path(record_path).write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8", newline="\n")
        record = session_record_facts(sessions, [session_id])
        self.assertTrue(record["turnEndSeen"])
        attempt_dir = attempt_root(self.directory, "dsh", submitted["runId"], document["attemptId"])
        native_path(attempt_dir).mkdir(parents=True)
        native_path(attempt_dir / "dsh-session-record.json").write_text(json.dumps(record), encoding="utf-8", newline="\n")
        binding = {"taskId": submitted["runId"], "sessionId": session_id,
                   "cwd": turn_manifest(self.directory, document)["path"],
                   "buddy": {key: document["context"]["buddy"][key]
                             for key in ("provider", "model", "effort")}}
        native_path(root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")).write_text(
            json.dumps(binding), encoding="utf-8", newline="\n")
        native = self.native_facts(document)
        self.assertEqual(native["nativeSession"]["sessionId"], session_id)
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        with board.store.db.read() as connection:
            result = json.loads(board.store._attempt_row(connection, document["attemptId"])["result_json"])["result"]
        self.assertEqual(result["nativeSession"]["sessionId"], session_id)
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "native-session")
        self.assertEqual(resumed["previousSessionId"], session_id)

    def test_dsh_unfinished_latest_record_reconstructs(self):
        self.executors["dsh"].native_resume = True
        board = self.board()
        self.register(board)
        submitted = self.submit(board)
        first = self.claim(board)
        document = first["claim"]["turn"]["input"]
        session_id = "unfinished-dsh-session"
        root = native_root(self.directory, "dsh", submitted["runId"])
        sessions = root / "sessions"
        record_path = sessions / "--encoded-cwd--" / session_id / "session.v3.jsonl"
        native_path(record_path.parent).mkdir(parents=True)
        events = [
            {"type": "session", "version": 3, "id": session_id},
            {"type": "turn/end", "seq": 1, "data": {"turn": 1, "reason": {"kind": "completed"}}},
            {"type": "turn/start", "seq": 2, "data": {"turn": 2}},
        ]
        native_path(record_path).write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8", newline="\n")
        record = session_record_facts(sessions, [session_id])
        self.assertIsNone(record)
        attempt_dir = attempt_root(self.directory, "dsh", submitted["runId"], document["attemptId"])
        native_path(attempt_dir).mkdir(parents=True)
        native_path(attempt_dir / "dsh-session-record.json").write_text(json.dumps({
            "sessions": [session_id], "turnEndSeen": False, "truncated": False,
        }), encoding="utf-8", newline="\n")
        self.assertEqual(self.native_facts(document), {})
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "reconstructed-new-session")

    def assert_interrupted_reconstructs(self, harness):
        board = self.board()
        submitted = self.submit(board, harness=harness, provider="fixture", model="fixture", effort="high")
        first = self.claim(board)
        self.interrupted(board, first)
        failed = board.call("workflow_get", {"runId": submitted["runId"]})
        self.continue_run(board, failed)
        resumed = self.claim(board, claim_request_id="c2")["claim"]["turn"]["input"]
        self.assertEqual(resumed["resumeMode"], "reconstructed-new-session")
        self.assertIsNone(resumed["previousSessionId"])
        self.assertEqual(resumed["context"]["interruptedTurn"]["evidence"]["kind"], "identity-absent")

    def test_zcode_app_reconstructs_interrupted_turn(self):
        self.assert_interrupted_reconstructs("zcode")

    def test_claude_cli_reconstructs_interrupted_turn(self):
        self.assert_interrupted_reconstructs("claude")


if __name__ == "__main__":
    import unittest
    unittest.main()
