"""Concurrency and cooling policy cross the authenticated console boundary."""
import json

from console.test_console import ConsoleTestCase
from support import FIXTURE_NODE_ID


class GroupPolicyConsoleTests(ConsoleTestCase):
    def test_concurrency_group_commands_use_authenticated_console_and_invalidate_snapshot(self):
        board = self.board()
        _, browser = self.open_console(board)
        snapshot = browser.bootstrap()
        csrf = snapshot["csrfToken"]
        self.assertEqual(snapshot["concurrencyGroups"], [])
        create = {"requestId": "console-quota-create", "name": "Shared license", "concurrencyLimit": 3}
        status, _, data = browser.command("concurrency_group_create", create, csrf="invalid")
        self.assertEqual(status, 403, data)
        status, _, data = browser.command("concurrency_group_create", create, csrf=csrf)
        self.assertEqual(status, 200, data)
        group_id = json.loads(data)["result"]["groupId"]
        self.assertEqual(browser.bootstrap()["concurrencyGroups"], [{
            "groupId": group_id, "name": "Shared license", "limit": 3, "effectiveLimit": 3, "active": 0,
            "members": [],
        }])
        status, _, data = browser.command(
            "concurrency_group_delete", {"requestId": "console-quota-delete", "groupId": group_id}, csrf=csrf,
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(browser.bootstrap()["concurrencyGroups"], [])

    def test_assign_and_release_a_member_through_group_controls(self):
        board = self.board()
        board.call("model_catalog_refresh", {})
        _, browser = self.open_console(board)
        before = browser.bootstrap()
        csrf = before["csrfToken"]
        original = next(group for group in before["concurrencyGroups"]
                        if any(member["nodeId"] == FIXTURE_NODE_ID for member in group["members"]))
        member = {key: original["members"][0][key] for key in ("nodeId", "harness", "provider", "model")}

        def command(operation, params, status=200):
            request_id = f"{operation}-{status}-{params.get('groupId', 'new')}"
            code, _, body = browser.command(operation, {"requestId": request_id, **params}, csrf=csrf)
            self.assertEqual(code, status, body)
            return json.loads(body)

        group_id = command("concurrency_group_create", {"name": "Independent", "concurrencyLimit": 2})["result"]["groupId"]
        assignment = {"groupId": group_id, "members": [member]}
        command("concurrency_group_assign", assignment)
        self.assertTrue(command("concurrency_group_assign", assignment)["result"]["duplicate"])
        command("concurrency_group_update", {"groupId": group_id, "name": "Separate account", "concurrencyLimit": 4})
        refusal = command("concurrency_group_delete", {"groupId": group_id}, status=409)
        self.assertEqual(refusal["error"]["code"], "CONFLICT")
        groups = {group["groupId"]: group for group in browser.bootstrap()["concurrencyGroups"]}
        moved = groups[group_id]
        self.assertEqual((moved["name"], moved["effectiveLimit"]), ("Separate account", 4))
        self.assertEqual(moved["members"], original["members"])
        self.assertEqual(groups[original["groupId"]]["members"], [])
        command("concurrency_group_assign", {"groupId": original["groupId"], "members": [member]})
        command("concurrency_group_delete", {"groupId": group_id})
        self.assertNotIn(group_id, {group["groupId"] for group in browser.bootstrap()["concurrencyGroups"]})

    def test_create_with_members_rolls_back_unknown_services_and_cooling_assignment_is_sparse(self):
        from blackboard.quota_support import seed_model_service
        from hey_my_buddy.blackboard.routing.cooling import record_rejection

        board = self.board()
        members = [{"nodeId": FIXTURE_NODE_ID, "harness": "antigravity", "provider": "google",
                    "model": model} for model in ("Claude / Sonnet", "Gemini / Pro")]
        with board.store.db.write() as db:
            for member in members:
                seed_model_service(db, member["harness"], member["provider"], member["model"])
            record_rejection(db, "antigravity", "google", {}, model=members[0]["model"])
        _, browser = self.open_console(board)
        before = browser.bootstrap()
        csrf = before["csrfToken"]

        def command(operation, request_id, params, status=200):
            code, _, body = browser.command(operation, {"requestId": request_id, **params}, csrf=csrf)
            self.assertEqual(code, status, body)
            return json.loads(body)

        unknown = {**members[1], "model": "missing"}
        for scope in ("concurrency", "cooling"):
            refusal = command(f"{scope}_group_create", f"{scope}-rollback",
                              {"name": "Shared", "members": [members[0], unknown]}, status=404)
            self.assertEqual(refusal["error"]["code"], "NOT_FOUND")
        for field in ("concurrencyGroups", "coolingGroups", "standaloneCooling", "eventCursor"):
            self.assertEqual(browser.bootstrap()[field], before[field])

        concurrent = command("concurrency_group_create", "concurrency-ok",
                             {"name": "Shared", "members": members})["result"]["groupId"]
        cooled = command("cooling_group_create", "cooling-ok",
                         {"name": "Shared", "members": members})["result"]["groupId"]
        self.assertEqual(browser.bootstrap()["standaloneCooling"], [])
        group = browser.bootstrap()["coolingGroups"][0]
        self.assertEqual((group["groupId"], group["consecutiveRejections"]), (cooled, 0))
        self.assertEqual({member["model"] for member in group["members"]}, {member["model"] for member in members})
        self.assertEqual(command("cooling_group_create", "duplicate-name", {"name": "Shared"}, status=409)
                         ["error"]["code"], "CONFLICT")
        command("cooling_group_update", "cooling-rename", {"groupId": cooled, "name": "Renamed"})
        self.assertEqual(browser.bootstrap()["coolingGroups"][0]["name"], "Renamed")
        command("cooling_group_assign", "cooling-ungroup", {"groupId": None, "members": [members[0]]})
        with board.store.db.write() as db:
            record_rejection(db, "antigravity", "google", {}, model=members[0]["model"])
            record_rejection(db, "antigravity", "google", {}, model=members[1]["model"])
        self.assertEqual(command("cooling_clear", "clear-standalone",
                                 {"harness": "antigravity", "provider": "google", "model": members[0]["model"]})
                         ["result"], {"harness": "antigravity", "provider": "google", "model": members[0]["model"],
                                       "cleared": True, "duplicate": False})
        snapshot = browser.bootstrap()
        self.assertIsNone(snapshot["standaloneCooling"][0]["coolingUntil"])
        self.assertEqual(snapshot["standaloneCooling"][0]["consecutiveRejections"], 1)
        self.assertIsNotNone(snapshot["coolingGroups"][0]["coolingUntil"])
        self.assertEqual(command("cooling_group_delete", "cooling-dissolve", {"groupId": cooled})["result"],
                         {"groupId": cooled, "unassignedCount": 1, "duplicate": False})
        snapshot = browser.bootstrap()
        self.assertEqual(snapshot["coolingGroups"], [])
        shared = next(group for group in snapshot["concurrencyGroups"] if group["groupId"] == concurrent)
        self.assertEqual({member["model"] for member in shared["members"]}, {member["model"] for member in members})
        with board.store.db.write() as db:
            record_rejection(db, "antigravity", "google", {}, model=members[1]["model"])
        self.assertEqual({row["model"]: row["consecutiveRejections"] for row in browser.bootstrap()["standaloneCooling"]},
                         {member["model"]: 1 for member in members})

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
            for group in browser.bootstrap()["concurrencyGroups"]:
                for member in group["members"]:
                    if (member["nodeId"], member["harness"], member["provider"], member["model"]) == key:
                        return member["enabledEffortCount"]
            raise AssertionError("member missing from concurrencyGroups")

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
