"""The Worker request upgrade preserves historical evidence and response bindings."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from blackboard.store.upgrade_fixture import (
    load_fixture, load_helper_retirement_stock, upgrade_fixture_board_to_41,
)
from hey_my_buddy.blackboard.store.db import Database
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state
from hey_my_buddy.protocol.turn_output import (
    SEALED_V2_TURN_OUTPUT_VERSION, TURN_OUTPUT_VERSION, legacy_request_needed,
)


SCHEMA = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"


class Schema52Tests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.fixture = load_fixture(self.state)
        self.db = self.enterContext(closing(sqlite3.connect(self.state / "board.sqlite3")))
        self.db.row_factory = sqlite3.Row
        with self.db:
            for version in range(30, 51):
                STEPS[version](self.db)
        self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "51")

    def _rows(self, table):
        return [tuple(row) for row in self.db.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid')]

    def _request_rows(self):
        return {row["request_id"]: dict(row) for row in self.db.execute(
            "SELECT rowid,* FROM workflow_requests ORDER BY rowid")}

    def test_mixed_worker_forms_merge_distinct_context_and_preserve_all_other_evidence(self):
        worker = [row for row in self._request_rows().values() if row["summary"] is not None]
        self.assertEqual(len(worker), 2)  # Two original floor-writer assistance requests.
        old = worker[0]
        self.assertEqual(json.loads(old["payload_json"])["neededWork"], ["Review the fixture task"])
        self.assertTrue(any(row["summary"] is None for row in self._request_rows().values()))

        stock = Path(__file__).with_name("schema-51-worker-request-stock.sql").read_text(encoding="utf-8")
        self.assertIn(self.fixture["sqlSha256"], stock)
        self.db.executescript(stock)
        with self.db:
            completed = self.db.execute(
                "SELECT task_id,attempt_id,result_json FROM attempts"
                " WHERE json_extract(result_json,'$.result.turn.outcome.disposition')='completed'"
                " ORDER BY attempt_id LIMIT 2").fetchall()
            self.assertEqual(len(completed), 2)
            for (run_id, attempt_id, raw), version, fields in zip(completed, (
                SEALED_V2_TURN_OUTPUT_VERSION, TURN_OUTPUT_VERSION,
            ), (
                {"remaining": [], "decisions": [], "artifacts": [], "request": None},
                {"needed": None},
            )):
                # Build two additional sealed samples alongside the floor's untouched v1 stock.
                report = json.loads(raw)
                turn = report["result"]["turn"]
                turn.update(version=version, outcome={
                    "disposition": "completed", "summary": turn["outcome"]["summary"], **fields,
                })
                path = self.state / "attempts" / run_id / attempt_id / "turn-output.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(json.dumps(turn, indent=2).encode("utf-8") + b"\n")
                self.db.execute("UPDATE attempts SET result_json=? WHERE attempt_id=?",
                                (json.dumps(report, indent=2), attempt_id))
        before_requests = self._request_rows()
        self.assertEqual({row["state"] == "open" for row in before_requests.values()
                          if row["summary"] is not None}, {False, True})
        self.assertEqual({row[0] for row in self.db.execute(
            "SELECT DISTINCT json_extract(result_json,'$.result.turn.version') FROM attempts"
            " WHERE json_type(result_json,'$.result.turn')='object'")}, {1, 2, 3})
        tables = [row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
                  if row[0] not in ("meta", "workflow_requests")]
        before_other = {table: self._rows(table) for table in tables}
        before_files = {str(path.relative_to(self.state)): hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in self.state.rglob("*") if path.is_file() and path.name != "board.sqlite3"}

        self.assertEqual(upgrade_state(self.state), {"sourceSchema": 51, "targetSchema": 52})
        after_requests = self._request_rows()
        for request_id, before in before_requests.items():
            after = after_requests[request_id]
            if before["summary"] is None:
                self.assertEqual(after, before)
                continue
            for key, value in before.items():
                if key not in ("summary", "payload_json"):
                    self.assertEqual(after[key], value, (request_id, key))
            expected_action = "Approve a bounded helper\n\nNeeded work:\n- Review the fixture task"
            if request_id == old["request_id"]:
                expected_action += "\n- Ask Host to select scope"
            expected_action += ("\n\nAttempted:\n- Reviewed the input"
                                "\n\nExpected artifacts:\n- Helper result"
                                "\n\nAcceptance:\n- Helper result recorded")
            self.assertEqual(after["summary"], expected_action)
            self.assertEqual(after["summary"], legacy_request_needed(
                before["summary"], json.loads(before["payload_json"])))
            self.assertEqual(
                json.loads(after["payload_json"]),
                {key: value for key, value in json.loads(before["payload_json"]).items()
                 if key not in ("summary", "attempted", "neededWork", "expectedArtifacts", "acceptance")},
            )

        self.assertEqual({table: self._rows(table) for table in tables}, before_other)
        self.assertEqual({str(path.relative_to(self.state)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in self.state.rglob("*") if path.is_file() and path.name != "board.sqlite3"},
                         before_files)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with closing(Database(self.root / "fresh")) as fresh:
            fresh.initialize()
            with fresh.read() as current:
                self.assertEqual([tuple(row) for row in self.db.execute(SCHEMA)],
                                 [tuple(row) for row in current.execute(SCHEMA)])

    def test_failure_at_schema_marker_rolls_back_request_projection(self):
        with self.db:
            self.db.execute(
                "CREATE TRIGGER refuse_schema_52 BEFORE UPDATE OF value ON meta"
                " WHEN NEW.key='schema_version' AND NEW.value='52'"
                " BEGIN SELECT RAISE(ABORT,'schema marker unavailable'); END"
            )
        before = list(self.db.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "schema marker unavailable"):
            upgrade_state(self.state)
        self.assertEqual(list(self.db.iterdump()), before)

    def test_older_helper_stock_keeps_routing_and_system_boundary_payloads(self):
        state = self.root / "helper-stock"
        fixture = load_fixture(state)
        upgrade_fixture_board_to_41(fixture)
        load_helper_retirement_stock(fixture)
        with closing(sqlite3.connect(state / "board.sqlite3")) as connection:
            connection.row_factory = sqlite3.Row
            self.assertTrue(any("suggestedBuddyId" in json.loads(row[0])
                                for row in connection.execute(
                                    "SELECT payload_json FROM workflow_requests WHERE summary IS NOT NULL")))
            with connection:
                for version in range(41, 51):
                    STEPS[version](connection)
            requests = {row["request_id"]: dict(row) for row in connection.execute(
                "SELECT rowid,* FROM workflow_requests ORDER BY rowid")}
            systems = {key: row for key, row in requests.items() if row["summary"] is None}
            workers = {key: row for key, row in requests.items() if row["summary"] is not None}
            self.assertTrue(workers)
            self.assertTrue(any(row["decision_id"] is not None for row in systems.values()))
            self.assertEqual(upgrade_state(state), {"sourceSchema": 51, "targetSchema": 52})
            after = {row["request_id"]: dict(row) for row in connection.execute(
                "SELECT rowid,* FROM workflow_requests ORDER BY rowid")}
            self.assertEqual({key: after[key] for key in systems}, systems)
            for key, before in workers.items():
                self.assertEqual({field: value for field, value in after[key].items()
                                  if field not in ("summary", "payload_json")},
                                 {field: value for field, value in before.items()
                                  if field not in ("summary", "payload_json")})
                payload = json.loads(after[key]["payload_json"])
                self.assertFalse(set(payload) & {"summary", "attempted", "neededWork",
                                                 "expectedArtifacts", "acceptance"})
