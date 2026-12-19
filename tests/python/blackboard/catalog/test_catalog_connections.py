"""Short catalog lookups must release every connection they create."""
from unittest.mock import patch

from support import BoardTestCase
from hey_my_buddy.blackboard.catalog import catalog
from hey_my_buddy.blackboard.service.harness_health import HarnessHealth
from hey_my_buddy.blackboard.store.db import Database
from hey_my_buddy.errors import BoardError


class CatalogConnectionTests(BoardTestCase):
    def test_remote_validation_uses_its_own_bounded_service_reread(self):
        board = self.board()
        store = board.store
        remote = "00000000-0000-4000-8000-000000000042"
        store.pair_node({"nodeId": remote, "nodeName": "remote", "relayRoute": f"hmb-node-{remote}", "token": "fixture", "bridgeId": "00000000-0000-4000-8000-0000000000bb"},
                        {"nodeName": "remote", "ledgerId": remote, "platform": "win32", "arch": "AMD64"})
        with store.db.write() as db:
            db.execute("INSERT INTO harness_health(node_id,harness,status,record_json) VALUES(?,?,'ready','{}')",
                       (remote, "dsh"))
        self.assertEqual(catalog.coordinate_catalog_reread(
            board.directory, "dsh", reader=lambda: None, wait=True), "started")

        buddy = {"harness": "dsh", "provider": "fixture", "model": "missing", "effort": "max"}
        health = board.service.harnesses
        with patch.object(health, "refresh", wraps=HarnessHealth.refresh.__get__(health)) as refresh:
            for _ in range(2):
                with self.assertRaises(BoardError) as failure:
                    catalog.validate_buddy(buddy, directory=board.directory, node_id=remote)
                self.assertEqual(failure.exception.code, "CATALOG_UNAVAILABLE")
            refresh.assert_called_once_with("dsh", force=True, catalog_scan_claimed=True, node_id=remote)
        probe = health.get("dsh", node_id=remote)
        self.assertEqual(probe["lastProbe"]["status"], "unknown")
        self.assertEqual(probe["lastProbe"]["diagnosticCode"], "C4_UNAVAILABLE")
        self.assertEqual(probe["status"], "ready")

    def test_reread_window_and_rejected_validation_release_temporary_databases(self):
        board = self.board()
        databases = []

        def opened(*args, **kwargs):
            database = Database(*args, **kwargs)
            databases.append(database)  # Keep GC from closing an unowned connection.
            return database

        with patch('hey_my_buddy.blackboard.store.db.Database', side_effect=opened):
            self.assertEqual(catalog.coordinate_catalog_reread(
                board.directory, 'dsh', reader=lambda: None, wait=True), 'started')
            self.assertEqual(catalog.coordinate_catalog_reread(
                board.directory, 'dsh', reader=lambda: self.fail('window must prevent a scan'), wait=True), 'window')
            with patch.object(catalog, '_override', return_value=None), \
                 self.assertRaises(BoardError):
                catalog.validate_buddy({'harness': 'dsh', 'provider': 'fixture',
                                        'model': 'missing', 'effort': 'max'}, directory=board.directory)
        self.assertGreaterEqual(len(databases), 3)
        for database in databases:
            self.assertTrue(database._closed)
            self.assertEqual(database._connections, {})
