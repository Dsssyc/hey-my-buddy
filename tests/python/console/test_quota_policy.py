"""Quota group policy crosses the authenticated console command boundary."""
import json

from console.test_console import ConsoleTestCase
from support import FIXTURE_NODE_ID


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

    def test_assign_and_release_a_member_through_group_controls(self):
        board = self.board()
        board.call("model_catalog_refresh", {})
        _, browser = self.open_console(board)
        before = browser.bootstrap()
        csrf = before["csrfToken"]
        original = next(group for group in before["quotaGroups"]
                        if any(member["nodeId"] == FIXTURE_NODE_ID for member in group["members"]))
        member = {key: original["members"][0][key] for key in ("nodeId", "harness", "provider", "model")}

        def command(operation, params, status=200):
            request_id = f"{operation}-{status}-{params.get('groupId', 'new')}"
            code, _, body = browser.command(operation, {"requestId": request_id, **params}, csrf=csrf)
            self.assertEqual(code, status, body)
            return json.loads(body)

        group_id = command("quota_group_create", {"name": "Independent", "concurrencyLimit": 2})["result"]["groupId"]
        assignment = {"groupId": group_id, "members": [member]}
        command("quota_group_assign", assignment)
        self.assertTrue(command("quota_group_assign", assignment)["result"]["duplicate"])
        command("quota_group_update", {"groupId": group_id, "name": "Separate account", "concurrencyLimit": 4})
        refusal = command("quota_group_delete", {"groupId": group_id}, status=409)
        self.assertEqual(refusal["error"]["code"], "CONFLICT")
        groups = {group["groupId"]: group for group in browser.bootstrap()["quotaGroups"]}
        moved = groups[group_id]
        self.assertEqual((moved["name"], moved["effectiveLimit"]), ("Separate account", 4))
        self.assertEqual(moved["members"], original["members"])
        self.assertEqual(groups[original["groupId"]]["members"], [])
        command("quota_group_assign", {"groupId": original["groupId"], "members": [member]})
        command("quota_group_delete", {"groupId": group_id})
        self.assertNotIn(group_id, {group["groupId"] for group in browser.bootstrap()["quotaGroups"]})

    def test_enabled_effort_count_excludes_retired_absent_and_unavailable_services(self):
        board = self.board()
        board.call("model_catalog_refresh", {})
        with board.store.db.write() as db:
            row = db.execute(
                "SELECT buddy_id,node_id,harness,provider,model FROM buddies WHERE node_id=? ORDER BY buddy_id LIMIT 1",
                (FIXTURE_NODE_ID,),
            ).fetchone()
            self.assertIsNotNone(row)
            key = (row["node_id"], row["harness"], row["provider"], row["model"])
            db.execute("UPDATE buddies SET enabled=1 WHERE buddy_id=?", (row["buddy_id"],))

        _, browser = self.open_console(board)

        def effort_count():
            for group in browser.bootstrap()["quotaGroups"]:
                for member in group["members"]:
                    if (member["nodeId"], member["harness"], member["provider"], member["model"]) == key:
                        return member["enabledEffortCount"]
            raise AssertionError("member missing from quotaGroups")

        self.assertEqual(effort_count(), 1)

        with board.store.db.write() as db:
            db.execute(
                "UPDATE model_services SET confirmed_absent_at='2026-11-10T17:33:19.185Z'"
                " WHERE node_id=? AND harness=? AND provider=? AND model=?",
                key,
            )
        self.assertEqual(effort_count(), 0)

        with board.store.db.write() as db:
            db.execute(
                "UPDATE model_services SET confirmed_absent_at=NULL, unavailable_code='catalog.native-unavailable',"
                " unavailable_params_json='{}' WHERE node_id=? AND harness=? AND provider=? AND model=?",
                key,
            )
        self.assertEqual(effort_count(), 0)

        with board.store.db.write() as db:
            db.execute(
                "UPDATE model_services SET unavailable_code=NULL, unavailable_params_json=NULL"
                " WHERE node_id=? AND harness=? AND provider=? AND model=?",
                key,
            )
            db.execute("UPDATE buddies SET retired=1 WHERE buddy_id=?", (row["buddy_id"],))
        self.assertEqual(effort_count(), 0)

        # Returning to the catalog keeps the user's enabled preference intact (ADR-027).
        with board.store.db.write() as db:
            db.execute("UPDATE buddies SET retired=0 WHERE buddy_id=?", (row["buddy_id"],))
            self.assertEqual(
                db.execute("SELECT enabled FROM buddies WHERE buddy_id=?", (row["buddy_id"],)).fetchone()["enabled"],
                1,
            )
        self.assertEqual(effort_count(), 1)
