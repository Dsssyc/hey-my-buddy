"""Result submission carries a bound file reference and the Board checks its bytes."""
import json
from unittest import mock

from admission import admit_execution
from support import BoardTestCase, settle_fixture_receipt
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_dirs import attempt_root
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.protocol.node_control import decode_request, encode_envelope
from hey_my_buddy.protocol.transport import MAX_MESSAGE_BYTES
from hey_my_buddy.paths import native_path


class ResultReferenceTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.board_fixture = self.board()
        task = self.board_fixture.submit_execution(requestId="receipt-ref", task="collect output facts",
                                                  cwd=str(self.workdir()), adapter="command", argv=["true"],
                                                   expectedSeconds=1800)["task"]
        self.nonce = "n" * 32
        self.claim = admit_execution(self.board_fixture.client(), self.nonce, task_id=task["runId"])["claim"]
        self.attempt = self.claim["attempt"]
        self.receipt_dir = attempt_root(self.board_fixture.directory, 'command', self.claim['task']['taskId'],
                                        self.attempt['attemptId'])
        native_path(self.receipt_dir).mkdir(parents=True, mode=0o700)

    def publish(self, report):
        receipt = {"version": 2, "taskId": self.claim["task"]["taskId"], "attemptId": self.attempt["attemptId"],
                   "generation": self.attempt["generation"], "report": report, "createdAt": "2026-10-19T00:00:00Z"}
        fsync_json(self.receipt_dir / RECEIPT, receipt)
        return receipt_reference(self.receipt_dir)

    def submit(self, reference, *, nonce=None):
        return self.board_fixture.call('execution_result', {
            'attemptId': self.attempt['attemptId'], 'generation': self.attempt['generation'],
            'nonce': self.nonce if nonce is None else nonce, 'receipt': reference})

    def test_large_receipt_is_received_and_imported_with_a_small_wire_frame(self):
        paths = [f"src/{index:04d}-" + "a" * 2990 for index in range(3000)]
        report = {"status": "ok", "shutdownConfirmed": True, "result": {
            "workspaceSeal": {"changedPaths": paths, "snapshot": {"changedPaths": paths},
                              "diffPath": "/private/output.patch"}}}
        reference = self.publish(report)
        self.assertGreater(native_path(self.receipt_dir / RECEIPT).stat().st_size, MAX_MESSAGE_BYTES)
        with mock.patch.object(self.board_fixture.store, "execution_result_reference",
                               wraps=self.board_fixture.store.execution_result_reference) as called:
            first = self.submit(reference)
            replay = self.submit(reference)
        self.assertEqual(first, {"received": True})
        self.assertEqual(replay, first)
        imported = settle_fixture_receipt(self.board_fixture, self.attempt["attemptId"])
        for call in called.call_args_list:
            wire = call.args[0]
            self.assertLess(len(json.dumps(wire).encode()), 1024)
            self.assertEqual(set(wire), {"attemptId", "generation", "nonce", "receipt"})
            self.assertEqual(wire["receipt"], reference)
        with self.board_fixture.store.db.read() as connection:
            raw = connection.execute("SELECT result_json FROM attempts WHERE attempt_id=?",
                                     (self.attempt["attemptId"],)).fetchone()[0]
        self.assertEqual(json.loads(raw)["result"], report["result"])
        self.assertEqual(imported["attempt"]["result"]["result"]["workspaceSeal"]["changedPathsCount"], len(paths))
        self.assertLess(len(json.dumps(first).encode()), MAX_MESSAGE_BYTES)

    def test_wrong_nonce_is_rejected_before_the_file_is_opened(self):
        reference = self.publish({"status": "ok", "shutdownConfirmed": True})
        with mock.patch("hey_my_buddy.protocol.execution.read_execution_receipt") as reader:
            with self.assertRaises(BoardError) as caught:
                self.submit(reference, nonce="wrong")
        self.assertEqual(caught.exception.code, "UNAUTHORIZED")
        reader.assert_not_called()

    def test_digest_and_envelope_binding_must_match(self):
        reference = self.publish({"status": "ok", "shutdownConfirmed": True})
        with native_path(self.receipt_dir / RECEIPT).open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaises(BoardError) as caught:
            self.submit(reference)
        self.assertEqual(caught.exception.code, "RECEIPT_MISMATCH")
        receipt = json.loads(native_path(self.receipt_dir / RECEIPT).read_bytes())
        receipt["generation"] += 1
        fsync_json(self.receipt_dir / RECEIPT, receipt)
        with self.assertRaises(BoardError) as caught:
            self.submit(receipt_reference(self.receipt_dir))
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_foreign_and_linked_files_are_rejected(self):
        reference = self.publish({"status": "ok", "shutdownConfirmed": True})
        outside = self.receipt_dir.parent / "foreign.json"
        native_path(outside).write_bytes(native_path(self.receipt_dir / RECEIPT).read_bytes())
        with self.assertRaises(BoardError) as caught:
            self.submit({**reference, "path": str(outside)})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        native_path(self.receipt_dir / RECEIPT).unlink()
        try:
            native_path(self.receipt_dir / RECEIPT).symlink_to(outside)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaises(BoardError):
            self.submit(reference)

    def test_inline_result_is_not_a_wire_format(self):
        from hey_my_buddy.blackboard.store.db import board_id
        with self.board_fixture.store.db.read() as connection:
            identifier = board_id(connection)
        material = {'boardId': identifier, 'nodeId': self.attempt['nodeId'], 'taskId': self.claim['task']['taskId'],
                    'attemptId': self.attempt['attemptId'], 'generation': self.attempt['generation']}
        with encode_envelope(material | {'status': 'ok', 'shutdownConfirmed': True}) as request:
            with self.assertRaisesRegex(ValueError, 'unknown fields'):
                decode_request('submit_result', request, board_id=identifier)
