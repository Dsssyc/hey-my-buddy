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
        self.worker = ExecutionScheduler(SimpleNamespace(store=self.store, control={}), self.node, live_registry=Mock())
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
        self.store.clear_service_issue.assert_called_with('catalog-sync:remote')

    def test_detach_with_real_store_notify_callback_does_not_deadlock_scheduler(self):
        from pathlib import Path
        import tempfile
        import threading
        from hey_my_buddy.blackboard.store.store import BoardStore

        with tempfile.TemporaryDirectory() as root:
            store = BoardStore(Path(root) / 'state')
            store.initialize()
            try:
                store.record_service_issue('catalog-sync:remote', BoardError('C4_UNAVAILABLE', 'timed out'))
                node_a = SimpleNamespace(node_id='remote', is_local=False, client=Mock(),
                                         binding={'nodeId': 'remote', 'boardId': 'board'})
                active = [True]
                nodes = Mock()
                nodes.active_ids.side_effect = lambda: ('remote',) if active[0] else ()
                nodes.get.side_effect = lambda node_id, require_relay=False: node_a
                service = SimpleNamespace(store=store, control={})
                pool = NodeScheduler(service, nodes, live_registry=Mock())
                # Wire the real post-commit board notification path that daemon.py uses.
                store.on_change = lambda task_ids: pool.wake(task_ids)
                worker = ExecutionScheduler(service, node_a, live_registry=Mock())
                pool._workers['remote'] = worker

                # Trigger worker detachment inside NodeScheduler._run() while a
                # real catalog-sync service issue exists: clear_service_issue()
                # notifies store.on_change -> pool.wake() and must not deadlock.
                detached = threading.Event()
                original_detach = worker.detach

                def observed_detach(*args, **kwargs):
                    original_detach(*args, **kwargs)
                    detached.set()

                worker.detach = observed_detach
                active[0] = False
                pool.start()
                try:
                    self.assertTrue(detached.wait(timeout=3.0), 'NodeScheduler._run() deadlocked during detach')
                    self.assertTrue(worker.detached)
                    with store.db.read() as db:
                        self.assertIsNone(db.execute(
                            "SELECT 1 FROM service_issues WHERE stage='catalog-sync:remote'").fetchone())
                finally:
                    pool_stopped = threading.Event()

                    def stop_run_pool():
                        pool.stop()
                        pool_stopped.set()

                    cleanup = threading.Thread(target=stop_run_pool, daemon=True)
                    cleanup.start()
                    pool_stopped.wait(timeout=2.0)

                # Verify stop() detaches workers outside _lock without deadlocking or clearing issues.
                store.record_service_issue('catalog-sync:remote', BoardError('C4_UNAVAILABLE', 'again'))
                stop_pool = NodeScheduler(service, nodes, live_registry=Mock())
                store.on_change = lambda task_ids: stop_pool.wake(task_ids)
                stop_worker = ExecutionScheduler(service, node_a, live_registry=Mock())
                lock_held_during_stop_detach = []
                original_stop_detach = stop_worker.detach

                def observed_stop_detach(*args, **kwargs):
                    acquired = stop_pool._lock.acquire(blocking=False)
                    if acquired:
                        stop_pool._lock.release()
                    lock_held_during_stop_detach.append(not acquired)
                    original_stop_detach(*args, **kwargs)

                stop_worker.detach = observed_stop_detach
                stop_pool._workers['remote'] = stop_worker
                stopped = threading.Event()

                def do_stop():
                    stop_pool.stop()
                    stopped.set()

                stopper = threading.Thread(target=do_stop, daemon=True)
                stopper.start()
                self.assertTrue(stopped.wait(timeout=5.0), 'NodeScheduler.stop() deadlocked during detach')
                self.assertTrue(stop_worker.detached)
                self.assertEqual(lock_held_during_stop_detach, [False])
                with store.db.read() as db:
                    self.assertIsNotNone(db.execute(
                        "SELECT 1 FROM service_issues WHERE stage='catalog-sync:remote'").fetchone())
            finally:
                store.db.close()

    def test_revoked_node_skips_new_dispatch_throttles_inflight_poll_and_clears_issue_on_recovery(self):
        self.worker._mark_auth_revoked()
        self.store.clear_service_issue.reset_mock()
        row = {'attempt_id': 'a1', 'task_id': 't1', 'generation': 1, 'node_id': 'remote',
               'dispatch_state': 'pending-unstarted', 'execution_state': 'starting', 'shutdown_confirmed': 0,
               'cancel_requested_at': None, 'force_requested_at': None, 'retry_after': None}
        self.worker._observe(row)
        self.client.dispatch_attempt.assert_not_called()
        inflight = {**row, 'dispatch_state': 'inflight-unknown'}
        self.worker._observe(inflight)
        self.client.query_attempt.assert_not_called()
        self.now += 30
        self.client.call.return_value = {}
        self.worker._sync_catalog()
        self.assertFalse(self.worker._auth_revoked.is_set())
        self.store.clear_service_issue.assert_called_with('catalog-sync:remote')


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
