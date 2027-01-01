"""The dispatch callback runs after local preparation and connection."""
import sqlite3
import unittest
from unittest.mock import Mock, patch
import uuid

from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.node_client import NodeClient, NodeTarget
from hey_my_buddy.protocol.node_control import decode_envelope


class NodeClientDispatchTests(unittest.TestCase):
    def setUp(self):
        board_id, node_id, task_id, attempt_id = (str(uuid.uuid4()) for _ in range(4))
        self.client = NodeClient(board_id, {node_id: NodeTarget("test-token", Mock())})
        self.addCleanup(self.client.close)
        self.target = self.client.targets[node_id]
        self.fact = {"boardId": board_id, "nodeId": node_id, "taskId": task_id,
                     "attemptId": attempt_id, "generation": 1}

    def test_invalid_call_id_or_envelope_aborts_before_connecting(self):
        on_sending = Mock()
        with patch.object(self.target, "connection") as connect:
            with self.assertRaises(ValueError):
                self.client.dispatch_attempt(self.fact, suffix="invalid/suffix", on_sending=on_sending)
            with self.assertRaises(TypeError):
                self.client.dispatch_attempt(self.fact | {"request": object()}, on_sending=on_sending)
        connect.assert_not_called()
        on_sending.assert_not_called()
        self.assertEqual(self.target.tracked, {})

    def test_callback_false_or_exception_aborts_without_tracking_or_sending(self):
        with patch.object(self.target, "connection", return_value=object()) as connect, patch.object(
                self.target, "unary") as unary:
            refused = Mock(return_value=False)
            self.assertIsNone(self.client.dispatch_attempt(self.fact, on_sending=refused))
            for error in (BoardError("NODE_REVOKED", "Execution node is not trusted"),
                          sqlite3.OperationalError("Dispatch commit failed")):
                with self.subTest(error=error):
                    failed = Mock(side_effect=error)
                    with self.assertRaises(type(error)) as caught:
                        self.client.dispatch_attempt(self.fact, on_sending=failed)
                    self.assertIs(caught.exception, error)
                    failed.assert_called_once_with()
        self.assertEqual(connect.call_count, 3)
        refused.assert_called_once_with()
        unary.assert_not_called()
        self.assertEqual(self.target.tracked, {})
        self.assertEqual(self.client.pending_calls(self.fact["nodeId"]), 0)

    def test_ready_connection_releases_condition_before_callback_and_sends_prepared_payload(self):
        raw = object()
        before_send = []

        def commit():
            before_send.append((connect.call_count, self.target.condition._is_owned(), dict(self.target.tracked)))
            return True

        def send(connection, method, fact, *, timeout, call_id, request):
            self.assertIs(connection, raw)
            self.assertEqual(method, "dispatch_attempt")
            self.assertEqual(call_id, f'{fact["boardId"]}_test')
            self.assertEqual(decode_envelope(request), self.fact)
            self.assertEqual(list(self.target.tracked.values()), [self.fact])
            return {"status": "accepted"}

        with patch.object(self.target, "connection", return_value=raw) as connect, patch.object(
                self.target, "unary", side_effect=send) as unary:
            self.assertEqual(self.client.dispatch_attempt(self.fact, suffix="test", on_sending=commit),
                             {"status": "accepted"})
        self.assertEqual(before_send, [(1, False, {})])
        unary.assert_called_once()


if __name__ == "__main__":
    unittest.main()
