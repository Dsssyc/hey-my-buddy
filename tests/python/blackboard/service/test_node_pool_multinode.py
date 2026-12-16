"""Execution and native discovery progress independently on each node."""
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler, NodeScheduler
from hey_my_buddy.blackboard.service.harness_health import HarnessHealth
from hey_my_buddy.blackboard.service.node_pool import NodePool
from hey_my_buddy.errors import BoardError
from support import BoardTestCase, FIXTURE_NODE_ID


REMOTE = "00000000-0000-4000-8000-000000000045"


class NodePoolTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.store = self.board().store
        self.token = "first"
        self.params = {"nodeId": REMOTE, "nodeAlias": "remote", "relayRoute": f"hmb-node-{REMOTE}"}
        self.info = {"ledgerId": REMOTE, "platform": "win32", "arch": "AMD64"}
        self.store.pair_node(self.params | {"token": self.token}, self.info)

    def test_pool_reuses_clients_and_detaches_remote_handles(self):
        from hey_my_buddy.blackboard.store.db import board_id
        with self.store.db.read() as db:
            identity = board_id(db)
        local = SimpleNamespace(board_id=identity, node_id=FIXTURE_NODE_ID, client=Mock())
        relay = Mock()
        relay.endpoint.return_value = {"url": "http://127.0.0.1:1", "ipcRoot": None}
        supervisor = [relay]
        with patch("hey_my_buddy.blackboard.service.node_pool.NodeClient") as client:
            old, new = Mock(), Mock()
            old.close.return_value = new.close.return_value = True
            client.side_effect = [old, new]
            pool = NodePool(self.store, local, relay=lambda: supervisor[0])
            self.addCleanup(pool.close)
            original = pool.get(REMOTE)
            self.store.rename_node(REMOTE, "renamed")
            self.assertIs(pool.get(REMOTE), original)
            self.store.pair_node(self.params | {"token": "rotated"}, self.info)
            pool.forget(REMOTE)
            old.close.assert_called_once()
            self.assertIs(pool.get(REMOTE).client, new)
            self.assertEqual(client.call_args.args[1][REMOTE].token, "rotated")
            supervisor[0] = None
            pool.reset_network()
            new.close.assert_called_once()
            self.assertIs(pool.get(FIXTURE_NODE_ID), pool.local)
            with self.assertRaises(BoardError) as offline:
                pool.get(REMOTE)
            self.assertEqual(offline.exception.code, "C4_UNAVAILABLE")
            self.store.revoke_node(REMOTE)
            self.assertEqual(pool.active_ids(), (FIXTURE_NODE_ID,))
            with self.assertRaises(BoardError) as revoked:
                pool.get(REMOTE)
            self.assertEqual(revoked.exception.code, "NODE_REVOKED")

    def test_remote_probe_does_not_lock_local_harness_or_read_board_paths(self):
        entered, release, local_finished = Event(), Event(), Event()
        remote = Mock()
        remote.discover.side_effect = lambda *a, **k: (
            entered.set(), release.wait(10), {"discovery": {"status": "missing"}}
        )[-1]
        local = Mock()
        local.discover.return_value = {"discovery": {"status": "missing"}}
        health = HarnessHealth(self.store, node=local, nodes=Mock(get=Mock(return_value=remote)))
        original = health.set_path
        worker = Thread(target=original, args=("codex", r"C:\Program Files\Codex\codex.exe"),
                        kwargs={"node_id": REMOTE}, daemon=True)

        def check_local():
            health.refresh("codex", force=True)
            local_finished.set()

        with patch("hey_my_buddy.blackboard.service.harness_health._snapshot", wraps=self._snapshot()) as fs:
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                fs.assert_not_called()
                Thread(target=check_local, daemon=True).start()
                self.assertTrue(local_finished.wait(5))
                self.assertEqual(fs.call_count, 1)
            finally:
                release.set()
                worker.join(5)
        remote.discover.assert_called_once_with("codex", manual_path=r"C:\Program Files\Codex\codex.exe",
                                               refresh=True, include_catalog=False)
        self.assertEqual(health.get("codex", node_id=REMOTE)["status"], "missing")

    @staticmethod
    def _snapshot():
        # Supply a stable local filesystem observation without probing any CLI.
        return lambda name, *_: {"harness": name, "managerRecords": [], "candidates": []}

    def test_remote_reconciliation_cannot_block_local_admission_or_stop_forwarding(self):
        entered, release, admitted, stopped = Event(), Event(), Event(), Event()

        def reconcile(worker):
            if worker.node.node_id == REMOTE:
                entered.set()
                release.wait(10)

        local = SimpleNamespace(node_id=FIXTURE_NODE_ID, is_local=True, client=Mock(), ensure=Mock())
        remote = SimpleNamespace(node_id=REMOTE, is_local=False, client=Mock())
        local.client.next_change.side_effect = remote.client.next_change.side_effect = BoardError("OFFLINE", "fixture")
        local.binding = {"nodeId": FIXTURE_NODE_ID}
        remote.binding = {"nodeId": REMOTE}
        pool = SimpleNamespace(active_ids=lambda: (REMOTE, FIXTURE_NODE_ID),
                               get=lambda node_id, **kw: {REMOTE: remote, FIXTURE_NODE_ID: local}[node_id])
        service = SimpleNamespace(store=self.store, control={})
        scheduler = NodeScheduler(service, pool, live_registry=None)
        with patch.object(ExecutionScheduler, "_reconcile", reconcile), \
             patch.object(ExecutionScheduler, "_admit_available", lambda self: admitted.set()), \
             patch.object(self.store, "dispatch_snapshots", return_value=[
                 {"task_id": "task", "attempt_id": "attempt", "generation": 1}]), \
             patch.object(ExecutionScheduler, "_send_stop",
                          lambda self, *a, **k: stopped.set() if self.node.is_local else None):
            scheduler.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(admitted.wait(5))
                stopped.clear()
                scheduler.send_pending_stops()
                self.assertTrue(stopped.is_set())
            finally:
                release.set()
                scheduler.stop()
