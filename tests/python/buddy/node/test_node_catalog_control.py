"""NodeControl catalog operations, draining revocation and sanitized inbound peers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid

from hey_my_buddy.blackboard.catalog import catalog_store, local_sync
from blackboard.catalog.test_catalog_trust import reading
from hey_my_buddy.blackboard.store.db import board_id
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.buddy.node.daemon import NodeRuntime, _BoardControl
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import decode_strict_json
from hey_my_buddy.protocol.node_control import (
    BOARD_ID_METADATA, decode_catalog_snapshot, validate_catalog_snapshot,
)

def board_id_from_store(store):
    with store.db.read() as db:
        return board_id(db)


NODE = "20000000-0000-4000-8000-000000000001"
BOARD_A = "10000000-0000-4000-8000-000000000001"
BOARD_B = "10000000-0000-4000-8000-000000000002"
TOKEN_A = "a" * 64
TOKEN_B = "b" * 64
BRIDGE = "30000000-0000-4000-8000-000000000001"


class NodeCatalogControlTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="node-catalog-", dir=os.environ["HMB_CHECKS_TMPDIR"])))
        self.board_dir = self.root / "board"
        self.store = BoardStore(self.board_dir)
        self.addCleanup(self.store.db.close)
        self.store.initialize()
        with self.store.db.write() as db:
            db.execute("UPDATE execution_nodes SET node_id=?,node_name=?,platform='linux',arch='x86_64'"
                       " WHERE is_local=1", (NODE, "fixture-node"))
        self.node_root = self.root / "node"
        self.node_root.mkdir()
        from hey_my_buddy.protocol.execution import fsync_json
        self.peer_node_id = str(uuid.uuid4())
        fsync_json(self.node_root / "node-config.json", {
            "nodeId": NODE, "nodeName": "fixture-node", "capacity": 2, "boards": {}})
        self.node = NodeRuntime(self.node_root, catalog_digest=lambda: local_sync.local_catalog_digest(self.store))
        self.node._load()
        self.addCleanup(self.node.ledger.close)
        self.node.local_board_id = board_id_from_store(self.store)
        self.node.grant_inbound({
            "boardId": BOARD_A, "token": TOKEN_A, "peerNodeId": str(uuid.uuid4()),
            "peerNodeName": "Active peer", "pairedAt": "2026-12-18T11:00:00Z", "state": "active", "bridgeId": BRIDGE,
        })
        self.node.grant_inbound({
            "boardId": BOARD_B, "token": TOKEN_B, "peerNodeId": self.peer_node_id,
            "peerNodeName": "Peer source", "pairedAt": "2026-12-18T12:00:00Z", "state": "active", "bridgeId": BRIDGE,
        })
        self.inbound_attempt = Attempt(BOARD_B, NODE, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        self.node.ledger.dispatch(self.inbound_attempt,
                                  self.inbound_attempt.fact() | {"requestSha256": "b" * 64},
                                  draining=self.node.draining)
        self.assertEqual(self.node.revoke_inbound(BOARD_B)["state"], "draining-revoked")
        self.refreshed = []

        def refresh(harnesses):
            self.refreshed.append(harnesses)
            return local_sync.local_catalog_snapshot(self.store)

        self.node.configure_catalog(
            snapshot=lambda: local_sync.local_catalog_snapshot(self.store),
            refresh=refresh,
            enable=lambda changes: local_sync.local_set_buddy_enabled(self.store, changes),
        )
        self.control = _BoardControl(self.node)
        with self.store.db.write() as db:
            db.execute("INSERT INTO harness_health(node_id,harness,status,record_json)"
                       " VALUES(?,?,?,?)", (NODE, "dsh", "ready", json.dumps({"reason": None})))
        self.store.evaluation.record_catalog(reading(efforts=("high", "max")))

    def snapshot(self, board=BOARD_A):
        fact = {"boardId": board, "nodeId": NODE}
        raw = b"".join(self.control.get_catalog_snapshot.operation(self.control, fact))
        return decode_catalog_snapshot(raw)

    def test_get_catalog_snapshot_is_read_only_and_refresh_streams_committed_snapshot(self):
        before = self.snapshot()
        validate_catalog_snapshot(before)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.refreshed, [])
        self.assertEqual(self.control.get_catalog_snapshot.operation(self.control,
                         {"boardId": BOARD_A, "nodeId": NODE}) and True, True)
        raw = b"".join(self.control.refresh_harnesses.operation(
            self.control, {"boardId": BOARD_A, "nodeId": NODE, "harnesses": ["dsh"]}))
        refreshed = decode_catalog_snapshot(raw)
        self.assertEqual(self.refreshed, [["dsh"]])
        self.assertEqual(refreshed, self.snapshot())

    def test_set_local_buddy_enabled_maps_by_tuple_and_returns_digest(self):
        before = self.snapshot()
        result = self.control.set_local_buddy_enabled.operation(self.control, {
            "boardId": BOARD_A, "nodeId": NODE,
            "changes": [{"harness": "dsh", "provider": "fixture", "model": "alpha",
                         "effort": "max", "enabled": True}],
        })
        self.assertEqual(result["results"], [{
            "harness": "dsh", "provider": "fixture", "model": "alpha", "effort": "max", "enabled": True,
        }])
        self.assertNotEqual(result["catalogDigest"], before["catalogDigest"])
        after = self.snapshot()
        self.assertEqual(after["catalogDigest"], result["catalogDigest"])
        self.assertTrue(next(item for item in after["buddies"] if item["effort"] == "max")["enabled"])
        with self.store.db.write() as db:
            db.execute("UPDATE model_services SET unavailable_code='catalog.native-unavailable',"
                       " unavailable_params_json='{}' WHERE model='alpha'")
            db.execute("UPDATE buddies SET enabled=0")
        with self.assertRaises(BoardError) as unavailable:
            self.control.set_local_buddy_enabled.operation(self.control, {
                "boardId": BOARD_A, "nodeId": NODE,
                "changes": [{"harness": "dsh", "provider": "fixture", "model": "alpha",
                             "effort": "high", "enabled": True}],
            })
        self.assertEqual(unavailable.exception.code, "BUDDY_UNAVAILABLE")

    def test_node_info_carries_the_bound_catalog_digest(self):
        info = self.control.node_info.operation(self.control, {"boardId": BOARD_A, "nodeId": NODE})
        self.assertEqual(info["catalogDigest"], local_sync.local_catalog_digest(self.store))

    def test_draining_revoked_board_is_denied_catalog_operations_and_allowed_settlement(self):
        for method, fact in (
            ("get_catalog_snapshot", {"boardId": BOARD_B, "nodeId": NODE}),
            ("refresh_harnesses", {"boardId": BOARD_B, "nodeId": NODE}),
            ("set_local_buddy_enabled", {"boardId": BOARD_B, "nodeId": NODE, "changes": []}),
        ):
            with self.subTest(method=method), self.assertRaises(BoardError) as denied:
                operation = getattr(self.control, method).operation
                result = operation(self.control, fact)
                if hasattr(result, "__iter__"):
                    list(result)
            self.assertEqual(denied.exception.code, "NODE_INBOUND_REVOKED")
        metadata = {BOARD_ID_METADATA: BOARD_B, "token": TOKEN_B}
        for target in ("get_catalog_snapshot", "refresh_harnesses", "set_local_buddy_enabled",
                       "dispatch_attempt"):
            decision = self.node._board_admission(type("Ctx", (), {
                "metadata": metadata, "target": target, "call_id": None, "transport": "ipc"})(), bridge_id=BRIDGE)
            self.assertFalse(decision._allowed)
            self.assertIn("draining", decision._message)
        for target in ("query_attempt", "cancel_attempt", "pull_archive", "cleanup_archive"):
            decision = self.node._board_admission(type("Ctx", (), {
                "metadata": metadata, "target": target, "call_id": None, "transport": "ipc"})(), bridge_id=BRIDGE)
            self.assertTrue(decision._allowed)

    def test_list_inbound_peers_is_sanitized_and_reports_active_counts(self):
        peers = self.node.list_inbound_peers()
        self.assertEqual(len(peers), 2)
        by_board = {peer["boardId"]: peer for peer in peers}
        self.assertEqual(by_board[BOARD_B], {
            "boardId": BOARD_B, "peerNodeId": self.peer_node_id, "peerNodeName": "Peer source",
            "pairedAt": "2026-12-18T12:00:00Z", "state": "draining-revoked", "activeCount": 1, "bridgeId": BRIDGE,
        })
        self.assertNotIn(TOKEN_B, json.dumps(peers))
        self.assertNotIn(TOKEN_A, json.dumps(peers))

    def test_ungranted_remote_board_and_upgrade_fence_are_enforced(self):
        ungranted = "10000000-0000-4000-8000-000000000099"
        for method, fact in (
            ("get_catalog_snapshot", {"boardId": ungranted, "nodeId": NODE}),
            ("refresh_harnesses", {"boardId": ungranted, "nodeId": NODE}),
            ("set_local_buddy_enabled", {"boardId": ungranted, "nodeId": NODE, "changes": []}),
            ("dispatch_attempt", Attempt(ungranted, NODE, str(uuid.uuid4()), str(uuid.uuid4()), 1).fact()
             | {"requestSha256": "c" * 64}),
        ):
            with self.subTest(method=method), self.assertRaises(BoardError) as denied:
                result = getattr(self.control, method).operation(self.control, fact)
                if hasattr(result, "__iter__"):
                    list(result)
            self.assertEqual(denied.exception.code, "NODE_INBOUND_REVOKED")

        self.node.upgrading = lambda: True
        for method, fact in (
            ("refresh_harnesses", {"boardId": BOARD_A, "nodeId": NODE}),
            ("set_local_buddy_enabled", {"boardId": BOARD_A, "nodeId": NODE, "changes": []}),
        ):
            with self.subTest(f"upgrade-{method}"), self.assertRaises(BoardError) as fenced:
                result = getattr(self.control, method).operation(self.control, fact)
                if hasattr(result, "__iter__"):
                    list(result)
            self.assertEqual(fenced.exception.code, "UPGRADE_IN_PROGRESS")

        self.store.upgrading = lambda: True
        with self.assertRaises(BoardError) as local_fenced:
            local_sync.local_set_buddy_enabled(self.store, [{
                "harness": "dsh", "provider": "fixture", "model": "alpha", "effort": "max", "enabled": True,
            }])
        self.assertEqual(local_fenced.exception.code, "UPGRADE_IN_PROGRESS")


if __name__ == "__main__":
    unittest.main()
