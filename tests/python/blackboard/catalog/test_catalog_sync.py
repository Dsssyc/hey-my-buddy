"""Single-source catalog snapshot, digest, mirror ingestion and zero-echo changes."""
from __future__ import annotations

import json
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from support import BoardTestCase, FakeClock, catalog_buddy_id
from blackboard.catalog.test_catalog_trust import reading
from hey_my_buddy.blackboard.catalog import catalog, catalog_store, local_sync
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.protocol.node_control import (
    canonical_catalog_facts, catalog_snapshot_digest, validate_catalog_snapshot,
)

REMOTE = "00000000-0000-4000-8000-000000000045"


def snapshot_facts(*, harness_status="ready", enabled=True, pending_since=None, confirmed_absent_at=None,
                   description="fixture model", efforts=("high", "max"), unavailable=None,
                   catalog_status="complete", account_status="confirmed"):
    facts = {
        "harnesses": [{"harness": "dsh", "status": harness_status, "reason": None}],
        "catalogCurrent": [{"harness": "dsh", "status": catalog_status, "accountStatus": account_status,
                            "reason": None, "content": None}],
        "modelServices": [{
            "harness": "dsh", "provider": "fixture", "model": "alpha",
            "description": description, "contextWindow": 128000,
            "inputModalities": ["text"], "unavailable": unavailable,
            "unavailableContent": None, "pendingSince": pending_since,
            "confirmedAbsentAt": confirmed_absent_at,
        }],
        "buddies": [{"harness": "dsh", "provider": "fixture", "model": "alpha", "effort": effort,
                     "effortRank": rank, "retired": False, "enabled": enabled}
                    for rank, effort in enumerate(efforts)],
    }
    facts = canonical_catalog_facts(facts)
    return {**facts, "catalogDigest": catalog_snapshot_digest(facts)}


class CatalogSnapshotTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.board = self.board(clock=self.clock)
        self.store = self.board.store
        self.evaluation = self.board.evaluation

    def pair_remote(self, *, account_scope="shared"):
        node_id = REMOTE
        params = {"nodeId": node_id, "nodeName": "remote", "relayRoute": f"hmb-node-{node_id}",
                  "token": "a" * 64, "accountScope": account_scope, "bridgeId": "00000000-0000-4000-8000-0000000000bb"}
        info = {"nodeName": "remote", "platform": "linux", "arch": "x86_64",
                "ledgerId": str(uuid.uuid4())}
        self.store.pair_node(params, info)
        return node_id

    def test_canonical_digest_excludes_timestamps_paths_aliases_preferences_and_sequence(self):
        self.evaluation.record_catalog(reading(efforts=("high", "max")))
        local_id = self.store.list_nodes()[0]["nodeId"]

        def set_record(observed, manual, fingerprint, checked):
            record = {"reason": None, "manualPath": manual, "executable": manual,
                      "command": [manual], "locationFingerprint": fingerprint,
                      "lastProbe": {"status": "complete", "observedAt": observed, "reason": None},
                      "billingByProvider": {"fixture": {"kind": "subscription", "source": "x",
                                                        "observedAt": observed}}}
            with self.store.db.write() as db:
                db.execute("UPDATE harness_health SET record_json=?,manual_path=?,checked_at=?,expires_at=?,"
                           "scan_after=? WHERE node_id=? AND harness='dsh'",
                           (json.dumps(record), manual, checked, checked, checked, local_id))
                db.execute("UPDATE catalog_current SET sequence=sequence+1,updated_at=?,read_at=?"
                           " WHERE node_id=? AND harness='dsh'", (observed, observed, local_id))
                db.execute("UPDATE buddies SET alias=? WHERE node_id=? AND harness='dsh'",
                           ("alias " + observed, local_id))

        set_record("2026-01-01T00:00:00Z", "/private/one/dsh", "fp-one", "2026-01-01T00:00:00Z")
        with self.store.db.write() as db:
            buddy_id = db.execute("SELECT buddy_id FROM buddies WHERE harness='dsh' LIMIT 1").fetchone()[0]
            db.execute("INSERT OR REPLACE INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?)",
                       (buddy_id, "prefer", "note one"))
        with self.store.db.read() as db:
            first = catalog_store.local_catalog_snapshot(db)
            digest = first["catalogDigest"]
        self.assertEqual(digest, catalog_snapshot_digest(first))
        validate_catalog_snapshot(first)
        self.assertNotIn("manualPath", first["harnesses"][0])
        self.assertNotIn("executable", first["harnesses"][0])

        set_record("2026-05-05T05:05:05Z", "/private/two/dsh", "fp-two", "2026-05-05T05:05:05Z")
        with self.store.db.write() as db:
            db.execute("UPDATE evaluation_preferences SET note='note two' WHERE buddy_id=?", (buddy_id,))
        with self.store.db.read() as db:
            second = catalog_store.local_catalog_snapshot(db)
        self.assertEqual(second["catalogDigest"], digest)
        self.assertNotIn("observedAt", json.dumps(second["harnesses"]))
        self.assertNotIn("/private", json.dumps(second))

        with self.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=1-enabled WHERE harness='dsh' AND effort='high'")
        with self.store.db.read() as db:
            self.assertNotEqual(catalog_store.local_catalog_snapshot(db)["catalogDigest"], digest)
        with self.store.db.write() as db:
            db.execute("UPDATE catalog_current SET account_status='not-applicable' WHERE harness='dsh'")
        with self.store.db.read() as db:
            third = catalog_store.local_catalog_snapshot(db)["catalogDigest"]
        with self.store.db.write() as db:
            db.execute("UPDATE model_services SET pending_since='2026-01-01T00:00:00Z' WHERE harness='dsh'")
        with self.store.db.read() as db:
            self.assertNotEqual(catalog_store.local_catalog_snapshot(db)["catalogDigest"], third)

    def test_remote_mirror_preserves_local_ids_alias_preferences_groups_and_timers(self):
        node_id = self.pair_remote()
        snapshot = snapshot_facts()
        local_digest_before = self.digest_local()
        with self.store.db.read() as db:
            before_events = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
        self.assertTrue(catalog_store.apply_remote_catalog_snapshot(self.store, node_id, snapshot))
        with self.store.db.read() as db:
            after_events = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM buddies WHERE node_id=? ORDER BY effort", (node_id,))]
            service = dict(db.execute(
                "SELECT concurrency_group_id,pending_since,confirmed_absent_at FROM model_services"
                " WHERE node_id=? AND harness='dsh' AND provider='fixture' AND model='alpha'",
                (node_id,)).fetchone())
            health = dict(db.execute(
                "SELECT checked_at,record_json FROM harness_health WHERE node_id=? AND harness='dsh'",
                (node_id,)).fetchone())
            current = dict(db.execute(
                "SELECT * FROM catalog_current WHERE node_id=? AND harness='dsh'", (node_id,)).fetchone())
        self.assertEqual(after_events, before_events)
        self.assertEqual(self.digest_local(), local_digest_before)
        self.assertEqual([row["enabled"] for row in rows], [1, 1])
        buddy_id = rows[0]["buddy_id"]
        with self.store.db.write() as db:
            db.execute("UPDATE buddies SET alias='My remote' WHERE buddy_id=?", (buddy_id,))
            db.execute("INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?)",
                       (buddy_id, "prefer", "keep local note"))

        updated = snapshot_facts(enabled=False, pending_since="2026-02-01T00:00:00Z")
        self.assertTrue(catalog_store.apply_remote_catalog_snapshot(self.store, node_id, updated))
        with self.store.db.read() as db:
            after_rows = [dict(row) for row in db.execute(
                "SELECT * FROM buddies WHERE node_id=? ORDER BY effort", (node_id,))]
            preference = dict(db.execute(
                "SELECT buddy_id,mode,note FROM evaluation_preferences WHERE buddy_id=?", (buddy_id,)).fetchone())
            after_service = dict(db.execute(
                "SELECT concurrency_group_id,pending_since,confirmed_absent_at FROM model_services"
                " WHERE node_id=? AND harness='dsh' AND provider='fixture' AND model='alpha'",
                (node_id,)).fetchone())
            after_health = dict(db.execute(
                "SELECT checked_at,record_json FROM harness_health WHERE node_id=? AND harness='dsh'",
                (node_id,)).fetchone())
        self.assertEqual([row["buddy_id"] for row in after_rows], [row["buddy_id"] for row in rows])
        self.assertEqual(after_rows[0]["alias"], "My remote")
        self.assertEqual(after_rows[0]["enabled"], 0)
        self.assertEqual(preference, {"buddy_id": buddy_id, "mode": "prefer", "note": "keep local note"})
        self.assertEqual(after_service["concurrency_group_id"], service["concurrency_group_id"])
        self.assertEqual(after_service["pending_since"], "2026-02-01T00:00:00Z")
        self.assertIsNone(after_service["confirmed_absent_at"])
        self.assertEqual(after_health, health)

        repeated = snapshot_facts(enabled=False, pending_since="2020-01-01T00:00:00Z",
                                 confirmed_absent_at=None)
        for _ in range(5):
            self.assertTrue(catalog_store.apply_remote_catalog_snapshot(self.store, node_id, repeated))
        self.clock.advance(catalog.CONFIRMATION_SECONDS + 60)
        for _ in range(3):
            with self.store.db.read() as db:
                pulled = catalog_store.local_catalog_snapshot(db, node_id=node_id)
            self.assertTrue(catalog_store.apply_remote_catalog_snapshot(self.store, node_id, pulled))
        with self.store.db.read() as db:
            final = dict(db.execute(
                "SELECT pending_since,confirmed_absent_at FROM model_services"
                " WHERE node_id=? AND harness='dsh' AND provider='fixture' AND model='alpha'",
                (node_id,)).fetchone())
        self.assertEqual(final, {"pending_since": "2020-01-01T00:00:00Z", "confirmed_absent_at": None})

    def digest_local(self):
        with self.store.db.read() as db:
            return catalog_store.catalog_digest(db)

    def test_snapshot_rejects_a_tampered_digest_at_the_boundary(self):
        snapshot = snapshot_facts()
        snapshot["buddies"][0]["enabled"] = False
        with self.assertRaises(ValueError):
            validate_catalog_snapshot(snapshot)

    def test_local_catalog_change_publishes_once_and_mirror_writes_never_echo(self):
        node_id = self.pair_remote()
        self.evaluation.record_catalog(reading(efforts=("high", "max")))
        root = self.workdir("node-runtime") / "local-node"
        root.mkdir(parents=True, exist_ok=True)
        local_id = self.store.list_nodes()[0]["nodeId"]
        from hey_my_buddy.protocol.execution import fsync_json
        fsync_json(root / "node-config.json", {"nodeId": local_id, "nodeName": "local", "capacity": 2,
                                               "boards": {}})
        node = NodeRuntime(root, catalog_digest=lambda: local_sync.local_catalog_digest(self.store))
        node._load()
        self.addCleanup(node.ledger.close)
        node.supervisor = SimpleNamespace(tick=lambda: None)
        published = []

        class Publisher:
            def publish(self, hint):
                del hint
                published.append(1)

        node._publishers[('fixture', 'generation')] = Publisher()
        thread = threading.Thread(target=node._monitor, name="test-node-monitor", daemon=True)
        thread.start()
        try:
            def wait_for(match, timeout=5):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if match():
                        return
                    time.sleep(0.02)
                self.fail("node_changed publication did not arrive")

            wait_for(lambda: bool(published))
            baseline = len(published)
            snapshot = snapshot_facts()
            self.assertTrue(catalog_store.apply_remote_catalog_snapshot(self.store, node_id, snapshot))
            time.sleep(0.7)
            self.assertEqual(len(published), baseline)
            self.assertTrue(catalog_store.apply_remote_catalog_snapshot(
                self.store, node_id, snapshot_facts(enabled=False)))
            time.sleep(0.7)
            self.assertEqual(len(published), baseline)
            with self.store.db.write() as db:
                db.execute("UPDATE buddies SET enabled=1-enabled WHERE node_id=?", (local_id,))
            wait_for(lambda: len(published) > baseline)
            self.assertEqual(len(published), baseline + 1)
        finally:
            node._closing.set()
            node.wake.set()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
