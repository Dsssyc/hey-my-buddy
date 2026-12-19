"""The node identity rebuild preserves stock and all inbound references."""
from contextlib import closing
import sqlite3

from blackboard.store.upgrade_fixture import add_schema45_node_stock, load_fixture
from hey_my_buddy.blackboard.store.db import Database, resolve_execution_target
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state
from unittest.mock import patch

from support import BoardTestCase


_SCHEMA = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
_NODES = "SELECT rowid,* FROM execution_nodes ORDER BY rowid"


class Schema47To48Tests(BoardTestCase):
    def schema47(self, state):
        load_fixture(state)
        with closing(sqlite3.connect(state / "board.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            for version in range(30, 45):
                STEPS[version](db)
            local_id, _ = add_schema45_node_stock(db)
            STEPS[45](db)
            STEPS[46](db)
            db.execute(
                "UPDATE execution_nodes SET rowid=17, ledger_id='local-ledger' WHERE is_local=1"
            )
            db.execute(
                "INSERT INTO execution_nodes(rowid,node_id,node_name,alias,platform,arch,relay_route,ledger_id,"
                "created_at,updated_at) VALUES(9,'active-peer','Lab','my lab','linux','arm64',"
                "'active-route','active-ledger','2026-12-01','2026-12-02')"
            )
        return local_id

    def test_rebuild_preserves_rows_and_matches_current_schema(self):
        fresh = Database(self.directory / "fresh")
        self.addCleanup(fresh.close)
        fresh.initialize()
        with fresh.write() as connection:
            connection.execute("DROP INDEX execution_nodes_display_name_unique")
            connection.execute(
                "CREATE UNIQUE INDEX execution_nodes_display_name_unique"
                " ON execution_nodes(COALESCE(alias, node_name))")
        with fresh.read() as db:
            current_schema = list(map(tuple, db.execute(_SCHEMA)))
            local = resolve_execution_target(db, "local")
            self.assertEqual(local["alias"], "local")
            self.assertTrue(local["node_name"].endswith(local["node_id"][:4]))
            self.assertNotEqual(local["node_name"], "local")

        for platform, prefix, alias, old_name in (
            ("darwin", "mac", None, "local"),
            ("win32", "win", "Desk", " LOCAL "),
            ("linux", "linux", None, "local"),
            ("freebsd", "node", None, "local"),
        ):
            with self.subTest(platform=platform, alias=alias):
                state = self.directory / platform
                local_id = self.schema47(state)
                with closing(sqlite3.connect(state / "board.sqlite3")) as db:
                    db.row_factory = sqlite3.Row
                    with db:
                        db.execute("UPDATE execution_nodes SET node_name=?,platform=?,alias=? WHERE is_local=1",
                                   (old_name, platform, alias))
                    expected = [dict(row) for row in db.execute(_NODES)]
                    attempts = [dict(row) for row in db.execute("SELECT rowid,* FROM attempts ORDER BY rowid")]
                    self.assertTrue(attempts)
                    for row in expected:
                        row.update(account_scope="shared", peer_board_id=None)
                        if row["is_local"]:
                            row.update(node_name=f"{prefix}-{local_id[:4].lower()}", alias=alias or "local")
                    with patch("hey_my_buddy.blackboard.store.upgrade.SCHEMA_VERSION", 48):
                        self.assertEqual(upgrade_state(state), {"sourceSchema": 47, "targetSchema": 48})
                    self.assertEqual([dict(row) for row in db.execute(_NODES)], expected)
                    self.assertEqual([dict(row) for row in db.execute("SELECT rowid,* FROM attempts ORDER BY rowid")], attempts)
                    self.assertEqual(resolve_execution_target(db, "local")["node_id"], local_id)
                    self.assertEqual(list(map(tuple, db.execute(_SCHEMA))), current_schema)
                    self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                    with db:
                        db.execute("UPDATE attempts SET stop_initiator='node-owner' WHERE rowid=?",
                                   (attempts[0]["rowid"],))
                    self.assertEqual(db.execute("SELECT stop_initiator FROM attempts WHERE rowid=?",
                                                (attempts[0]["rowid"],)).fetchone()[0], "node-owner")

    def test_constraints_apply_after_rebuild(self):
        state = self.directory / "constraints"
        self.schema47(state)
        with patch("hey_my_buddy.blackboard.store.upgrade.SCHEMA_VERSION", 48):
            upgrade_state(state)
        with closing(sqlite3.connect(state / "board.sqlite3")) as db:
            with db:
                db.execute("UPDATE execution_nodes SET peer_board_id='peer-board',account_scope='separate'"
                           " WHERE node_id='active-peer'")
            for statement in (
                "UPDATE execution_nodes SET node_name=' LoCaL ' WHERE node_id='active-peer'",
                "UPDATE execution_nodes SET account_scope='separate' WHERE is_local=1",
                "UPDATE execution_nodes SET account_scope='other' WHERE node_id='active-peer'",
                "UPDATE execution_nodes SET peer_board_id=' ' WHERE node_id='active-peer'",
                "UPDATE execution_nodes SET peer_board_id='peer-board' WHERE trust_state='revoked'",
                "UPDATE execution_nodes SET alias='Workshop' WHERE node_id='active-peer'",
                "UPDATE execution_nodes SET is_local=1,relay_route=NULL,account_scope='shared'"
                " WHERE node_id='active-peer'",
                "UPDATE execution_nodes SET relay_route='active-route' WHERE trust_state='revoked'",
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError), db:
                    db.execute(statement)

    def test_failure_rolls_back_rebuild_and_marker(self):
        state = self.directory / "rollback"
        self.schema47(state)
        with closing(sqlite3.connect(state / "board.sqlite3")) as db:
            # Schema 47 allows an aliased remote row with the now-reserved name.
            with db:
                db.execute("UPDATE execution_nodes SET node_name='local' WHERE node_id='active-peer'")
            before_schema = db.execute(_SCHEMA).fetchall()
            before_nodes = db.execute(_NODES).fetchall()
            with self.assertRaisesRegex(sqlite3.IntegrityError, "CHECK constraint failed"):
                upgrade_state(state)
            self.assertEqual(db.execute(_SCHEMA).fetchall(), before_schema)
            self.assertEqual(db.execute(_NODES).fetchall(), before_nodes)
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "47")


if __name__ == "__main__":
    import unittest
    unittest.main()
