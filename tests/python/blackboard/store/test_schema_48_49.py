"""Schema 48 -> 49 purges revoked nodes and scopes display names to active nodes."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from blackboard.store.upgrade_fixture import load_fixture
from hey_my_buddy.blackboard.store.db import Database, SCHEMA_VERSION
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state


SCHEMA_QUERY = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
KEEP = "00000000-0000-4000-8000-0000000000a1"
DROP = "00000000-0000-4000-8000-0000000000a2"


class Schema48To49Tests(unittest.TestCase):
    def populate(self, db):
        now = "2026-12-18T00:00:00.000Z"
        local = db.execute("SELECT node_id FROM execution_nodes WHERE is_local=1").fetchone()[0]
        model_id = db.execute("SELECT model_id FROM models ORDER BY rowid LIMIT 1").fetchone()[0]
        task_id = db.execute("SELECT task_id FROM tasks ORDER BY rowid LIMIT 1").fetchone()[0]
        free_task = db.execute(
            "SELECT task_id FROM tasks WHERE task_id NOT IN (SELECT task_id FROM maintenance_runs)"
            " ORDER BY rowid LIMIT 1").fetchone()[0]
        local_buddy = db.execute(
            "SELECT buddy_id FROM buddies WHERE node_id=? ORDER BY buddy_id LIMIT 1", (local,)).fetchone()[0]
        db.execute(
            "INSERT INTO execution_nodes(node_id,node_name,alias,platform,arch,trust_state,relay_route,ledger_id,"
            " created_at,updated_at,account_scope,peer_board_id) VALUES(?,?,?,?,?,'revoked',?,?,?,?,'separate',?)",
            (KEEP, "win", "keep-alias", "linux", "x86_64", f"hmb-node-{KEEP}", "keep-ledger", now, now, "peer-keep"),
        )
        db.execute(
            "INSERT INTO execution_nodes(node_id,node_name,alias,platform,arch,trust_state,relay_route,ledger_id,"
            " created_at,updated_at,account_scope,peer_board_id) VALUES(?,?,?,?,?,'revoked',?,?,?,?,'shared',?)",
            (DROP, "win", "drop-alias", "linux", "x86_64", f"hmb-node-{DROP}", "drop-ledger", now, now, "peer-drop"),
        )
        db.execute(
            "INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,"
            " created_at,updated_at) VALUES(?,'keep-attempt',?,99,'nonce','finished','command',?,?)",
            (KEEP, task_id, now, now),
        )
        db.execute(
            "INSERT INTO cooling_groups(group_id,name,created_at,updated_at) VALUES('cooling-shared','Shared cool',?,?)",
            (now, now),
        )
        for node_id, suffix in ((KEEP, "keep"), (DROP, "drop")):
            db.execute(
                "INSERT INTO concurrency_groups(group_id,name,created_at,updated_at) VALUES(?,?,?,?)",
                (f"group-{suffix}", f"Group {suffix}", now, now),
            )
            db.execute(
                "INSERT INTO model_services(node_id,harness,provider,model,concurrency_group_id,cooling_group_id)"
                " VALUES(?,?,?,?,?,?)",
                (node_id, "codex", "openai", f"{suffix}-model", f"group-{suffix}", "cooling-shared"),
            )
            db.execute(
                "INSERT INTO model_correspondences(correspondence_id,node_id,harness,provider,model,model_id,"
                " created_at,source) VALUES(?,?,?,?,?,?,?,'same-name')",
                (f"{suffix}-corr-1", node_id, "codex", "openai", f"{suffix}-model", model_id, now),
            )
            db.execute(
                "INSERT INTO model_correspondences(correspondence_id,node_id,harness,provider,model,model_id,"
                " created_at,source) VALUES(?,?,?,?,?,?,?,'user')",
                (f"{suffix}-corr-2", node_id, "codex", "openai", f"{suffix}-model", model_id, now),
            )
            db.execute(
                "INSERT INTO model_service_cooling(node_id,harness,provider,model,consecutive_rejections,"
                " last_rejected_at,updated_at) VALUES(?,?,?,?,1,?,?)",
                (node_id, "codex", "openai", f"{suffix}-model", now, now),
            )
            db.execute(
                "INSERT INTO catalog_current(node_id,harness,sequence,status,updated_at)"
                " VALUES(?, 'codex', 1, 'complete', ?)", (node_id, now),
            )
            db.execute(
                "INSERT INTO harness_health(node_id,harness,status,revision,record_json)"
                " VALUES(?, 'codex', 'ready', 1, '{}')", (node_id,),
            )
            db.execute(
                "INSERT INTO harness_account_reads(node_id,harness,checked_at) VALUES(?, 'codex', ?)",
                (node_id, now),
            )
        db.execute(
            "INSERT INTO model_services(node_id,harness,provider,model,concurrency_group_id)"
            " VALUES(?,?,?,?,?)", (KEEP, "codex", "openai", "keep-unreferenced", "group-keep"),
        )
        db.execute(
            "INSERT INTO model_correspondences(correspondence_id,node_id,harness,provider,model,model_id,"
            " created_at,source) VALUES('unreferenced-corr',?,?,?,?,?,?,'same-name')",
            (KEEP, "codex", "openai", "keep-unreferenced", model_id, now),
        )
        db.execute(
            "INSERT INTO buddies(node_id,buddy_id,alias,harness,provider,model,effort,enabled)"
            " VALUES(?, 'keep-buddy', 'Keep buddy', 'codex', 'openai', 'keep-model', 'high', 1)", (KEEP,),
        )
        db.execute(
            "INSERT INTO buddies(node_id,buddy_id,alias,harness,provider,model,effort,enabled)"
            " VALUES(?, 'keep-orphan', 'Orphan buddy', 'codex', 'openai', 'keep-unreferenced', 'high', 1)", (KEEP,),
        )
        db.execute(
            "INSERT INTO buddies(node_id,buddy_id,alias,harness,provider,model,effort,enabled)"
            " VALUES(?, 'drop-buddy', 'Drop buddy', 'codex', 'openai', 'drop-model', 'high', 1)", (DROP,),
        )
        db.execute(
            "INSERT INTO maintenance_runs(maintenance_run_id,trigger_type,buddy_id,task_id,state,started_at,finished_at)"
            " VALUES('keep-maint','manual','keep-buddy',?,'completed',?,?)", (free_task, now, now),
        )
        db.executemany(
            "INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?)",
            [("keep-buddy", "prefer", "one"), ("keep-orphan", "exclude", "two"), ("drop-buddy", "pin", "three")],
        )
        db.execute(
            "INSERT INTO buddy_infrastructure_failures(node_id,buddy_id,harness,provider,model,effort,count,last_at)"
            " VALUES(?,'drop-buddy','codex','openai','drop-model','high',1,?)", (DROP, now),
        )
        db.execute("UPDATE router_settings SET profile_buddy_id='drop-buddy', maintenance_buddy_id='keep-buddy' WHERE id=1")
        db.execute("DELETE FROM router_buddies")
        db.executemany(
            "INSERT INTO router_buddies(position,buddy_id) VALUES(?,?)",
            enumerate([local_buddy, "drop-buddy", "keep-buddy"]),
        )
        return local, local_buddy, model_id

    def test_upgrade_purges_revoked_live_state_and_frees_alias(self):
        with tempfile.TemporaryDirectory(prefix="schema-49-") as directory:
            root = Path(directory)
            state = root / "state"
            load_fixture(state)
            with closing(sqlite3.connect(state / "board.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                for version in range(30, 48):
                    STEPS[version](db)
                with db:
                    local, local_buddy, model_id = self.populate(db)
            self.assertEqual(upgrade_state(state), {"sourceSchema": 48, "targetSchema": SCHEMA_VERSION})
            with closing(sqlite3.connect(state / "board.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], str(SCHEMA_VERSION))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual([row[0] for row in db.execute("PRAGMA integrity_check")], ["ok"])
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM execution_nodes WHERE node_id=?", (DROP,)).fetchone())
                keep = db.execute("SELECT * FROM execution_nodes WHERE node_id=?", (KEEP,)).fetchone()
                self.assertEqual((keep["trust_state"], keep["alias"], keep["relay_route"], keep["peer_board_id"],
                                  keep["node_name"], keep["account_scope"]),
                                 ("revoked", None, None, None, "win", "separate"))
                self.assertEqual([row[0] for row in db.execute(
                    "SELECT buddy_id FROM buddies WHERE node_id=? ORDER BY buddy_id", (KEEP,)
                )], ["keep-buddy"])
                kept = db.execute("SELECT enabled,alias FROM buddies WHERE buddy_id='keep-buddy'").fetchone()
                self.assertEqual((kept["enabled"], kept["alias"]), (0, None))
                self.assertEqual([row[0] for row in db.execute(
                    "SELECT buddy_id FROM buddies WHERE node_id=?", (DROP,))], [])
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT model,concurrency_group_id,cooling_group_id FROM model_services WHERE node_id=?"
                    " ORDER BY model", (KEEP,))], [("keep-model", "group-keep", None)])
                self.assertEqual([row[0] for row in db.execute(
                    "SELECT model FROM model_services WHERE node_id=?", (DROP,))], [])
                self.assertFalse(db.execute(
                    "SELECT 1 FROM concurrency_groups WHERE group_id='group-drop'").fetchone())
                self.assertTrue(db.execute(
                    "SELECT 1 FROM concurrency_groups WHERE group_id='group-keep'").fetchone())
                self.assertEqual([row[0] for row in db.execute(
                    "SELECT correspondence_id FROM model_correspondences WHERE node_id IN (?,?)"
                    " ORDER BY correspondence_id", (KEEP, DROP)
                )], ["keep-corr-1", "keep-corr-2"])
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT node_id,model FROM model_service_cooling WHERE node_id IN (?,?) ORDER BY node_id,model",
                    (KEEP, DROP))], [(KEEP, "keep-model")])
                for table in ("catalog_current", "harness_health", "harness_account_reads",
                              "buddy_infrastructure_failures"):
                    self.assertEqual(db.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE node_id IN (?,?)", (KEEP, DROP)
                    ).fetchone()[0], 0, table)
                self.assertEqual(tuple(db.execute(
                    "SELECT profile_buddy_id,maintenance_buddy_id FROM router_settings WHERE id=1").fetchone()),
                    (None, None))
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT position,buddy_id FROM router_buddies ORDER BY position")], [(0, local_buddy)])
                self.assertEqual(db.execute(
                    "SELECT COUNT(*) FROM evaluation_preferences WHERE buddy_id IN"
                    " ('keep-buddy','keep-orphan','drop-buddy')").fetchone()[0], 0)
                with db:
                    db.execute(
                        "INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)"
                        " VALUES('new-active','win','linux','x86_64',?,?)",
                        ("2026-12-19T00:00:00.000Z", "2026-12-19T00:00:00.000Z"))
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute(
                            "INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)"
                            " VALUES('new-duplicate','win','linux','x86_64',?,?)",
                            ("2026-12-19T00:00:00.000Z", "2026-12-19T00:00:00.000Z"))
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute(
                            "INSERT INTO execution_nodes(node_id,node_name,alias,platform,arch,created_at,updated_at)"
                            " VALUES('new-alias','other','win','linux','x86_64',?,?)",
                            ("2026-12-19T00:00:00.000Z", "2026-12-19T00:00:00.000Z"))
                    db.execute("UPDATE execution_nodes SET alias='best' WHERE node_id='new-active'")
            fresh = Database(root / "fresh")
            self.addCleanup(fresh.close)
            fresh.initialize()
            with fresh.read() as base, closing(sqlite3.connect(state / "board.sqlite3")) as upgraded:
                self.assertEqual([tuple(row) for row in upgraded.execute(SCHEMA_QUERY)],
                                 [tuple(row) for row in base.execute(SCHEMA_QUERY)])
            self.assertTrue(model_id)
            self.assertTrue(local)


if __name__ == "__main__":
    import unittest
    unittest.main()
