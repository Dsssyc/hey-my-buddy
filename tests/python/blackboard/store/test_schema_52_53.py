"""Schema 53 retires remote folder paths and binds managed allocations."""
from contextlib import closing
import json
import sqlite3
import unittest

from blackboard.store.upgrade_fixture import (
    SCHEMA52_REMOTE_CWD, SCHEMA52_REMOTE_PROJECT, SCHEMA52_REMOTE_RUN,
    add_schema52_remote_none_stock, load_fixture,
)
from hey_my_buddy.blackboard.routing.maintenance_data import build_packet
from hey_my_buddy.blackboard.store.db import Database
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.blackboard.store.upgrade import STEPS, require_remote_none_terminal, upgrade_state
from hey_my_buddy.blackboard.tasks import macro_tasks, projects
from hey_my_buddy.errors import BoardError
from hey_my_buddy.install.upgrade import idle_snapshot, preflight
from support import BoardTestCase

WORKSPACE = "ws-" + "1" * 32
OTHER = "ws-" + "2" * 32


class Schema53Tests(BoardTestCase):
    def old_board(self):
        state = self.directory / "schema52"
        load_fixture(state)
        db = sqlite3.connect(state / "board.sqlite3")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        with db:
            for version in range(30, 52):
                STEPS[version](db)
            add_schema52_remote_none_stock(db)
        return state, db

    def test_upgrade_projects_redacted_history_and_preserves_frozen_rows(self):
        state, db = self.old_board()
        old_turns = [tuple(row) for row in db.execute("SELECT rowid,* FROM workflow_turns ORDER BY rowid")]
        old_attempts = [tuple(row) for row in db.execute("SELECT rowid,* FROM attempts ORDER BY rowid")]
        local_project = db.execute("SELECT project_id FROM projects WHERE kind='git' LIMIT 1").fetchone()[0]
        local_path = db.execute("SELECT path FROM projects WHERE project_id=?", (local_project,)).fetchone()[0]
        self.assertEqual(upgrade_state(state), {"sourceSchema": 52, "targetSchema": 53})
        self.assertEqual(old_turns, [tuple(row) for row in db.execute("SELECT rowid,* FROM workflow_turns ORDER BY rowid")])
        self.assertEqual(old_attempts, [tuple(row) for row in db.execute("SELECT rowid,* FROM attempts ORDER BY rowid")])
        self.assertEqual(local_path, db.execute("SELECT path FROM projects WHERE project_id=?", (local_project,)).fetchone()[0])
        self.assertIsNone(db.execute("SELECT path FROM projects WHERE project_id=?", (SCHEMA52_REMOTE_PROJECT,)).fetchone()[0])
        self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        with closing(Database(self.directory / "fresh")) as fresh:
            fresh.initialize()
            sql = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
            with fresh.read() as new:
                self.assertEqual([tuple(row) for row in db.execute(sql)], [tuple(row) for row in new.execute(sql)])
        store = BoardStore(state)
        self.addCleanup(store.db.close)
        store.initialize()
        run = {"runId": SCHEMA52_REMOTE_RUN}
        with store.db.read() as connection:
            project = projects.view(connection, SCHEMA52_REMOTE_PROJECT)
            self.assertTrue(project["label"])
            self.assertIsNone(project["path"])
        self.assertEqual(store.task_get(run)["task"]["cwd"], ".")
        self.assertEqual(store.task_list({"query": SCHEMA52_REMOTE_CWD})["total"], 0)
        self.assertEqual(store.events_read(run)["events"][0]["payload"]["cwd"], ".")
        result = store.task_result(run)
        timeline = macro_tasks.macro_task_timeline(store, {"macroTaskId": "run:" + SCHEMA52_REMOTE_RUN})
        history = macro_tasks.macro_task_list(store, {"group": "project:" + SCHEMA52_REMOTE_PROJECT})
        self.assertEqual(timeline["macroTask"]["project"], project)
        self.assertEqual(history["groups"][0]["project"], project)
        with store.db.read() as connection:
            workflow = store.workflow.compact(
                connection, store.workflow._run_row(connection, SCHEMA52_REMOTE_RUN),
            )
            audit = store.workflow._audit(connection, store.workflow._run_row(connection, SCHEMA52_REMOTE_RUN))
            maintenance = build_packet(connection)
        self.assertEqual(audit["turns"][0]["input"]["executionWorkspace"]["path"], ".")
        self.assertNotIn(SCHEMA52_REMOTE_CWD, json.dumps([result, timeline, history, workflow, audit, maintenance]))

    def test_preflight_snapshot_and_migration_all_list_nonterminal_remote_none(self):
        state, db = self.old_board()
        for status in ("delivered", "awaiting-host", "failed", "interrupted"):
            with self.subTest(status=status):
                with db:
                    db.execute("UPDATE workflow_runs SET state=? WHERE run_id=?", (status, SCHEMA52_REMOTE_RUN))
                for check in (lambda: preflight(state, contract_changed=True), lambda: idle_snapshot(state),
                              lambda: upgrade_state(state)):
                    with self.assertRaises(BoardError) as rejected:
                        check()
                    self.assertEqual(rejected.exception.code, "UPGRADE_NOT_IDLE")
                    self.assertEqual(rejected.exception.details["runIds"], [SCHEMA52_REMOTE_RUN])
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "52")

    def test_preflight_uses_the_source_schema_cancellation_semantics(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE execution_nodes(node_id TEXT, is_local INTEGER);
                INSERT INTO execution_nodes VALUES ('local',1),('remote',0);
                CREATE TABLE workflow_runs(run_id TEXT, target_node_id TEXT, checkout TEXT, state TEXT);
                INSERT INTO workflow_runs VALUES ('accepted','remote','none','accepted'),
                    ('concluded','remote','none','concluded'),('cancelled','remote','none','cancelled'),
                    ('local','local','none','cancelled'),('git','remote','worktree','cancelled');
            """)
            for version in range(45, 53):
                with self.subTest(version=version):
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version',?)", (str(version),))
                    with self.assertRaises(BoardError) as rejected:
                        require_remote_none_terminal(db)
                    self.assertEqual(rejected.exception.code, "UPGRADE_NOT_IDLE")
                    self.assertEqual(rejected.exception.details["runIds"], ["cancelled" if version < 50 else "concluded"])

    def test_managed_rows_enforce_identity_writer_and_allocation_constraints(self):
        state, db = self.old_board()
        # A local reference keeps the project path and the v5 turn intact.
        with db:
            db.execute("UPDATE attempts SET node_id=(SELECT node_id FROM execution_nodes WHERE is_local=1)"
                       " WHERE task_id=?", (SCHEMA52_REMOTE_RUN,))
            db.execute("UPDATE workflow_runs SET target_node_id=(SELECT node_id FROM execution_nodes WHERE is_local=1)"
                       " WHERE run_id=?", (SCHEMA52_REMOTE_RUN,))
        upgrade_state(state)
        self.assertEqual(db.execute("SELECT path FROM projects WHERE project_id=?", (SCHEMA52_REMOTE_PROJECT,)).fetchone()[0],
                         SCHEMA52_REMOTE_CWD)
        self.assertEqual(db.execute("SELECT json_extract(input_json,'$.version') FROM workflow_turns WHERE run_id=?",
                                    (SCHEMA52_REMOTE_RUN,)).fetchone()[0], 5)

        def invalid(sql, params=()):
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(sql, params)

        run_sql = "UPDATE workflow_runs SET checkout=?,state=?,workspace_id=? WHERE run_id=?"
        invalid(run_sql, ("macro", "executing", WORKSPACE, SCHEMA52_REMOTE_RUN))
        invalid(run_sql, ("scratch", "executing", None, SCHEMA52_REMOTE_RUN))
        invalid(run_sql, ("scratch", "cancelled", WORKSPACE, SCHEMA52_REMOTE_RUN))
        with db:
            db.execute(run_sql, ("scratch", "executing", WORKSPACE, SCHEMA52_REMOTE_RUN))
        fixed = {"version": 6, "executionWorkspace": {"kind": "scratch", "workspaceId": WORKSPACE}}
        turn_sql = "UPDATE workflow_turns SET input_json=?,workspace_id=?,workspace_manifest_sha256=? WHERE run_id=?"
        for value, workspace, digest in (
            ({"version": 6, "executionWorkspace": {"workspaceId": WORKSPACE}}, WORKSPACE, None),
            ({"version": 6, "executionWorkspace": {"kind": "macro"}}, WORKSPACE, None),
            ({**fixed, "version": 6.0}, WORKSPACE, None),
            (fixed, OTHER, None), (fixed, WORKSPACE, "digest"),
        ):
            invalid(turn_sql, (json.dumps(value), workspace, digest, SCHEMA52_REMOTE_RUN))
        with db:
            db.execute(turn_sql, (json.dumps(fixed), WORKSPACE, None, SCHEMA52_REMOTE_RUN))
        hold = ("INSERT INTO workspace_reservations(reservation_id,workspace_id,checkout_root,manifest_sha256,"
                " access,holder_task_id,state,created_at) VALUES(?,?,?,?,'write',?,'held','fixture')")
        invalid(hold, ("mismatch", WORKSPACE, "root", None, SCHEMA52_REMOTE_RUN))
        with db:
            db.execute(hold, ("writer", WORKSPACE, None, None, SCHEMA52_REMOTE_RUN))
        invalid(hold, ("second", WORKSPACE, None, None, SCHEMA52_REMOTE_RUN))
        node = "00000000-0000-4000-8000-000000000053"
        allocation = ("INSERT INTO remote_managed_workspaces(workspace_id,node_id,run_id,macro_task_id,"
                      "state,created_at,cleared_at) VALUES(?,?,?,?,?,'fixture',?)")
        macro = db.execute("SELECT macro_task_id FROM macro_tasks LIMIT 1").fetchone()[0]
        invalid(allocation, (WORKSPACE, node, SCHEMA52_REMOTE_RUN, macro, "active", None))
        invalid(allocation, (WORKSPACE, node, None, None, "active", None))
        invalid(allocation, (WORKSPACE, node, SCHEMA52_REMOTE_RUN, None, "cleaned", None))
        for run, macro_id in ((SCHEMA52_REMOTE_RUN, None), (None, macro)):
            with db:
                db.execute(allocation, (WORKSPACE, node, run, macro_id, "clearing", None))
            invalid(allocation, (OTHER, node, run, macro_id, "active", None))
            with db:
                db.execute("DELETE FROM remote_managed_workspaces WHERE workspace_id=?", (WORKSPACE,))
