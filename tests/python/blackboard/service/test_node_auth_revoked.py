"""A rejected remote credential is visible and is polled at the normal cadence."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from c_two.error import AdmissionDenied, IdentityMismatch

from hey_my_buddy.blackboard.service.daemon import Daemon
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler, NodeScheduler
from hey_my_buddy.errors import BoardError


class AuthRevokedTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.upgrading.return_value = False
        self.client = Mock()
        self.node = SimpleNamespace(node_id='remote', is_local=False, client=self.client,
                                    binding={'nodeId': 'remote', 'boardId': 'board'})
        self.worker = ExecutionScheduler(SimpleNamespace(store=self.store), self.node, live_registry=Mock())
        self.now = 100.0
        clock = patch('hey_my_buddy.blackboard.service.execution_scheduler.time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_auth_failures_are_recorded_throttled_and_cleared_on_success(self):
        for error in (AdmissionDenied('denied'), BoardError('NODE_AUTH_FAILED', 'denied'),
                      BoardError('FORBIDDEN', 'denied'), BoardError('NODE_CONTROL_UNAVAILABLE', 'denied', transportCode=724)):
            with self.subTest(error=error):
                self.worker._auth_revoked.clear()
                self.worker._next_catalog_sync = 0
                self.client.call.reset_mock()
                self.client.call.side_effect = error
                self.worker._sync_catalog()
                self.assertTrue(self.worker._auth_revoked.is_set())
                self.assertEqual(self.worker._next_catalog_sync, self.now + 30)
                self.store.clear_service_issue.assert_called_with('catalog-sync:remote')
                self.worker._catalog_check.set()
                self.worker._sync_catalog()
                self.assertEqual(self.client.call.call_count, 1)
                self.now += 30
                self.client.call.side_effect = None
                self.client.call.return_value = {}
                self.worker._sync_catalog()
                self.assertFalse(self.worker._auth_revoked.is_set())

    def test_snapshot_rejection_is_distinct_from_transport_failure(self):
        self.client.call.return_value = {'catalogDigest': 'changed'}
        self.client.get_catalog_snapshot.side_effect = AdmissionDenied('denied')
        self.worker._sync_catalog()
        self.assertTrue(self.worker._auth_revoked.is_set())
        self.assertEqual(self.worker._next_catalog_sync, 130.0)
        self.worker._auth_revoked.clear()
        self.worker._next_catalog_sync = 0
        self.client.call.side_effect = BoardError('C4_UNAVAILABLE', 'offline')
        with self.assertRaises(BoardError):
            self.worker._sync_catalog()
        self.assertFalse(self.worker._auth_revoked.is_set())

    def test_pool_exposes_only_live_revocations_and_pairing_resets_them(self):
        pool = NodeScheduler(SimpleNamespace(), Mock(), live_registry=Mock())
        pool._workers['remote'] = self.worker
        self.worker._mark_auth_revoked()
        self.assertEqual(pool.auth_revoked_node_ids(), ['remote'])
        pool.request_catalog_sync('remote')
        self.assertEqual(pool.auth_revoked_node_ids(), [])
        self.worker._mark_auth_revoked()
        self.worker.detach()
        self.assertEqual(pool.auth_revoked_node_ids(), [])


class PairingNodeReadinessTests(unittest.TestCase):
    def test_allows_peer_before_retrying_transient_connection(self):
        daemon = object.__new__(Daemon)
        daemon.bridges = Mock()
        daemon.nodes = Mock()
        candidate = daemon.nodes.candidate.return_value
        info = {'nodeId': 'node', 'nodeBoardId': 'board'}
        candidate.call.side_effect = [BoardError('C4_UNAVAILABLE', 'joining'), info]
        with patch('hey_my_buddy.blackboard.service.daemon.time.sleep'):
            self.assertEqual(daemon._verify_pairing_node('node', 'token', 'board', 'bridge'), info)
        daemon.bridges.relay_action.assert_called_once_with('bridge', 'allow_peer', 'hmb-node-node')
        self.assertEqual(candidate.call.call_count, 2)
        candidate.client.close.assert_called_once()

    def test_admission_denial_is_not_retried(self):
        daemon = object.__new__(Daemon)
        daemon.bridges = Mock()
        daemon.nodes = Mock()
        candidate = daemon.nodes.candidate.return_value
        candidate.call.side_effect = BoardError('NODE_CONTROL_UNAVAILABLE', 'denied', transportCode=724)
        with self.assertRaises(BoardError) as error:
            daemon._verify_pairing_node('node', 'token', 'board', 'bridge')
        self.assertEqual(error.exception.code, 'NODE_AUTH_FAILED')
        self.assertEqual(candidate.call.call_count, 1)
        candidate.client.close.assert_called_once()

    def test_identity_mismatch_is_not_retried(self):
        daemon = object.__new__(Daemon)
        daemon.bridges = Mock()
        daemon.nodes = Mock()
        candidate = daemon.nodes.candidate.return_value
        wrapped = BoardError('NODE_CONTROL_UNAVAILABLE', 'identity mismatch')
        wrapped.__cause__ = IdentityMismatch('identity mismatch')
        candidate.call.side_effect = wrapped
        with self.assertRaises(BoardError) as error:
            daemon._verify_pairing_node('node', 'token', 'board', 'bridge')
        self.assertEqual(error.exception.code, 'NODE_IDENTITY_MISMATCH')
        self.assertEqual(candidate.call.call_count, 1)
