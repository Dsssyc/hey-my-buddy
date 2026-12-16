"""Quota group policy crosses the authenticated console command boundary."""
import json

from console.test_console import ConsoleTestCase


class QuotaPolicyConsoleTests(ConsoleTestCase):
    def test_quota_group_commands_use_authenticated_console_and_invalidate_snapshot(self):
        board = self.board()
        _, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        self.assertEqual(snapshot["quotaGroups"], [])
        create = {"requestId": "console-quota-create", "name": "Shared license", "concurrencyLimit": 3}
        status, _, data = browser.command("quota_group_create", create, csrf="invalid")
        self.assertEqual(status, 403, data)
        status, _, data = browser.command("quota_group_create", create, csrf=csrf)
        self.assertEqual(status, 200, data)
        group_id = json.loads(data)["result"]["groupId"]
        self.assertEqual(browser.bootstrap()["quotaGroups"], [{
            "groupId": group_id, "name": "Shared license", "limit": 3, "effectiveLimit": 3, "active": 0,
            "coolingUntil": None, "consecutiveRejections": 0, "members": [],
        }])
        status, _, data = browser.command(
            "quota_group_delete", {"requestId": "console-quota-delete", "groupId": group_id}, csrf=csrf,
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(browser.bootstrap()["quotaGroups"], [])
