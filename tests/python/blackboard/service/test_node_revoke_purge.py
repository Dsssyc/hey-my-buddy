"""Revoking a node purges live configuration and keeps only referenced history."""
import json
import uuid

from blackboard.catalog.test_catalog_trust import reading
from blackboard.tasks.test_workflow import WorkflowTestCase
from support import FIXTURE_NODE_ID
from hey_my_buddy.blackboard.catalog import catalog_store
from hey_my_buddy.blackboard.routing.cooling import record_rejection
from hey_my_buddy.console.reads import console_snapshot_projection
from hey_my_buddy.errors import BoardError


class NodeRevokePurgeTests(WorkflowTestCase):
    def setUp(self):
        super().setUp()
        self.b = self.board()
        self.store = self.b.store
        self.now = self.store.now()

    def pair(self, name, alias=None, *, scope="shared"):
        node_id = str(uuid.uuid4())
        params = {"nodeId": node_id, "nodeName": name, "relayRoute": f"hmb-node-{node_id}",
                  "bridgeId": "00000000-0000-4000-8000-0000000000bb", "token": uuid.uuid4().hex + uuid.uuid4().hex, "accountScope": scope}
        if alias is not None:
            params["nodeAlias"] = alias
        info = {"nodeName": name, "platform": "linux", "arch": "x86_64",
                "ledgerId": str(uuid.uuid4())}
        self.store.pair_node(params, info)
        return node_id

    def catalog(self, node_id, models):
        catalog_store.record(self.b.evaluation, reading(models=models, efforts=("high",)), node_id=node_id)

    def buddy(self, node_id, model):
        with self.store.db.read() as db:
            return db.execute(
                "SELECT buddy_id FROM buddies WHERE node_id=? AND harness='dsh'"
                " AND provider='fixture' AND model=? AND effort='high'", (node_id, model)).fetchone()[0]

    def live(self):
        projection, _deadline = console_snapshot_projection(self.b.service)
        return projection

    def test_revoke_hard_deletes_unreferenced_and_tombstones_referenced_history(self):
        drop = self.pair("Drop host", "oldwin")
        self.catalog(drop, ("drop-only",))
        drop_buddy = self.buddy(drop, "drop-only")

        remote = self.pair("remote-host", "win")
        self.catalog(remote, ("remote-keep", "remote-orphan"))
        keep_buddy = self.buddy(remote, "remote-keep")
        orphan_buddy = self.buddy(remote, "remote-orphan")
        with self.store.db.read() as db:
            groups = {row["model"]: row["concurrency_group_id"] for row in db.execute(
                "SELECT model,concurrency_group_id FROM model_services WHERE node_id=?", (remote,))}
        with self.store.db.write() as db:
            db.execute(
                "UPDATE router_settings SET maintenance_buddy_id=?, profile_buddy_id=? WHERE id=1",
                (keep_buddy, orphan_buddy),
            )
            db.execute("DELETE FROM router_buddies")
            db.executemany("INSERT INTO router_buddies(position,buddy_id) VALUES(?,?)",
                           enumerate([keep_buddy, drop_buddy]))
            db.execute(
                "INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?)",
                (keep_buddy, "pin", "retained"),
            )
            db.execute(
                "INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?)",
                (orphan_buddy, "prefer", "removed"),
            )
            for node in (drop, remote):
                db.execute("INSERT INTO harness_health(node_id,harness,status,revision,record_json)"
                           " VALUES(?, 'dsh', 'ready', 1, '{}')", (node,))
                db.execute("INSERT INTO harness_account_reads(node_id,harness,checked_at)"
                           " VALUES(?, 'dsh', ?)", (node, self.now))
                db.execute("INSERT INTO buddy_infrastructure_failures(node_id,buddy_id,harness,provider,"
                           " model,effort,count,last_at) VALUES(?,?,?,?,?,'high',1,?)",
                           (node, drop_buddy if node == drop else orphan_buddy,
                            "dsh", "fixture", "drop-only" if node == drop else "remote-orphan", self.now))
            db.execute("INSERT INTO cooling_groups(group_id,name,created_at,updated_at)"
                       " VALUES('cool-group','Shared cooling',?,?)", (self.now, self.now))
            db.execute("UPDATE model_services SET cooling_group_id='cool-group' WHERE node_id=?"
                       " AND model='remote-orphan'", (remote,))
            record_rejection(db, "dsh", "fixture", {}, model="remote-orphan", node_id=remote, now=self.now)
            record_rejection(db, "dsh", "fixture", {}, model="remote-keep", node_id=remote, now=self.now)
        maintenance_task = self.b.submit_execution(
            requestId="maintenance-task", task="maintenance", adapter="command",
            argv=["true"], cwd=str(self.workdir("maintenance-task")), expectedSeconds=1800,
        )["task"]["runId"]
        with self.store.db.write() as db:
            db.execute(
                "INSERT INTO maintenance_runs(maintenance_run_id,trigger_type,buddy_id,task_id,state,"
                " started_at,finished_at) VALUES('maint-keep','manual',?,?,'completed',?,?)",
                (keep_buddy, maintenance_task, self.now, self.now),
            )
        history = self.submit(self.b, request_id="remote-history", kind="none", access="read",
                              title="Remote history", task="Read the old record")
        run_id = history["runId"]
        self.finish_turn(self.b, self.claim(self.b, run_id=run_id), seal=False)
        with self.store.db.write() as db:
            db.execute("UPDATE workflow_runs SET target_node_id=? WHERE run_id=?", (remote, run_id))
            db.execute("UPDATE attempts SET node_id=? WHERE task_id=?", (remote, run_id))

        before_revoke = self.live()
        self.assertIn(remote, {node["nodeId"] for node in before_revoke["executionNodes"]})
        self.assertIn(remote, before_revoke["harnessesByNode"])
        self.assertIn(keep_buddy, {buddy["buddyId"] for buddy in before_revoke["buddies"]})
        self.assertIn(remote, {member["nodeId"] for group in before_revoke["concurrencyGroups"]
                               for member in group["members"]})
        self.assertEqual(self.b.call("node_list", {})["bridges"], [])

        expected_cleared = (
            f"catalog-sync:{remote}",
            f"reconnection:{remote}",
            f"node-stop:{remote}",
            f"harness-discovery:{remote}:codex",
            f"harness-catalog:{remote}:codex",
        )
        for stage in expected_cleared:
            self.store.record_service_issue(stage, BoardError("C4_UNAVAILABLE", f"stale {stage}"))
        self.store.record_service_issue("catalog-sync:other-node", BoardError("C4_UNAVAILABLE", "other"))
        revoked_drop = self.store.revoke_node(drop)
        self.assertEqual(revoked_drop["trustState"], "revoked")
        revoked_remote = self.store.revoke_node(remote)
        self.assertEqual((revoked_remote["trustState"], revoked_remote["userAlias"],
                          revoked_remote["relayRoute"], revoked_remote["alias"]),
                         ("revoked", None, None, "remote-host"))

        with self.store.db.read() as db:
            for stage in expected_cleared:
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM service_issues WHERE stage=?", (stage,)).fetchone())
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM service_issues WHERE stage='catalog-sync:other-node'").fetchone())
            resolved_stages = {
                json.loads(r["payload_json"])["stage"]
                for r in db.execute("SELECT payload_json FROM events WHERE kind='service.issue_resolved'")
            }
            self.assertTrue(set(expected_cleared).issubset(resolved_stages))
            self.assertIsNone(db.execute(
                "SELECT 1 FROM execution_nodes WHERE node_id=?", (drop,)).fetchone())
            for table in ("buddies", "model_services", "model_correspondences", "catalog_current",
                          "harness_health", "harness_account_reads", "buddy_infrastructure_failures"):
                self.assertEqual(db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE node_id=?", (drop,)).fetchone()[0], 0, table)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM evaluation_preferences WHERE buddy_id=?", (drop_buddy,)).fetchone()[0],
                0)
            tombstone = db.execute("SELECT * FROM execution_nodes WHERE node_id=?", (remote,)).fetchone()
            self.assertEqual((tombstone["trust_state"], tombstone["node_name"], tombstone["alias"],
                              tombstone["relay_route"], tombstone["peer_board_id"]),
                             ("revoked", "remote-host", None, None, None))
            kept = db.execute("SELECT enabled,alias FROM buddies WHERE buddy_id=?", (keep_buddy,)).fetchone()
            self.assertEqual((kept["enabled"], kept["alias"]), (0, None))
            self.assertIsNone(db.execute(
                "SELECT 1 FROM buddies WHERE buddy_id=?", (orphan_buddy,)).fetchone())
            self.assertEqual([row[0] for row in db.execute(
                "SELECT model FROM model_services WHERE node_id=? ORDER BY model", (remote,))], ["remote-keep"])
            service = db.execute(
                "SELECT cooling_group_id FROM model_services WHERE node_id=? AND model='remote-keep'",
                (remote,)).fetchone()
            self.assertIsNone(service[0])
            self.assertIsNone(db.execute(
                "SELECT 1 FROM concurrency_groups WHERE group_id=?", (groups["remote-orphan"],)).fetchone())
            self.assertTrue(db.execute(
                "SELECT 1 FROM concurrency_groups WHERE group_id=?", (groups["remote-keep"],)).fetchone())
            self.assertEqual([row[0] for row in db.execute(
                "SELECT correspondence_id FROM model_correspondences WHERE node_id=? AND model='remote-orphan'",
                (remote,))], [])
            self.assertTrue(db.execute(
                "SELECT 1 FROM model_correspondences WHERE node_id=? AND model='remote-keep'", (remote,)
            ).fetchone())
            self.assertEqual(db.execute(
                "SELECT profile_buddy_id,maintenance_buddy_id FROM router_settings WHERE id=1").fetchone()[:],
                (None, None))
            self.assertEqual([row[0] for row in db.execute(
                "SELECT buddy_id FROM router_buddies ORDER BY position")], [])
            self.assertIsNone(db.execute(
                "SELECT 1 FROM evaluation_preferences WHERE buddy_id=?", (keep_buddy,)).fetchone())
            for table in ("catalog_current", "harness_health", "harness_account_reads",
                          "buddy_infrastructure_failures"):
                self.assertEqual(db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE node_id=?", (remote,)).fetchone()[0], 0, table)

        after = self.live()
        self.assertEqual([node["nodeId"] for node in after["executionNodes"]], [FIXTURE_NODE_ID])
        self.assertEqual(set(after["harnessesByNode"]), {FIXTURE_NODE_ID})
        self.assertFalse(any(buddy["nodeId"] == remote for buddy in after["buddies"]))
        self.assertFalse(any(member["nodeId"] == remote for group in after["concurrencyGroups"]
                             for member in group["members"]))
        self.assertFalse(any(remote in (member["nodeId"] for member in group["members"])
                             for group in after["coolingGroups"]))
        self.assertFalse(any(row["nodeId"] == remote for row in after["standaloneCooling"]))
        self.assertEqual([node["nodeId"] for node in self.b.call("node_list", {})["nodes"]],
                         [FIXTURE_NODE_ID])
        page = self.b.call("buddy_list", {"includeUnavailable": True})
        self.assertFalse(any(buddy["nodeId"] == remote for buddy in page["buddies"]))
        capacity = self.b.call("health", {})["capacity"]
        self.assertFalse(any(row["nodeId"] == remote for row in capacity["models"]))
        maintenance = after["maintenance"]["runs"]
        self.assertEqual(len(maintenance), 1)
        self.assertEqual((maintenance[0]["buddyId"], maintenance[0]["buddy"]["nodeId"],
                          maintenance[0]["buddy"]["nodeAlias"]),
                         (keep_buddy, remote, "remote-host"))

        historical = self.b.call("workflow_get", {"runId": run_id})
        self.assertEqual(historical["executionTarget"],
                         {"nodeId": remote, "alias": "remote-host", "isLocal": False})
        self.assertEqual(historical["task"]["lineage"]["executionTarget"], historical["executionTarget"])
        with self.assertRaises(BoardError) as rename:
            self.store.rename_node(remote, "hidden")
        self.assertEqual(rename.exception.code, "NODE_REVOKED")

        replacement = self.pair("Replacement", "win")
        self.assertEqual(self.store.node_record(replacement)["alias"], "win")
        self.assertEqual(self.store.node_record(replacement)["trust_state"], "active")
        with self.assertRaises(BoardError) as conflict:
            self.pair("Another", "win")
        self.assertEqual(conflict.exception.code, "ALIAS_CONFLICT")
        with self.store.db.read() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
