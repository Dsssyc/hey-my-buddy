"""Schema 46 preserves node identity and confines harness paths to the local node."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from blackboard.store.upgrade_fixture import add_schema45_node_stock, load_fixture
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state


class Schema45To46Tests(unittest.TestCase):
    def test_upgrade_preserves_node_rows_and_removes_only_remote_paths(self):
        with tempfile.TemporaryDirectory(prefix="schema-46-") as directory:
            state = Path(directory) / "state"
            load_fixture(state)
            with closing(sqlite3.connect(state / "board.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                with db:
                    for version in range(30, 45):
                        STEPS[version](db)
                    local, remote = add_schema45_node_stock(db)
                before = [dict(row) for row in db.execute("SELECT rowid,* FROM execution_nodes ORDER BY rowid")]
                local_health, remote_health = [dict(db.execute(
                    "SELECT rowid,* FROM harness_health WHERE node_id=? AND harness='codex'", (node_id,)
                ).fetchone()) for node_id in (local, remote)]
                with patch("hey_my_buddy.blackboard.store.upgrade.SCHEMA_VERSION", 46):
                    self.assertEqual(upgrade_state(state), {"sourceSchema": 45, "targetSchema": 46})
                for row in before:
                    row["node_name"] = row["alias"]
                    row["alias"] = None
                self.assertEqual([dict(row) for row in db.execute(
                    "SELECT rowid,* FROM execution_nodes ORDER BY rowid")], before)
                self.assertEqual(dict(db.execute("SELECT rowid,* FROM harness_health WHERE rowid=?",
                                                 (local_health["rowid"],)).fetchone()), local_health)
                after = dict(db.execute("SELECT rowid,* FROM harness_health WHERE rowid=?",
                                        (remote_health["rowid"],)).fetchone())
                candidate = {"source": "path", "status": "ready", "reason": None}
                self.assertEqual(json.loads(after.pop("record_json")), {
                    "version": "1.2.3", "candidates": [candidate],
                    "lastProbe": {"status": "unknown", "candidates": [candidate]},
                })
                remote_health.pop("record_json")
                self.assertEqual(after, remote_health | {"manual_path": None})

                for field, value in (("node_name", ""), ("node_name", None), ("alias", "  "), ("alias", "local")):
                    with self.subTest(field=field, value=value), self.assertRaises(sqlite3.IntegrityError):
                        db.execute(f"UPDATE execution_nodes SET {field}=? WHERE node_id=?", (value, remote))
                db.execute("UPDATE execution_nodes SET alias='Alternate' WHERE node_id=?", (remote,))
                # An original name can match another node's name while its alias is set.
                db.execute("UPDATE execution_nodes SET node_name='local' WHERE node_id=?", (remote,))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE execution_nodes SET alias=NULL WHERE node_id=?", (remote,))
                self.assertEqual(set(row[1] for row in db.execute("PRAGMA index_list(execution_nodes)")
                                     if row[1].startswith("execution_nodes_")),
                                 {"execution_nodes_local_unique", "execution_nodes_relay_route_unique",
                                  "execution_nodes_display_name_unique"})


if __name__ == "__main__":
    unittest.main()
