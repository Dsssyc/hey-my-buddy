"""A disposable sample retains quota membership and redacts remote pairing."""
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3

from blackboard.quota_support import seed_model_service
from support import BoardTestCase, FIXTURE_NODE_ID


class QuotaSampleTests(BoardTestCase):
    def test_export_keeps_group_policy_and_clears_pairing_and_cooldown(self):
        board = self.board(directory=self.directory / "source")
        with board.store.db.write() as db:
            now = board.store.now()
            db.execute(
                "INSERT INTO execution_nodes(node_id,node_name,platform,arch,relay_route,ledger_id,created_at,updated_at)"
                " VALUES('remote','Remote','win32','AMD64','private-route','private-ledger',?,?)", (now, now),
            )
            group_id = seed_model_service(db, "codex", "fixture", "shared", limit=3)
            self.assertEqual(seed_model_service(db, "codex", "fixture", "shared", node_id="remote"), group_id)
            db.execute("UPDATE quota_groups SET consecutive_rejections=1,cooling_until=?,last_rejected_at=?",
                       (now, now))
        tool = Path(__file__).resolve().parents[4] / "tools/export_board_sample.py"
        output = self.directory / "sample"
        runpy.run_path(str(tool))["export_sample"](board.directory, output)
        with closing(sqlite3.connect(output / "board.sqlite3")) as sample:
            self.assertEqual(sample.execute(
                "SELECT node_id,trust_state,relay_route,ledger_id FROM execution_nodes ORDER BY is_local DESC",
            ).fetchall(), [(FIXTURE_NODE_ID, "active", None, None), ("remote", "revoked", None, None)])
            self.assertEqual(sample.execute("SELECT DISTINCT quota_group_id FROM model_services").fetchall(),
                             [(group_id,)])
            self.assertEqual(sample.execute(
                "SELECT concurrency_limit,consecutive_rejections,cooling_until,last_rejected_at FROM quota_groups",
            ).fetchall(), [(3, 0, None, None)])
            self.assertEqual(sample.execute("PRAGMA foreign_key_check").fetchall(), [])
