"""Console storage operations can wait for remote nodes without blocking the browser."""
import json
import threading
from unittest.mock import patch

from hey_my_buddy.blackboard.tasks import storage
from hey_my_buddy.errors import BoardError
from console.test_console import ConsoleTestCase


class ConsoleStorageTests(ConsoleTestCase):
    PARAMS = {"planId": "stg-" + "0" * 32, "commandId": "clear-fixture", "confirm": True}

    def test_waiting_storage_commands_leave_console_reads_and_writes_available(self):
        board = self.board()
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        node_id = board.store.list_nodes()[0]["nodeId"]
        for seam, params in (("plan", {"macroTaskId": "macro-fixture"}), ("apply", self.PARAMS)):
            with self.subTest(seam=seam):
                entered, release = threading.Event(), threading.Event()
                responses = []

                def blocking(_store, fields):
                    self.assertEqual(fields, params)
                    entered.set()
                    self.assertTrue(release.wait(10))
                    return {}

                with patch.object(storage, seam, side_effect=blocking):
                    call = threading.Thread(target=lambda: responses.append(browser.command("storage_" + seam, params, csrf=csrf)))
                    call.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        # Fail promptly if a storage operation is holding the console lock.
                        self.assertTrue(board.console._lock.acquire(blocking=False))
                        board.console._lock.release()
                        self.assertEqual(browser.get("/api/console")[0], 200)
                        renamed = browser.command("node_rename", {"nodeId": node_id, "nodeAlias": f"fixture-{seam}"}, csrf=csrf)
                        self.assertEqual(renamed[0], 200, renamed[2])
                    finally:
                        release.set()
                        call.join(10)
                self.assertEqual(responses[0][0], 200)

    def test_storage_refusals_preserve_status_and_code(self):
        board = self.board()
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()["csrfToken"]
        for status, codes in (
            (409, ("PLAN_EXPIRED", "STORAGE_CHANGED", "STORAGE_PROTECTED", "STORAGE_UNSAFE",
                   "NODE_LEDGER_UNBOUND", "NODE_LEDGER_MISMATCH", "WORKSPACE_UNAVAILABLE", "WORKSPACE_UNSAFE")),
            (503, ("STORAGE_INCOMPLETE", "C4_UNAVAILABLE")),
        ):
            for code in codes:
                with self.subTest(code=code), patch.object(storage, "apply", side_effect=BoardError(code, "Fixture refusal")):
                    response = browser.command("storage_apply", self.PARAMS, csrf=csrf)
                    self.assertEqual(response[0], status)
                    self.assertEqual(json.loads(response[2])["error"]["code"], code)
