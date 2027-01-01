"""Remote buddy enablement passthrough: offline reads, partial saves and stale replies."""
from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace

from support import BoardTestCase, catalog_buddy_id
from blackboard.catalog.test_catalog_trust import reading
from blackboard.catalog.test_catalog_sync import snapshot_facts
from hey_my_buddy.blackboard.catalog import catalog_store
from hey_my_buddy.errors import BoardError


class _Handle:
    def __init__(self, node_id, action):
        self.node_id = node_id
        self.action = action
        self.calls = []

    def set_local_buddy_enabled(self, changes):
        self.calls.append(changes)
        return self.action(changes)


class _Pool:
    def __init__(self, local_id, handles):
        self.local = SimpleNamespace(node_id=local_id)
        self.handles = handles

    def active_ids(self):
        return tuple(self.handles)

    def get(self, node_id):
        return self.handles[node_id]


class UserPolicyRemoteTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.board = self.board()
        self.store = self.board.store
        self.evaluation = self.board.evaluation
        self.local_id = self.store.list_nodes()[0]["nodeId"]
        self.evaluation.record_catalog(reading(efforts=("high", "max")))
        self.local_buddy = self.buddy_id(self.local_id, "high")

    def pair(self, name):
        node_id = str(uuid.uuid4())
        self.store.pair_node({
            "nodeId": node_id, "nodeName": name, "relayRoute": f"hmb-node-{node_id}",
            "bridgeId": "00000000-0000-4000-8000-0000000000bb", "token": uuid.uuid4().hex + uuid.uuid4().hex,
        }, {"nodeName": name, "platform": "linux", "arch": "x86_64", "ledgerId": str(uuid.uuid4())})
        snapshot = snapshot_facts(enabled=False)
        catalog_store.apply_remote_catalog_snapshot(self.store, node_id, snapshot)
        return node_id

    def buddy_id(self, node_id, effort):
        with self.store.db.read() as db:
            return db.execute(
                "SELECT buddy_id FROM buddies WHERE node_id=? AND harness='dsh' AND provider='fixture'"
                " AND model='alpha' AND effort=?", (node_id, effort)).fetchone()[0]

    def set_enabled(self, node_id, effort, enabled):
        with self.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=? WHERE node_id=? AND effort=?",
                       (int(enabled), node_id, effort))

    def enabled(self, node_id, effort):
        with self.store.db.read() as db:
            return bool(db.execute("SELECT enabled FROM buddies WHERE node_id=? AND effort=?",
                                   (node_id, effort)).fetchone()[0])

    def publish(self, **params):
        return self.board.console_call("user_policy_publish", params)

    def test_offline_remote_enable_is_refused_without_mutating_mirror(self):
        remote = self.pair("remote")
        buddy = self.buddy_id(remote, "high")

        def offline(_changes):
            raise BoardError("NODE_CONTROL_UNAVAILABLE", "Remote node is offline")

        self.board.service.nodes = _Pool(self.local_id, {remote: _Handle(remote, offline)})
        with self.assertRaises(BoardError) as refused:
            self.publish(commandId="offline-enable", buddySettings=[
                {"buddyId": buddy, "enabled": True}])
        self.assertEqual(refused.exception.code, "NODE_CONTROL_UNAVAILABLE")
        self.assertFalse(self.enabled(remote, "high"))

    def test_offline_alias_preferences_and_node_settings_stay_editable(self):
        remote = self.pair("remote")
        buddy = self.buddy_id(remote, "high")
        other = self.buddy_id(remote, "max")
        self.set_enabled(remote, "high", True)
        self.board.service.nodes = _Pool(self.local_id, {remote: _Handle(
            remote, lambda _changes: (_ for _ in ()).throw(AssertionError("no remote RPC expected")))})
        result = self.publish(
            commandId="offline-local-fields",
            buddySettings=[{"buddyId": buddy, "alias": "Remote favourite"}],
            preferenceChanges=[
                {"buddyId": buddy, "mode": "pin", "note": "always use"},
                {"buddyId": other, "mode": "exclude", "note": "skip"},
            ],
            nodeSettings=[{"nodeId": remote, "alias": "Laptop"}],
        )
        self.assertTrue(result["published"])
        self.assertNotIn("remoteResults", result)
        with self.store.db.read() as db:
            self.assertEqual(db.execute("SELECT alias FROM buddies WHERE buddy_id=?", (buddy,)).fetchone()[0],
                             "Remote favourite")
            prefs = {row["buddy_id"]: (row["mode"], row["note"]) for row in db.execute(
                "SELECT buddy_id,mode,note FROM evaluation_preferences WHERE buddy_id IN (?,?)", (buddy, other))}
            self.assertEqual(prefs, {buddy: ("pin", "always use"), other: ("exclude", "skip")})
            node = db.execute("SELECT alias FROM execution_nodes WHERE node_id=?", (remote,)).fetchone()[0]
        self.assertEqual(node, "Laptop")

    def test_remote_buddy_unavailable_propagates_without_mirror_change(self):
        remote = self.pair("remote")
        buddy = self.buddy_id(remote, "high")
        self.board.service.nodes = _Pool(self.local_id, {remote: _Handle(
            remote, lambda _changes: (_ for _ in ()).throw(
                BoardError("BUDDY_UNAVAILABLE", "This buddy is not currently available")))})
        with self.assertRaises(BoardError) as refused:
            self.publish(commandId="unavailable", buddySettings=[{"buddyId": buddy, "enabled": True}])
        self.assertEqual(refused.exception.code, "BUDDY_UNAVAILABLE")
        self.assertFalse(self.enabled(remote, "high"))

    def test_mixed_multi_node_save_commits_confirmed_nodes_and_local_edits(self):
        first = self.pair("first")
        second = self.pair("second")
        first_buddy = self.buddy_id(first, "high")
        second_buddy = self.buddy_id(second, "high")

        def confirmed(changes):
            return {"results": [{**change} for change in changes], "catalogDigest": "0" * 64}

        def offline(_changes):
            raise BoardError("C4_UNAVAILABLE", "Board networking is disabled")

        self.board.service.nodes = _Pool(self.local_id, {
            first: _Handle(first, confirmed),
            second: _Handle(second, offline),
        })
        result = self.publish(
            commandId="mixed-save",
            buddySettings=[{"buddyId": first_buddy, "enabled": True},
                           {"buddyId": second_buddy, "enabled": True}],
            preferenceChanges=[{"buddyId": self.local_buddy, "mode": "prefer", "note": "local note"}],
        )
        self.assertTrue(result["published"])
        self.assertEqual([(item["nodeId"], item["status"]) for item in result["remoteResults"]],
                         [(first, "confirmed"), (second, "offline")])
        self.assertEqual(result["remoteResults"][1]["error"]["code"], "NODE_OFFLINE")
        self.assertTrue(self.enabled(first, "high"))
        self.assertFalse(self.enabled(second, "high"))
        with self.store.db.read() as db:
            self.assertEqual(db.execute("SELECT mode FROM evaluation_preferences WHERE buddy_id=?",
                                        (self.local_buddy,)).fetchone()[0], "prefer")
        # A confirmed node's save is replayed from its receipt without a second RPC.
        handle = self.board.service.nodes.get(first)
        self.assertEqual(self.publish(
            commandId="mixed-save",
            buddySettings=[{"buddyId": first_buddy, "enabled": True},
                           {"buddyId": second_buddy, "enabled": True}],
            preferenceChanges=[{"buddyId": self.local_buddy, "mode": "prefer", "note": "local note"}],
        )["duplicate"], True)
        self.assertEqual(len(handle.calls), 1)

    def test_late_rpc_response_cannot_overwrite_newer_local_mirror_state(self):
        remote = self.pair("slow")
        buddy = self.buddy_id(remote, "high")
        entered = threading.Event()
        release = threading.Event()
        order = []

        def action(changes):
            enabled = changes[0]["enabled"]
            if enabled:
                order.append("old-start")
                entered.set()
                self.assertTrue(release.wait(10))
                order.append("old-finish")
            else:
                order.append("new-finish")
            return {"results": [{**change} for change in changes],
                    "catalogDigest": "1" * 64 if enabled else "2" * 64}

        self.board.service.nodes = _Pool(self.local_id, {remote: _Handle(remote, action)})
        errors = []

        def older():
            try:
                self.publish(commandId="older", buddySettings=[{"buddyId": buddy, "enabled": True}])
            except Exception as error:  # pragma: no cover - surfaced below
                errors.append(error)

        thread = threading.Thread(target=older)
        thread.start()
        self.assertTrue(entered.wait(5))
        self.publish(commandId="newer", buddySettings=[{"buddyId": buddy, "enabled": False}])
        self.assertFalse(self.enabled(remote, "high"))
        release.set()
        thread.join(10)
        self.assertEqual(errors, [])
        self.assertFalse(self.enabled(remote, "high"))
        self.assertEqual(order, ["old-start", "new-finish", "old-finish"])
