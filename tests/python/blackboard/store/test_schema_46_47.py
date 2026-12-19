"""Schema 47 carries every legacy group rejection to its member services."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from blackboard.store.upgrade_fixture import add_schema45_node_stock, add_schema46_cooling_stock, load_fixture
from hey_my_buddy.blackboard.store.db import Database, SCHEMA_VERSION
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state


class Schema46To47Tests(unittest.TestCase):
    def test_preserves_concurrency_and_copies_rejections_to_members(self):
        with tempfile.TemporaryDirectory(prefix="schema-47-") as directory:
            state = Path(directory) / "state"
            load_fixture(state)
            fresh = Database(Path(directory) / "fresh")
            self.addCleanup(fresh.close)
            fresh.initialize()
            with closing(sqlite3.connect(state / "board.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                with db:
                    for version in range(30, 45):
                        STEPS[version](db)
                    add_schema45_node_stock(db)
                    STEPS[45](db)
                    add_schema46_cooling_stock(db)

                group_fields = "rowid,group_id,name,default_key,concurrency_limit,created_at,updated_at"
                group_rows = [tuple(row) for row in db.execute(f"SELECT {group_fields} FROM quota_groups ORDER BY rowid")]
                service_rows = [dict(row) for row in db.execute("SELECT rowid,* FROM model_services ORDER BY rowid")]
                cooldowns = [tuple(row) for row in db.execute(
                    "SELECT m.node_id,m.harness,m.provider,m.model,q.consecutive_rejections,"
                    " q.cooling_until,q.last_rejected_at,q.updated_at"
                    " FROM model_services m JOIN quota_groups q ON m.quota_group_id=q.group_id"
                    " WHERE q.consecutive_rejections>0 ORDER BY m.node_id,m.harness,m.provider,m.model",
                )]
                self.assertTrue(any(row[5] for row in cooldowns))
                self.assertTrue(any(row[5] is None for row in cooldowns))
                local_node = db.execute(
                    "SELECT node_id FROM execution_nodes WHERE is_local=1").fetchone()[0]
                remote_node = db.execute(
                    "SELECT node_id FROM execution_nodes WHERE is_local=0").fetchone()[0]
                self.assertEqual(upgrade_state(state), {"sourceSchema": 46, "targetSchema": SCHEMA_VERSION})
                for row in service_rows:
                    row["concurrency_group_id"] = row.pop("quota_group_id")
                    row["cooling_group_id"] = None
                self.assertEqual([dict(row) for row in db.execute("SELECT rowid,* FROM model_services ORDER BY rowid")],
                                 [row for row in service_rows if row["node_id"] == local_node])
                self.assertEqual([tuple(row) for row in db.execute(
                    f"SELECT {group_fields} FROM concurrency_groups ORDER BY rowid",
                )], group_rows)
                self.assertEqual([tuple(row) for row in db.execute(
                    "SELECT * FROM model_service_cooling ORDER BY node_id,harness,provider,model",
                )], [row for row in cooldowns if row[0] == local_node])
                self.assertIsNone(db.execute(
                    "SELECT 1 FROM execution_nodes WHERE node_id=?", (remote_node,)).fetchone())
                self.assertEqual(db.execute("SELECT COUNT(*) FROM cooling_groups").fetchone()[0], 0)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                schema = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
                with fresh.read() as current:
                    self.assertEqual(list(map(tuple, db.execute(schema))), list(map(tuple, current.execute(schema))))


if __name__ == "__main__":
    unittest.main()
