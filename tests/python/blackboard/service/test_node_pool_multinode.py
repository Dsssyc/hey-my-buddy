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
        self.params = {"nodeId": REMOTE, "nodeName": "remote", "relayRoute": f"hmb-node-{REMOTE}", "bridgeId": "00000000-0000-4000-8000-0000000000bb"}
        self.info = {"nodeName": "remote", "ledgerId": REMOTE, "platform": "win32", "arch": "AMD64"}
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
            pool = NodePool(self.store, local, bridges=SimpleNamespace(config=lambda _: {}, endpoint=lambda _: supervisor[0].endpoint()))
            self.addCleanup(pool.close)
            original = pool.get(REMOTE)
            self.store.rename_node(REMOTE, "renamed")
            self.assertIs(pool.get(REMOTE), original)
            self.store.pair_node(self.params | {"token": "rotated"}, self.info)
            pool.forget(REMOTE)
            old.close.assert_called_once()
            self.assertIs(pool.get(REMOTE).client, new)
            self.assertEqual(client.call_args.args[1][REMOTE].token, "rotated")
            supervisor[0] = Mock()
            supervisor[0].endpoint.side_effect = BoardError("C4_UNAVAILABLE", "offline")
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
            self.assertEqual(revoked.exception.code, "NODE_UNPAIRED")

    def remote_scheduler(self):
        node = SimpleNamespace(node_id=REMOTE, is_local=False, client=Mock(), binding={"nodeId": REMOTE})
        return ExecutionScheduler(SimpleNamespace(store=self.store, control={}), node, live_registry=None)

    def test_scheduler_leaves_an_idle_remote_with_a_bound_ledger_alone(self):
        scheduler = self.remote_scheduler()
        scheduler.client.call.side_effect = BoardError("NODE_CONTROL_UNAVAILABLE", "Remote node is offline")

        self.assertEqual(self.store.node_ledger_id(REMOTE), self.info["ledgerId"])
        self.assertEqual(self.store.dispatch_snapshots(REMOTE), [])
        scheduler._reconcile()

        scheduler.client.call.assert_not_called()
        self.assertEqual(self.store.service_issues(), [])

    def test_scheduler_reconciles_original_name_when_first_binding_the_remote_ledger(self):
        scheduler = self.remote_scheduler()
        scheduler.client.call.return_value = self.info | {"nodeName": "New name"}
        with self.store.db.write() as db:
            db.execute("UPDATE execution_nodes SET ledger_id=NULL WHERE node_id=?", (REMOTE,))

        scheduler._reconcile()

        scheduler.client.call.assert_called_once_with("node_info", scheduler.node.binding)
        self.assertEqual(self.store.node_ledger_id(REMOTE), self.info["ledgerId"])
        self.assertEqual(self.store.node_record(REMOTE)["node_name"], "New name")

    def test_scheduler_observes_active_dispatch_when_the_name_refresh_loses_contact(self):
        scheduler = self.remote_scheduler()
        scheduler.client.call.side_effect = BoardError("NODE_CONTROL_UNAVAILABLE", "Remote node is offline")
        dispatch = {"attempt_id": "attempt", "dispatch_state": "accepted", "ledger_id": self.info["ledgerId"]}
        with patch.object(self.store, "dispatch_snapshots", return_value=[dispatch]), \
             patch.object(scheduler, "_observe") as observe:
            scheduler._reconcile()

        scheduler.client.call.assert_called_once_with("node_info", scheduler.node.binding)
        observe.assert_called_once_with(dispatch)
        self.assertEqual(self.store.service_issues(), [])

    def test_scheduler_refreshes_original_name_without_displacing_another_display_name(self):
        self.store.rename_node(FIXTURE_NODE_ID, "Workshop")
        scheduler = self.remote_scheduler()
        self.enterContext(patch.object(self.store, "dispatch_snapshots", return_value=[
            {"attempt_id": "attempt", "dispatch_state": "accepted", "ledger_id": self.info["ledgerId"]}]))
        self.enterContext(patch.object(scheduler, "_observe"))

        def reconcile(name):
            scheduler.client.call.return_value = self.info | {"nodeName": name}
            scheduler._next_node_info = 0
            scheduler._reconcile()
            node, = (row for row in self.store.list_nodes() if row["nodeId"] == REMOTE)
            return node["nodeName"], node["userAlias"], node["alias"]

        self.assertEqual(reconcile("workshop"), ("remote", None, "remote"))
        self.assertEqual(reconcile("New name"), ("New name", None, "New name"))
        self.store.rename_node(REMOTE, "Remote alias")
        self.assertEqual(reconcile("Workshop"), ("Workshop", "Remote alias", "Remote alias"))
        with self.assertRaises(BoardError) as conflict:
            self.store.rename_node(REMOTE, "  ")
        self.assertEqual(conflict.exception.code, "ALIAS_CONFLICT")
        with self.assertRaises(BoardError) as conflict:
            self.store.pair_node(self.params | {"nodeName": "Workshop", "token": self.token, "nodeAlias": None},
                                 self.info | {"nodeName": "Workshop"})
        self.assertEqual(conflict.exception.code, "ALIAS_CONFLICT")
        self.assertEqual(self.store.node_record(REMOTE)["alias"], "Remote alias")
        # A re-pair changes the original name while retaining the Board alias.
        info = self.info | {"nodeName": "Repaired"}
        rep = self.store.pair_node(self.params | {"nodeName": "Repaired", "token": self.token}, info)
        self.assertEqual((rep["nodeName"], rep["userAlias"], rep["alias"]),
                         ("Repaired", "Remote alias", "Remote alias"))
        rep = self.store.pair_node(self.params | {"nodeName": "Repaired", "token": self.token, "nodeAlias": None}, info)
        self.assertEqual((rep["nodeName"], rep["userAlias"], rep["alias"]), ("Repaired", None, "Repaired"))

    def test_remote_probe_does_not_lock_local_harness_or_read_board_paths(self):
        from hey_my_buddy.protocol.node_control import catalog_snapshot_digest
        entered, release, local_finished = Event(), Event(), Event()
        facts = {
            "harnesses": [{"harness": "codex", "status": "missing"}],
            "catalogCurrent": [], "modelServices": [], "buddies": [],
        }
        snapshot = {**facts, "catalogDigest": catalog_snapshot_digest(facts)}
        remote = Mock()

        def refresh(harnesses):
            self.assertEqual(harnesses, ["codex"])
            entered.set()
            release.wait(10)
            return snapshot

        remote.refresh_harnesses.side_effect = refresh
        local = Mock()
        local.discover.return_value = {"discovery": {"status": "missing"}}
        health = HarnessHealth(self.store, node=local, nodes=Mock(get=Mock(return_value=remote)))
        worker = Thread(target=health.refresh, args=("codex",),
                        kwargs={"node_id": REMOTE, "force": True}, daemon=True)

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
        remote.refresh_harnesses.assert_called_once_with(["codex"])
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
                 {"task_id": "task", "attempt_id": "attempt", "generation": 1, "dispatch_state": "accepted"}]), \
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

    def test_scheduler_stop_waits_for_local_tick_and_stop_forwarding_only(self):
        local_entered, remote_entered, forwarding_entered = Event(), Event(), Event()
        release_local, release_remote, release_forwarding = Event(), Event(), Event()
        stop_started, stop_finished = Event(), Event()

        def reconcile(worker):
            entered, release = ((local_entered, release_local) if worker.node.is_local
                                else (remote_entered, release_remote))
            entered.set()
            release.wait(10)

        def send_stop(worker, *args, **kwargs):
            if worker.node.is_local:
                forwarding_entered.set()
                release_forwarding.wait(10)

        handles = {
            node_id: SimpleNamespace(node_id=node_id, is_local=node_id == FIXTURE_NODE_ID,
                                     client=Mock(), ensure=Mock(), binding={"nodeId": node_id})
            for node_id in (FIXTURE_NODE_ID, REMOTE)
        }
        for node in handles.values():
            node.client.next_change.side_effect = lambda _: release_remote.wait(10)
        pool = SimpleNamespace(active_ids=lambda: tuple(handles),
                               get=lambda node_id, **kwargs: handles[node_id])
        scheduler = NodeScheduler(SimpleNamespace(store=self.store, control={}), pool, live_registry=None)

        def stop():
            stop_started.set()
            scheduler.stop()
            stop_finished.set()

        stopper = Thread(target=stop, daemon=True)
        row = {"task_id": "task", "attempt_id": "attempt", "generation": 1, "dispatch_state": "accepted"}
        with patch.object(ExecutionScheduler, "_reconcile", reconcile), \
             patch.object(ExecutionScheduler, "_send_stop", send_stop), \
             patch.object(self.store, "dispatch_snapshots", return_value=[row]):
            scheduler.start()
            try:
                for entered in (local_entered, remote_entered, forwarding_entered):
                    self.assertTrue(entered.wait(5))
                stopper.start()
                self.assertTrue(stop_started.wait(5))
                self.assertFalse(stop_finished.wait(0.1), "local reconciliation is still running")
                release_local.set()
                self.assertFalse(stop_finished.wait(0.1), "local stop forwarding is still running")
                release_forwarding.set()
                self.assertTrue(stop_finished.wait(5), "remote reconciliation and hints are still blocked")
            finally:
                release_local.set()
                release_forwarding.set()
                release_remote.set()
                if stopper.ident is not None:
                    stopper.join(5)
                else:
                    scheduler.stop()
                for worker in tuple(scheduler._workers.values()):
                    worker.join(timeout=5)
                    if worker._hints.ident is not None:
                        worker._hints.join(5)
