"""A disposable sample retains concurrency and cooling membership and redacts remote pairing."""
from contextlib import closing
from pathlib import Path
import runpy
import sqlite3

from blackboard.quota_support import seed_model_service
from support import BoardTestCase, FIXTURE_NODE_ID


class ConcurrencyCoolingSampleTests(BoardTestCase):
    def test_export_keeps_group_policy_and_cooling_and_clears_pairing(self):
        board = self.board(directory=self.directory / "source")
        with board.store.db.write() as db:
            now = board.store.now()
            db.execute(
                "INSERT INTO execution_nodes(node_id,node_name,platform,arch,relay_route,ledger_id,created_at,updated_at)"
                " VALUES('remote','Remote','win32','AMD64','private-route','private-ledger',?,?)", (now, now),
            )
            group_id = seed_model_service(db, "codex", "fixture", "shared", limit=3)
            self.assertEqual(seed_model_service(db, "codex", "fixture", "shared", node_id="remote"), group_id)
            from hey_my_buddy.blackboard.evaluation.user_policy import cooling_group_create
            from hey_my_buddy.blackboard.routing.cooling import record_rejection

            cooling_id = cooling_group_create(db, {"name": "Shared quota", "members": [{
                "nodeId": "remote", "harness": "codex", "provider": "fixture", "model": "shared",
            }]})["groupId"]
            for node_id in (FIXTURE_NODE_ID, "remote"):
                record_rejection(db, "codex", "fixture", {}, model="shared", node_id=node_id, now=now)
        tool = Path(__file__).resolve().parents[4] / "tools/export_board_sample.py"
        output = self.directory / "sample"
        runpy.run_path(str(tool))["export_sample"](board.directory, output)
        with closing(sqlite3.connect(output / "board.sqlite3")) as sample:
            self.assertEqual(sample.execute(
                "SELECT node_id,trust_state,relay_route,ledger_id FROM execution_nodes ORDER BY is_local DESC",
            ).fetchall(), [(FIXTURE_NODE_ID, "active", None, None), ("remote", "revoked", None, None)])
            self.assertEqual(sample.execute(
                "SELECT concurrency_group_id,cooling_group_id FROM model_services ORDER BY node_id",
            ).fetchall(), [(group_id, None), (group_id, cooling_id)])
            self.assertEqual(sample.execute("SELECT concurrency_limit FROM concurrency_groups").fetchall(), [(3,)])
            self.assertEqual(sample.execute(
                "SELECT group_id,consecutive_rejections,last_rejected_at FROM cooling_groups",
            ).fetchall(), [(cooling_id, 1, now)])
            self.assertEqual(sample.execute(
                "SELECT node_id,model,consecutive_rejections,last_rejected_at FROM model_service_cooling",
            ).fetchall(), [(FIXTURE_NODE_ID, "shared", 1, now)])
            self.assertEqual(sample.execute("PRAGMA foreign_key_check").fetchall(), [])
