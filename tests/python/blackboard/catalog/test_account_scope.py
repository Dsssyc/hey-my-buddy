"""Node accountScope concurrency grouping and preview/split operations."""
from __future__ import annotations

import json
import uuid

from support import BoardTestCase
from blackboard.catalog.test_catalog_trust import reading
from hey_my_buddy.blackboard.catalog import catalog_store
from hey_my_buddy.blackboard.service.service import CONTROL_OPERATIONS
from hey_my_buddy.console.server import CONSOLE_OPERATIONS
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json


class AccountScopeTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.board = self.board()
        self.store = self.board.store
        self.evaluation = self.board.evaluation
        self.local_id = self.store.list_nodes()[0]["nodeId"]
        self.now = "2026-01-01T00:00:00.000Z"

    def pair(self, name, *, scope="shared"):
        node_id = str(uuid.uuid4())
        self.store.pair_node({
            "nodeId": node_id, "nodeName": name, "relayRoute": f"hmb-node-{node_id}",
            "bridgeId": "00000000-0000-4000-8000-0000000000bb", "token": uuid.uuid4().hex + uuid.uuid4().hex, "accountScope": scope,
        }, {"nodeName": name, "platform": "linux", "arch": "x86_64", "ledgerId": str(uuid.uuid4())})
        return node_id

    def record(self, node_id, *, model="alpha", efforts=("high", "max")):
        payload = reading(models=(model,), efforts=efforts)
        sequence = catalog_store.begin(self.evaluation, node_id=node_id)["sequence"]
        catalog_store.record(self.evaluation, payload, sequence, node_id=node_id)

    def group_for(self, node_id, model="alpha"):
        with self.store.db.read() as db:
            row = db.execute(
                "SELECT m.concurrency_group_id,g.name,g.default_key,g.concurrency_limit"
                " FROM model_services m JOIN concurrency_groups g ON g.group_id=m.concurrency_group_id"
                " WHERE m.node_id=? AND m.harness='dsh' AND m.provider='fixture' AND m.model=?",
                (node_id, model)).fetchone()
        return dict(row)

    def test_separate_scope_uses_its_own_default_group_and_never_merges(self):
        self.record(self.local_id)
        local_group = self.group_for(self.local_id)
        shared_remote = self.pair("shared-remote")
        self.record(shared_remote)
        self.assertEqual(self.group_for(shared_remote)["concurrency_group_id"],
                         local_group["concurrency_group_id"])

        separate = self.pair("separate-remote", scope="separate")
        self.record(separate)
        separate_group = self.group_for(separate)
        self.assertNotEqual(separate_group["concurrency_group_id"], local_group["concurrency_group_id"])
        self.assertEqual(separate_group["default_key"],
                         canonical_json((separate, "dsh", "fixture", "alpha")))
        self.assertEqual(separate_group["name"], "separate-remote / dsh / fixture / alpha")

        # The separate node's group is never borrowed by a shared node even when
        # no other shared member exists for a new model identity.
        self.record(separate, model="beta")
        other_shared = self.pair("other-shared")
        self.record(other_shared, model="beta")
        separate_beta = self.group_for(separate, "beta")
        shared_beta = self.group_for(other_shared, "beta")
        self.assertNotEqual(shared_beta["concurrency_group_id"], separate_beta["concurrency_group_id"])
        self.assertEqual(shared_beta["default_key"], canonical_json(["dsh", "fixture", "beta"]))
        # Calling the default group again is idempotent.
        with self.store.db.write() as db:
            again = catalog_store.default_concurrency_group(
                db, separate, "dsh", "fixture", "alpha", self.now)
        self.assertEqual(again, separate_group["concurrency_group_id"])

    def test_preview_and_split_preserve_custom_limit_and_report_exact_members(self):
        self.assertIn("node_account_scope", CONTROL_OPERATIONS)
        self.assertIn("node_account_scope", CONSOLE_OPERATIONS)
        self.record(self.local_id)
        remote = self.pair("remote-shared")
        self.record(remote)
        with self.store.db.write() as db:
            db.execute("UPDATE buddies SET enabled=1 WHERE node_id=? AND retired=0", (remote,))
            group_id = db.execute(
                "SELECT concurrency_group_id FROM model_services WHERE node_id=? AND model='alpha'",
                (remote,)).fetchone()[0]
            db.execute("UPDATE concurrency_groups SET concurrency_limit=5 WHERE group_id=?", (group_id,))
            before_events = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]

        preview = self.board.call("node_account_scope", {
            "nodeId": remote, "accountScope": "separate", "preview": True, "splitExisting": True})
        self.assertTrue(preview["preview"])
        self.assertEqual(preview["accountScope"], "separate")
        self.assertEqual(preview["currentAccountScope"], "shared")
        members = preview["affectedMembers"]
        self.assertEqual(len(members), 1)
        self.assertEqual({key: members[0][key] for key in (
            "harness", "provider", "model", "currentGroupId", "currentGroupName",
            "currentLimit", "enabledEffortCount")}, {
            "harness": "dsh", "provider": "fixture", "model": "alpha",
            "currentGroupId": group_id, "currentGroupName": "dsh / fixture / alpha",
            "currentLimit": 5, "enabledEffortCount": 2,
        })
        self.assertEqual(self.store.node_record(remote)["account_scope"], "shared")
        self.assertEqual(self.group_for(remote)["concurrency_group_id"], group_id)
        with self.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0],
                             before_events)

        applied = self.board.console_call("node_account_scope", {
            "nodeId": remote, "accountScope": "separate", "preview": False, "splitExisting": True})
        self.assertFalse(applied["preview"])
        self.assertEqual(self.store.node_record(remote)["account_scope"], "separate")
        moved = self.group_for(remote)
        self.assertNotEqual(moved["concurrency_group_id"], group_id)
        self.assertEqual(moved["concurrency_limit"], 5)
        self.assertEqual(moved["name"], "remote-shared / dsh / fixture / alpha")
        # The local member keeps the original shared group and its custom limit.
        remaining = self.group_for(self.local_id)
        self.assertEqual(remaining["concurrency_group_id"], group_id)
        self.assertEqual(remaining["concurrency_limit"], 5)
        self.assertEqual([item["model"] for item in applied["splitMembers"]], ["alpha"])
        with self.store.db.write() as db:
            events = db.execute("SELECT kind FROM events ORDER BY seq DESC LIMIT 1").fetchone()[0]
        self.assertEqual(events, "node.account_scope_changed")

        with self.assertRaises(BoardError) as local_refused:
            self.board.call("node_account_scope", {"nodeId": self.local_id, "accountScope": "separate"})
        self.assertEqual(local_refused.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(BoardError) as preview_refused:
            self.board.call("node_account_scope", {
                "nodeId": self.local_id, "accountScope": "separate", "preview": True})
        self.assertEqual(preview_refused.exception.code, "INVALID_ARGUMENT")
        # Without splitExisting the existing members stay grouped but the node scope changes.
        other = self.pair("other-remote")
        self.record(other)
        result = self.board.call("node_account_scope", {
            "nodeId": other, "accountScope": "separate", "preview": False, "splitExisting": False})
        self.assertEqual(result["splitMembers"], [])
        self.assertEqual(self.store.node_record(other)["account_scope"], "separate")
        self.assertEqual(self.group_for(other)["concurrency_group_id"], group_id)

    def test_switching_last_owner_to_separate_releases_shared_default_key(self):
        remote = self.pair("remote-only", scope="shared")
        self.record(remote)
        remote_group = self.group_for(remote)
        self.assertEqual(remote_group["default_key"], canonical_json(("dsh", "fixture", "alpha")))

        catalog_store.set_account_scope(self.store, {
            "nodeId": remote, "accountScope": "separate", "preview": False, "splitExisting": False})
        self.assertIsNone(self.group_for(remote)["default_key"])

        self.record(self.local_id)
        local_group = self.group_for(self.local_id)
        self.assertNotEqual(local_group["concurrency_group_id"], remote_group["concurrency_group_id"])
        self.assertEqual(local_group["default_key"], canonical_json(("dsh", "fixture", "alpha")))
