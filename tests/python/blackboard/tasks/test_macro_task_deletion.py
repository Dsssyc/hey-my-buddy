"""Offline deletion tests against the authoritative board and private state root."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import errno
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch

from blackboard.quota_support import seed_model_service
from blackboard.tasks.test_workflow import WorkflowTestCase
from support import macro_summaries, seed_buddy
from hey_my_buddy import workspace
from hey_my_buddy.blackboard.tasks import interruption, macro_task_deletion, macro_tasks, reclamation, storage, worker_sessions, workflow
from hey_my_buddy.buddy.harnesses import registry as harness_registry
from hey_my_buddy.buddy.node.daemon import _BoardControl
from hey_my_buddy.buddy.node.ledger import Attempt, Ledger
from hey_my_buddy.blackboard.store.db import board_id
from hey_my_buddy.private_dirs import ensure_private_dir, micro_task_root, session_record_path
from hey_my_buddy.errors import BoardError
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol.harness_declarations import HARNESS_DECLARATIONS
from hey_my_buddy.protocol.node_control import decode_envelope, decode_request, encode_envelope


PHYSICAL_STAGES = (
    "_delete_sessions",
    "_delete_workspaces",
    "_delete_private_roots",
    "_delete_session_records",
)


class MacroTaskDeletionTests(WorkflowTestCase):
    def test_issue_delivery_receipts_follow_the_deleted_macro_task(self):
        board = self.board()
        run = self.closed(board, 'issue-receipt', macro_task='Issue receipts')
        other = self.closed(board, 'retained-receipt', macro_task='Retained receipts', project='other')
        board.store.record_service_issue('scheduler', RuntimeError('private failure'))
        for index, item in enumerate((run, other)):
            board.call('task_observe', {'runId': item['runId'], 'reminderWaitId': f'wait-{index}'})
        with self.without_physical_io()[0]:
            macro_task_deletion.delete(board.store, run['macroTaskId'], 1)
        with board.store.db.read() as connection:
            rows = connection.execute('SELECT task_id FROM issue_deliveries').fetchall()
            self.assertEqual([row[0] for row in rows], [other['runId']])
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def closed(self, board, request_id, *, macro_task=None, macro_task_id=None, project="project"):
        extra = {"create_macro": {"title": macro_task, 'goal': macro_task}} if macro_task else {}
        if macro_task_id:
            extra["macroTaskId"] = macro_task_id
        run = self.submit(board, request_id=request_id, cwd=str(self.workdir(project)), **extra)
        cancelled = board.call("workflow_interrupt", {"runId": run["runId"]})
        board.call("workflow_cancel", {
            "runId": run["runId"], "note": "Private deletion fixture is settled",
        })
        return run

    def without_physical_io(self, *, failing=None):
        stack = ExitStack()
        calls = []
        for stage in PHYSICAL_STAGES:
            def perform(store, scope, name=stage):
                self.assertEqual(Path(store.directory).resolve(), self.directory)
                calls.append(name)
                if name == failing:
                    raise RuntimeError(f"interrupted at {name}")
                return []
            stack.enter_context(patch.object(macro_task_deletion, stage, side_effect=perform))
        return stack, calls

    def assert_code(self, code, function, *args):
        with self.assertRaises(BoardError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_process_blocker_retains_deletion_journal_and_rows_for_retry(self):
        from hey_my_buddy.protocol.reasons import reason
        board = self.board()
        run = self.closed(board, "cwd-blocker", macro_task="Blocked deletion")
        target = run["macroTaskId"]
        cause = reason("checkout.process-blockers", processes=[
            {"pid": 321, "startedAt": 456, "executable": "python"}], unreadableProcesses=[])
        with self.without_physical_io()[0], patch.object(macro_task_deletion, "_delete_workspaces",
                side_effect=BoardError("NOT_READY", "process blocker", reason=cause)):
            blocked = macro_task_deletion.delete(board.store, target, 1)
        self.assertEqual(blocked["state"], "deleting")
        self.assertEqual(blocked["failures"][0]["reason"], cause)
        with board.store.db.read() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM macro_task_deletions WHERE target_id=?", (target,)).fetchone())
        with self.without_physical_io()[0]:
            deleted = macro_task_deletion.delete(board.store, target, 1)
        self.assertTrue(deleted["duplicate"])
        self.assertEqual(deleted["deletionId"], blocked["deletionId"])
        self.assertEqual(deleted["state"], "deleted")

    def test_skipped_physical_stage_retains_rows_and_mark_until_retry(self):
        from hey_my_buddy.protocol.reasons import reason
        board = self.board()
        for stage, phase in (("_delete_sessions", "native-session"),
                             ("_delete_workspaces", "workspace"),
                             ("_delete_private_roots", "private-root"),
                             ("_delete_session_records", "session-records")):
            with self.subTest(stage=stage):
                run = self.closed(board, "skipped-" + phase, macro_task="Skipped physical phase")
                target = run["macroTaskId"]
                skipped = [{"path": str(self.directory / (phase + "-one")),
                            "reason": reason("macro-task-deletion.owner-unproven")},
                           {"path": str(self.directory / (phase + "-two")),
                            "reason": reason("macro-task-deletion.identity-changed")}]
                stack, calls = self.without_physical_io()
                with stack, patch.object(macro_task_deletion, stage, return_value=skipped):
                    blocked = macro_task_deletion.delete(board.store, target, 1)
                self.assertEqual((blocked["state"], blocked["deletedAt"]), ("deleting", None))
                self.assertEqual(blocked["failures"], [
                    {"objectKind": phase, "path": item["path"], "reason": item["reason"], "error": None}
                    for item in skipped])
                self.assertEqual(calls, list(PHYSICAL_STAGES[:PHYSICAL_STAGES.index(stage)])
                                 if stage in PHYSICAL_STAGES else list(PHYSICAL_STAGES[:3]))
                with board.store.db.read() as db:
                    self.assertIsNotNone(db.execute("SELECT 1 FROM macro_tasks WHERE macro_task_id=?",
                                                    (target,)).fetchone())
                    self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?",
                                                    (run["runId"],)).fetchone())
                    mark = db.execute("SELECT deletion_id FROM macro_task_deletions WHERE target_id=?",
                                      (target,)).fetchone()
                    self.assertEqual(mark["deletion_id"], blocked["deletionId"])
                self.assertEqual(macro_task_deletion.preview(board.store, target)["deletionState"], "deleting")
                with self.without_physical_io()[0]:
                    completed = macro_task_deletion.delete(board.store, target, 1)
                self.assertEqual((completed["state"], completed["duplicate"], completed["deletionId"]),
                                 ("deleted", True, blocked["deletionId"]))

    def test_os_error_retains_its_path_message_and_error_numbers(self):
        board = self.board()
        run = self.closed(board, "os-error", macro_task="Occupied private file")
        path = str(self.directory / "occupied-private-file")
        error = PermissionError(errno.EACCES, "file held open", path)
        error.winerror = 32
        with self.without_physical_io()[0], patch.object(macro_task_deletion, "_delete_private_roots",
                                                       side_effect=error):
            result = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(result["state"], "deleting")
        self.assertEqual(result["failures"], [{"objectKind": "private-root", "path": path,
            "reason": {"code": "macro-task-deletion.physical-failed", "params": {"errorCode": "IO_ERROR"}},
            "error": {"message": str(error), "errno": errno.EACCES, "winerror": 32}}])

    def test_started_deletion_preview_does_not_repeat_premark_gates(self):
        from hey_my_buddy.protocol.reasons import reason
        board = self.board()
        run = self.closed(board, "started-preview", macro_task="Already started")
        skipped = [{"path": str(self.directory / "retained"),
                    "reason": reason("macro-task-deletion.owner-unproven")}]
        with self.without_physical_io()[0], patch.object(macro_task_deletion, "_delete_workspaces",
                                                       return_value=skipped):
            result = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(result["state"], "deleting")
        with ExitStack() as stack:
            for gate in ("_busy", "_storage_in_use", "_unavailable_harnesses", "_blockers", "_scope_summary"):
                stack.enter_context(patch.object(macro_task_deletion, gate,
                                                side_effect=AssertionError("premark gate was repeated")))
            stack.enter_context(patch.object(macro_task_deletion.worker_sessions, "deletable_sessions",
                                            side_effect=PermissionError(13, "native receipt unavailable")))
            preview = macro_task_deletion.preview(board.store, run["macroTaskId"])
        self.assertEqual((preview["deletionState"], preview["microTaskCount"], preview["blockerTotal"],
                          preview["blockers"]), ("deleting", 1, 0, []))
        self.assertEqual(preview["scope"]["sessions"], {"count": None, "bytes": None})

    def test_preview_and_delete_use_entire_group_and_leave_other_group_untouched(self):
        board = self.board()
        first = self.closed(board, "first", macro_task="Disposable group")
        second = self.closed(board, "second", macro_task_id=first["macroTaskId"])
        other = self.closed(board, "other", macro_task="Retained group", project="retained-project")
        target = first["macroTaskId"]
        preview = macro_task_deletion.preview(board.store, target)
        self.assertEqual(preview["macroTaskId"], target)
        self.assertEqual(preview["microTaskCount"], 2)
        self.assertEqual(preview["unconcludedFailureCount"], 0)
        self.assertEqual(preview["blockerTotal"], 0)
        self.assertEqual(preview["backupRetention"], "until-backup-rotation")
        with self.without_physical_io()[0]:
            deleted = macro_task_deletion.delete(board.store, target, 2)
        self.assertEqual(deleted["state"], "deleted")
        self.assertEqual(deleted["microTaskCount"], 2)
        self.assertIsNotNone(deleted["deletedAt"])
        with board.store.db.read() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            for run in (first, second):
                self.assertIsNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
                self.assertIsNone(db.execute("SELECT 1 FROM tasks WHERE task_id=?", (run["runId"],)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (other["runId"],)).fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions WHERE target_id=?", (target,)).fetchone()[0], 0)
        self.assert_code("NOT_FOUND", macro_task_deletion.preview, board.store, target)
        self.assert_code("NOT_FOUND", macro_task_deletion.delete, board.store, target, 2)
        with self.assertRaises(BoardError) as caught:
            self.submit(board, request_id="deleted-target", macroTaskId=target)
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions WHERE target_id=?", (target,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)

    def test_count_revision_conflict_precedes_mark_and_physical_io(self):
        board = self.board()
        first = self.closed(board, "first", macro_task="Counted group")
        target = first["macroTaskId"]
        self.assertEqual(macro_task_deletion.preview(board.store, target)["microTaskCount"], 1)
        self.closed(board, "second", macro_task_id=target)
        stack, calls = self.without_physical_io()
        with stack:
            self.assert_code("REVISION_CONFLICT", macro_task_deletion.delete, board.store, target, 1)
        self.assertEqual(calls, [])
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0], 0)

    def test_preview_caps_blocker_detail_but_not_group_count(self):
        board = self.board()
        first = self.submit(board, request_id="queued-0", create_macro={"title": "Large group", 'goal': "Large group"})
        for number in range(1, 53):
            self.submit(board, request_id=f"queued-{number}", macroTaskId=first["macroTaskId"], kind="worktree")
        # This case counts queued tasks; the workflow fixture uses synthetic
        # manifests, so it supplies the ownership lookup at that physical seam.
        with patch('hey_my_buddy.workspace.resolve_allocation',return_value=None):
            preview = macro_task_deletion.preview(board.store, first["macroTaskId"])
        self.assertEqual(preview["microTaskCount"], 53)
        self.assertGreaterEqual(preview["blockerTotal"], 53)
        self.assertEqual(len(preview["blockers"]), 50)
        self.assertEqual(len({(item["runId"], item["reason"]["code"]) for item in preview["blockers"]}), 50)

    def test_run_group_counts_failed_without_conclusion_and_accepts_it(self):
        board = self.board()
        run = self.submit(board, request_id="unconcluded", cwd=str(self.workdir("unconcluded")))
        board.call("workflow_interrupt", {"runId": run["runId"]})
        target = "run:" + run["runId"]
        preview = macro_task_deletion.preview(board.store, target)
        self.assertEqual(preview["microTaskCount"], 1)
        self.assertEqual(preview["unconcludedFailureCount"], 1)
        self.assertEqual(preview["blockerTotal"], 0)
        with self.without_physical_io()[0]:
            result = macro_task_deletion.delete(board.store, target, 1)
        self.assertEqual(result["state"], "deleted")
        with board.store.db.read() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM macro_task_deletions").fetchone())

    def test_unsettled_run_rejected_with_structured_blocker(self):
        board = self.board()
        run = self.submit(board, request_id="queued", cwd=str(self.workdir("queued")))
        target = "run:" + run["runId"]
        preview = macro_task_deletion.preview(board.store, target)
        self.assertGreaterEqual(preview["blockerTotal"], 1)
        blocker = next(item for item in preview["blockers"] if item["reason"]["code"] == "macro-task-deletion.queued")
        self.assertEqual(blocker["runId"], run["runId"])
        self.assertEqual(blocker["reason"], {"code": "macro-task-deletion.queued", "params": {}})
        self.assertEqual(blocker["reason"]["params"], {})
        self.assertNotIn("resolution", blocker)
        self.assertNotIn("reasonCode", blocker)
        error = self.assert_code("MACRO_TASK_NOT_SETTLED", macro_task_deletion.delete, board.store, target, 1)
        self.assertEqual(error.details["blockerTotal"], preview["blockerTotal"])
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0], 0)

    def test_historical_router_dispatches_and_unattached_route_events_are_deleted(self):
        board = self.board()
        owner = self.closed(board, "route-owner", macro_task="Route history")
        other = self.closed(board, "route-other", macro_task="Other route history", project="route-other-project")
        target = owner["macroTaskId"]
        now = board.store.now()
        decision_id = "decision-delete-history"
        with board.store.db.write() as db:
            original = dict(db.execute("SELECT * FROM tasks WHERE task_id=?", (owner["runId"],)).fetchone())
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at) VALUES(?,?,?)",
                       (decision_id, "completed", now))
            db.execute("INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,task_id,updated_at)"
                       " VALUES(?,?,?,?,?)", (decision_id, "route-history", "hash", "route-latest", now))
            db.execute("INSERT INTO router_requests(decision_id,round,snapshot_json,frozen_at) VALUES(?,1,?,?)",
                       (decision_id, json.dumps({"baseInput": {"task": "Router private text"}}), now))
            db.execute("INSERT INTO workflow_routes(decision_id,run_id,state,exploration,created_at)"
                       " VALUES(?,?,?,?,?)", (decision_id, owner["runId"], "resolved", "counted", now))
            for index, task_id in enumerate(("route-earlier", "route-latest")):
                row = {**original, "task_id": task_id, "request_id": f"route-request-{index}",
                       "adapter": "decision", "spec_json": json.dumps({"adapter": "decision", "modelResponseWaitSeconds": 60}),
                       "selected_attempt_id": None, "active_attempt_id": None}
                columns = tuple(row)
                db.execute(f"INSERT INTO tasks({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                           tuple(row.values()))
                attempt_id = f"route-attempt-{index}"
                db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                           "adapter,shutdown_confirmed,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?)",
                           (attempt_id, task_id, 1, "fixture", "finished", "decision", 1, now, now))
                db.execute("INSERT INTO router_dispatches(node_id,task_id,decision_id,round,router_index,buddy_id,harness,provider,"
                           "model,effort,created_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,1,?,?,?,?,?,?,?)",
                           (task_id, decision_id, index, "fixture", "dsh", "deepseek-official",
                            "deepseek-flash", "off", now))
                db.execute("INSERT INTO router_claims(attempt_id,task_id,generation) VALUES(?,?,?)",
                           (attempt_id, task_id, 1))
            event = db.execute("INSERT INTO events(kind,payload_json,created_at) VALUES(?,?,?)",
                               ("router.answered", json.dumps({"decisionId": decision_id}), now))
            db.execute("INSERT INTO router_outcomes(receipt_id,request_id,router_index,buddy_id,phase,"
                       "task_id,attempt_id,outcome,event_seq) VALUES(?,?,?,?,?,?,?,?,?)",
                       ("route-outcome", "route-history", 0, "fixture", "review",
                        "route-earlier", "route-attempt-0", "answered", event.lastrowid))
            db.execute("INSERT INTO commands(command_id,task_id,kind,request_hash,response_json,subject)"
                       " VALUES(?,?,?,?,?,?)", ("route-command", "route-earlier", "fixture", "hash",
                                               '{"private":"Router private text"}', "host-1"))
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, target, 1)["state"], "deleted")
        with board.store.db.read() as db:
            for table, where, values in (
                ("tasks", "task_id IN (?,?)", ("route-earlier", "route-latest")),
                ("attempts", "attempt_id IN (?,?)", ("route-attempt-0", "route-attempt-1")),
                ("router_dispatches", "decision_id=?", (decision_id,)),
                ("router_claims", "task_id IN (?,?)", ("route-earlier", "route-latest")),
                ("workflow_routes", "decision_id=?", (decision_id,)),
                ("evaluation_decisions", "decision_id=?", (decision_id,)),
                ("router_outcomes", "receipt_id=?", ("route-outcome",)),
                ("events", "kind='router.answered' AND json_extract(payload_json,'$.decisionId')=?", (decision_id,)),
            ):
                with self.subTest(table=table):
                    self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", values).fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM commands WHERE command_id='route-command'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (other["runId"],)).fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_each_physical_interruption_keeps_mark_and_rows_for_retry(self):
        board = self.board()
        run = self.closed(board, "interrupted", macro_task="Interrupted group")
        target = run["macroTaskId"]
        deletion_id = None
        for stage in PHYSICAL_STAGES:
            with self.subTest(stage=stage):
                stack, calls = self.without_physical_io(failing=stage)
                with stack, self.assertRaises(RuntimeError):
                    macro_task_deletion.delete(board.store, target, 1)
                self.assertIn(stage, calls)
                with board.store.db.read() as db:
                    deletion = db.execute("SELECT deletion_id FROM macro_task_deletions WHERE target_id=?", (target,)).fetchone()
                    self.assertIsNotNone(deletion)
                    self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)
                    if deletion_id is None:
                        deletion_id = deletion["deletion_id"]
                    self.assertEqual(deletion["deletion_id"], deletion_id)
        with self.without_physical_io()[0]:
            done = macro_task_deletion.delete(board.store, target, 1)
        self.assertEqual(done["deletionId"], deletion_id)
        self.assertEqual(done["state"], "deleted")

    def test_final_transaction_failure_rolls_back_all_rows_then_retries(self):
        board = self.board()
        run = self.closed(board, "transaction", macro_task="Transaction group")
        target = run["macroTaskId"]
        stack, _ = self.without_physical_io()
        with stack, patch.object(macro_task_deletion, "_delete_rows", side_effect=RuntimeError("injected final transaction failure")):
            with self.assertRaises(RuntimeError):
                macro_task_deletion.delete(board.store, target, 1)
        with board.store.db.read() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM macro_task_deletions WHERE target_id=?", (target,)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, target, 1)["state"], "deleted")

    def test_failure_after_row_removal_rolls_back_entire_final_transaction(self):
        board = self.board()
        run = self.closed(board, "after-rows", macro_task="After rows")
        target = run["macroTaskId"]
        original = macro_task_deletion._delete_rows
        def fail_after_rows(*args):
            original(*args)
            raise RuntimeError("injected before final commit")
        with self.without_physical_io()[0], patch.object(macro_task_deletion, "_delete_rows",
                                                         side_effect=fail_after_rows):
            with self.assertRaisesRegex(RuntimeError, "before final commit"):
                macro_task_deletion.delete(board.store, target, 1)
        with board.store.db.read() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM macro_task_deletions WHERE target_id=?",
                                            (target,)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?",
                                            (run["runId"],)).fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, target, 1)["state"], "deleted")

    def test_notification_failure_after_commit_leaves_no_deletion_record(self):
        board = self.board()
        run = self.closed(board, "after-commit", macro_task="After commit")
        target = run["macroTaskId"]
        with self.without_physical_io()[0], patch.object(board.store, "_notify",
                                                         side_effect=RuntimeError("injected after commit")):
            with self.assertRaisesRegex(RuntimeError, "after commit"):
                macro_task_deletion.delete(board.store, target, 1)
        with board.store.db.read() as db:
            record = db.execute("SELECT 1 FROM macro_task_deletions WHERE target_id=?",
                                (target,)).fetchone()
            self.assertIsNone(record)
            self.assertIsNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)
        self.assert_code("NOT_FOUND", macro_task_deletion.delete, board.store, target, 1)
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)

    def test_private_evidence_is_scoped_to_target(self):
        board = self.board()
        target = self.closed(board, "private-target", macro_task="Private evidence")
        other = self.closed(board, "private-other", macro_task="Other private evidence", project="private-other-project")

        def materialize(run):
            task_id = run["runId"]
            native = micro_task_root(self.directory, "dsh", task_id) / "native"
            evidence = self.directory / "attempts" / task_id / "attempt-fixture"
            for path in (native / "session", evidence / "task.txt"):
                native_path(path.parent).mkdir(parents=True, exist_ok=True)
                native_path(path).write_text("private fixture", encoding="utf-8", newline="\n")
            return native.parent, evidence.parent

        target_paths = materialize(target)
        other_paths = materialize(other)
        with ExitStack() as stack:
            for stage in ("_delete_sessions", "_delete_workspaces"):
                stack.enter_context(patch.object(macro_task_deletion, stage, return_value=[]))
            result = macro_task_deletion.delete(board.store, target["macroTaskId"], 1)
        self.assertEqual(result["state"], "deleted")
        for path in target_paths:
            self.assertFalse(native_path(path).exists(), path)
        for path in other_paths:
            self.assertTrue(native_path(path).exists(), path)

    def test_run_tree_closes_lead_ownership_routing_and_fixes(self):
        board = self.board()
        root = self.closed(board, "tree-root")
        lead_owned = self.closed(board, "tree-lead-owned", project="tree-lead-owned")
        other = self.closed(board, "tree-other", project="tree-other")
        now = board.store.now()
        with board.store.db.write() as db:
            lead_input = db.execute("SELECT workspace_id,input_manifest_sha256 FROM workflow_artifacts"
                                      " WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1",
                                      (root['runId'],)).fetchone()
            db.execute("INSERT INTO workflow_turns(turn_id,run_id,turn_index,resume_mode,input_json,access,"
                       "workspace_id,workspace_manifest_sha256,expected_seconds,state,created_at,updated_at)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("lead-tree-turn", root["runId"], 1, "initial", '{"version":4}', "write",
                        lead_input['workspace_id'], lead_input['input_manifest_sha256'], 60,
                        "returned", now, now))
            db.execute("INSERT INTO workflow_lead_tasks(owned_run_id,lead_run_id,lead_turn_id,created_at)"
                       " VALUES(?,?,?,?)", (lead_owned["runId"], root["runId"], "lead-tree-turn", now))
            db.execute("INSERT INTO workflow_fixes(run_id,fixed_run_id,created_at) VALUES(?,?,?)",
                       (lead_owned["runId"], root["runId"], now))
        # A historical Router execution belongs to the nested owned run it routed.
        from hey_my_buddy.blackboard.routing import router_sequence
        router_id = 'tree-router-task'
        with board.store.db.write() as db:
            spec = json.dumps({'adapter': 'decision', 'cwd': str(self.workdir('tree-router')), 'task': 'route'})
            db.execute("INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,revision,created_at,updated_at) VALUES(?,?,json_set(?,'$.modelResponseWaitSeconds',30),?,2,'decision',?,'cancelled',1,?,?)",
                       (router_id, 'tree-router-request', spec, 'router-fixture',
                        str(self.workdir('tree-router')), now, now))
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at)"
                       " VALUES('tree-decision','completed',?)", (now,))
            db.execute("INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,task_id,updated_at)"
                       " VALUES('tree-decision','tree-routing','router-fixture',?,?)", (router_id, now))
            router_sequence.freeze_request(db, 'tree-decision',
                                           snapshot={'facts': {}, 'baseInput': {'task': 'route'}, 'inspections': []}, now=now)
            router_sequence.reserve_dispatch(db, decision_id='tree-decision', task_id=router_id, router_index=0,
                                             buddy={'buddyId': 'fixture', 'harness': 'dsh', 'provider': 'fixture',
                                                    'model': 'router', 'effort': 'max'}, now=now)
            db.execute("INSERT INTO workflow_routes(decision_id,run_id,state,exploration,created_at)"
                       " VALUES('tree-decision',?,'resolved','counted',?)", (lead_owned['runId'], now))
        target = "run:" + root["runId"]
        with board.store.db.read() as db:
            members = db.execute(f'SELECT task_id,group_id FROM ({macro_tasks.MEMBERS_SQL})').fetchall()
        by_task = {row['task_id']: row['group_id'] for row in members}
        self.assertEqual(by_task[router_id], target)
        self.assertNotIn('run:' + lead_owned['runId'],
                         {row['macroTaskId'] for row in macro_summaries(board.call('macro_task_list', {}))})
        self.assertEqual(macro_task_deletion.preview(board.store, target)["microTaskCount"], 2)
        self.assertEqual(by_task[lead_owned["runId"]], target)
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, target, 2)["state"], "deleted")
        with board.store.db.read() as db:
            for run in (root, lead_owned):
                self.assertIsNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (other["runId"],)).fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM tasks WHERE task_id=?', (router_id,)).fetchone())
            for table in ("workflow_lead_tasks", "workflow_fixes"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_multiple_attempt_generations_and_fk_dependents_are_removed_together(self):
        board = self.board()
        run = self.closed(board, "generations", macro_task="Generations")
        other = self.closed(board, "generations-other", macro_task="Other generations",
                            project="generations-other")
        task_id = run["runId"]
        now = board.store.now()
        attempt_ids = ("generation-one", "generation-two")
        with board.store.db.write() as db:
            initial = db.execute("SELECT workspace_id,input_manifest_sha256 FROM workflow_artifacts"
                                 " WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1", (task_id,)).fetchone()
            for generation, attempt_id in enumerate(attempt_ids, 1):
                db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                           "adapter,shutdown_confirmed,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?)",
                           (attempt_id, task_id, generation, "fixture", "finished", "dsh", 1, now, now))
                db.execute("INSERT INTO workflow_turns(turn_id,run_id,attempt_id,generation,turn_index,"
                           "resume_mode,input_json,workspace_id,workspace_manifest_sha256,access,expected_seconds,state,created_at,updated_at)"
                           " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (f"turn-{generation}", task_id, attempt_id, generation, generation,
                            "initial", '{"version":4}', initial['workspace_id'], initial['input_manifest_sha256'],
                            "write", 60, "returned", now, now))
                db.execute("INSERT INTO attempt_process_identities(attempt_id,boot_id,root_pid,"
                           "root_started_at) VALUES(?,?,?,?)",
                           (attempt_id, "fixture-boot", generation + 100, generation + 1000))
                db.execute("INSERT INTO attempt_interruptions(attempt_id,evidence_kind,state)"
                           " VALUES(?,?,?)", (attempt_id, "identity-absent", "settled"))
                db.execute("INSERT INTO attempt_shutdown_evidence(attempt_id,evidence_kind,detail_json,observed_at)"
                           " VALUES(?,?,?,?)", (attempt_id, "identity-absent", "{}", now))
                board.store._write_runtime_issue(db, 'fixture', BoardError('FIXTURE', 'private issue'),
                                                attempt=board.store._attempt_row(db, attempt_id), now=now)
                db.execute("INSERT INTO attempt_activity(attempt_id,task_id,activity_json,"
                           "updated_at) VALUES(?,?,?,?)",
                           (attempt_id, task_id, "{}", now))
                db.execute("INSERT INTO attempt_reminders(attempt_id,silence_started_at,tool_in_progress,created_at)"
                           " VALUES(?,?,?,?)", (attempt_id, now, 0, now))
                db.execute("INSERT INTO messages(message_id,task_id,attempt_id,inquiry_id,direction,"
                           "body,payload_hash,state,created_at,updated_at)"
                           " VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (f"message-{generation}", task_id, attempt_id, f"inquiry-{generation}",
                            "outbound", "private content", "hash", "delivered", now, now))
                db.execute("INSERT INTO artifacts(artifact_id,task_id,attempt_id,kind,location,content_hash,"
                           "size_bytes,created_at) VALUES(?,?,?,?,?,?,?,?)",
                           (f"artifact-{generation}", task_id, attempt_id, "fixture", "private-location",
                            f"hash-{generation}", 15, now))
                db.execute("INSERT INTO resource_claims(claim_id,task_id,attempt_id,resource,kind,state,created_at)"
                           " VALUES(?,?,?,?,?,?,?)", (f"claim-{generation}", task_id, attempt_id,
                            f"fixture-{generation}", "cwd", "released", now))
            db.execute("UPDATE tasks SET selected_attempt_id=?,active_attempt_id=? WHERE task_id=?",
                       (attempt_ids[0], attempt_ids[1], task_id))
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, run["macroTaskId"], 1)["state"], "deleted")
        with board.store.db.read() as db:
            for table in ("attempts", "workflow_turns", "attempt_process_identities",
                          "attempt_interruptions", "attempt_shutdown_evidence", "execution_issues",
                          "attempt_activity", "attempt_reminders", "messages", "artifacts",
                          "resource_claims"):
                with self.subTest(table=table):
                    self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE " +
                                                ("run_id=?" if table == "workflow_turns" else
                                                 "task_id=?" if table in ("attempts", "attempt_activity",
                                                                           "messages", "artifacts", "resource_claims") else
                                                 "attempt_id IN (?,?)"),
                                                (task_id,) if table in ("attempts", "workflow_turns",
                                                                        "attempt_activity", "messages",
                                                                        "artifacts", "resource_claims")
                                                else attempt_ids).fetchone()[0], 0)
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (other["runId"],)).fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unsettled_states_and_dangling_attempt_pointers_refuse_before_mark(self):
        board = self.board()
        run = self.closed(board, "eligibility", macro_task="Eligibility")
        target = run["macroTaskId"]
        with board.store.db.read() as db:
            original_task = dict(db.execute("SELECT * FROM tasks WHERE task_id=?", (run["runId"],)).fetchone())
            original_run = dict(db.execute("SELECT * FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            initial = db.execute("SELECT workspace_id,input_manifest_sha256 FROM workflow_artifacts"
                                 " WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1", (run["runId"],)).fetchone()
        cases = (
            ("queued", original_run["state"], "queued"),
            ("running", original_run["state"], "running"),
            ("cancelling", original_run["state"], "running"),
            ("reconciliation-needed", original_run["state"], "running"),
            (original_task["state"], "executing", "running"),
            (original_task["state"], "awaiting-host", "awaiting-host"),
            (original_task["state"], "waiting-owned", "running"),
            (original_task["state"], "waiting-owned", "running"),
            (original_task["state"], "delivered", "review"),
        )
        for task_state, run_state, reason in cases:
            with self.subTest(task_state=task_state, run_state=run_state):
                with board.store.db.write() as db:
                    db.execute("UPDATE tasks SET state=? WHERE task_id=?", (task_state, run["runId"]))
                    pair = (None, None) if run_state in ('accepted', 'cancelled') else (
                        initial['workspace_id'], initial['input_manifest_sha256'])
                    db.execute("UPDATE workflow_runs SET state=?,workspace_id=?,workspace_manifest_sha256=?"
                               " WHERE run_id=?", (run_state, *pair, run["runId"]))
                preview = macro_task_deletion.preview(board.store, target)
                self.assertIn("macro-task-deletion." + reason, {blocker["reason"]["code"] for blocker in preview["blockers"]})
                error = self.assert_code("MACRO_TASK_NOT_SETTLED", macro_task_deletion.delete,
                                         board.store, target, 1)
                self.assertIn("macro-task-deletion." + reason, {blocker["reason"]["code"] for blocker in error.details["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE tasks SET state=?,selected_attempt_id='missing-attempt' WHERE task_id=?",
                       (original_task["state"], run["runId"]))
            db.execute("UPDATE workflow_runs SET state=?,workspace_id=NULL,workspace_manifest_sha256=NULL"
                       " WHERE run_id=?", (original_run["state"], run["runId"]))
        self.assertIn("macro-task-deletion.stop-unconfirmed", {b["reason"]["code"] for b in
                         macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE tasks SET selected_attempt_id=NULL,active_attempt_id='missing-attempt'"
                       " WHERE task_id=?", (run["runId"],))
        self.assertIn("macro-task-deletion.stop-unconfirmed", {b["reason"]["code"] for b in
                         macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0], 0)

    def test_finished_but_unconfirmed_attempt_refuses_and_confirmed_attempt_allows(self):
        board = self.board()
        run = self.closed(board, "unconfirmed", macro_task="Unconfirmed")
        now = board.store.now()
        with board.store.db.write() as db:
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                       "adapter,shutdown_confirmed,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?)",
                       ("finished-unconfirmed", run["runId"], 1, "fixture", "finished", "dsh", 0, now, now))
        preview = macro_task_deletion.preview(board.store, run["macroTaskId"])
        stop = next(b for b in preview["blockers"] if b["reason"]["code"] == "macro-task-deletion.stop-unconfirmed")
        self.assertEqual(stop["attemptIds"], ["finished-unconfirmed"])
        self.assert_code("MACRO_TASK_NOT_SETTLED", macro_task_deletion.delete,
                         board.store, run["macroTaskId"], 1)
        with board.store.db.write() as db:
            db.execute("UPDATE attempts SET shutdown_confirmed=1 WHERE attempt_id='finished-unconfirmed'")
        self.assertEqual(macro_task_deletion.preview(board.store, run["macroTaskId"])["blockerTotal"], 0)
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, run["macroTaskId"], 1)["state"], "deleted")

    def test_recovered_shutdown_allows_deletion_of_concluded_macro_task(self):
        board = self.board()
        run = self.closed(board, "historic-unconfirmed", macro_task="Historic unconfirmed")
        attempt_id = "historic-finished"
        now = board.store.now()
        result = {
            "status": "failed", "result": None, "artifacts": [], "shutdownConfirmed": False,
            "exitCode": None, "signal": None, "error": "Execution was interrupted",
            "logPaths": {}, "runtimeIdentity": None, "terminationReason": "interrupted", "completedAt": now,
        }
        identity = {"bootId": "macos:00000000-0000-0000-0000-000000000001",
                    "pid": 123, "startedAt": 123250000, "jobName": None}
        with board.store.db.write() as connection:
            connection.execute(
                "INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                "adapter,result_json,result_form,shutdown_confirmed,identity_confirmed_at,created_at,updated_at)"
                " VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?,?,?,?)",
                (attempt_id, run["runId"], 1, "fixture", "finished", "dsh", json.dumps(result),
                 "current-report-v2", 0, now, now, now),
            )
            connection.execute("INSERT INTO attempt_interruptions VALUES(?,?,'settled',NULL)",
                               (attempt_id, "identity-absent"))
            board.store.insert_attempt_dispatch(connection, attempt_id, 'a' * 64, {})
            task = dict(connection.execute("SELECT * FROM tasks WHERE task_id=?", (run["runId"],)).fetchone())
            workflow = dict(connection.execute("SELECT * FROM workflow_runs WHERE run_id=?", (run["runId"],)).fetchone())
            macro_activity = tuple(connection.execute(
                "SELECT activity_seq,activity_at FROM macro_tasks WHERE macro_task_id=?", (run["macroTaskId"],),
            ).fetchone())
        self.assert_code("MACRO_TASK_NOT_SETTLED", macro_task_deletion.delete,
                         board.store, run["macroTaskId"], 1)
        with board.store.db.write() as connection:
            interruption.record_identity(connection, attempt_id, identity)
        with patch("hey_my_buddy.workspace.seal") as seal, \
             patch.object(board.store.decisions, "complete") as complete:
            confirmed = board.store.confirm_execution_shutdown(attempt_id, {
                "kind": "execution-node", "execution": "boot-changed"})
            self.assertTrue(confirmed["committed"])
            self.assert_code("MACRO_TASK_BUSY", macro_task_deletion.delete, board.store, run["macroTaskId"], 1)
            board.store.record_execution_issue(attempt_id, "credential-cleanup", OSError("cleanup blocked"))
            board.store.clear_execution_issue(attempt_id, "credential-cleanup")
            board.store.complete_execution_cleanup(attempt_id)
            seal.assert_not_called()
            complete.assert_not_called()
        with board.store.db.read() as connection:
            self.assertEqual(dict(connection.execute("SELECT * FROM tasks WHERE task_id=?",
                                                     (run["runId"],)).fetchone()), task)
            self.assertEqual(dict(connection.execute("SELECT * FROM workflow_runs WHERE run_id=?",
                                                     (run["runId"],)).fetchone()), workflow)
            self.assertEqual(tuple(connection.execute(
                "SELECT activity_seq,activity_at FROM macro_tasks WHERE macro_task_id=?", (run["macroTaskId"],),
            ).fetchone()), macro_activity)
            attempt = board.store._attempt_row(connection, attempt_id)
            self.assertEqual(json.loads(attempt["result_json"]), {**result, "shutdownConfirmed": True})
            self.assertFalse(attempt["cleanup_pending"])
            self.assertEqual(
                [row["kind"] for row in connection.execute("SELECT kind FROM events WHERE attempt_id=? ORDER BY seq",
                                                           (attempt_id,))],
                ["execution.shutdown_confirmed", "execution.issue", "execution.issue_resolved",
                 "execution.materials_cleaned"],
            )
        self.assertEqual(macro_task_deletion.preview(board.store, run["macroTaskId"])["blockerTotal"], 0)
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, run["macroTaskId"], 1)["state"], "deleted")

    def test_open_request_pending_continuation_route_and_applying_cleanup_refuse(self):
        board = self.board()
        run = self.closed(board, "pending-links", macro_task="Pending links")
        now = board.store.now()
        target = run["macroTaskId"]
        with board.store.db.write() as db:
            db.execute("INSERT INTO workflow_requests(request_id,run_id,summary,payload_json,state,"
                       "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                       ("pending-request", run["runId"], "private", "{}", "open", now, now))
        self.assertIn("macro-task-deletion.awaiting-host", {b["reason"]["code"] for b in macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_requests SET state='superseded' WHERE request_id='pending-request'")
            db.execute("INSERT INTO workflow_continuations(continuation_id,run_id,kind,"
                       "input_text,workspace_facts_role,state,created_at) VALUES(?,?,?,?,?,?,?)",
                       ("pending-continuation", run["runId"], "manual", "private", "pending", "recorded", now))
        self.assertIn("macro-task-deletion.queued", {b["reason"]["code"] for b in macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_continuations SET state='queued' WHERE continuation_id='pending-continuation'")
        self.assertIn("macro-task-deletion.queued", {b["reason"]["code"] for b in macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_continuations SET state='cancelled' WHERE continuation_id='pending-continuation'")
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at) VALUES(?,?,?)",
                       ("pending-decision", "pending", now))
            db.execute("INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,"
                       "updated_at) VALUES(?,?,?,?)", ("pending-decision", "pending-route", "hash", now))
            from hey_my_buddy.blackboard.routing import router_sequence
            router_sequence.freeze_request(db, "pending-decision", snapshot={"baseInput": {"task": "private"}}, now=now)
            db.execute("INSERT INTO workflow_routes(decision_id,run_id,state,exploration,created_at)"
                       " VALUES(?,?,?,?,?)", ("pending-decision", run["runId"], "pending", "counted", now))
        self.assertIn("macro-task-deletion.routing", {b["reason"]["code"] for b in macro_task_deletion.preview(board.store, target)["blockers"]})
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_routes SET state='resolved' WHERE decision_id='pending-decision'")
            db.execute("INSERT INTO workspace_cleanup_plans(plan_id,run_id,workspace_id,path,kind,"
                       "state,evidence_json,retention_json,created_at)"
                       " VALUES(?,?,?,?,?,?,?,?,?)",
                       ("applying-plan", run["runId"], "workspace", "private", "worktree",
                        "applying", "{}", "{}", now))
        self.assert_code("MACRO_TASK_BUSY", macro_task_deletion.preview, board.store, target)
        self.assert_code("MACRO_TASK_BUSY", macro_task_deletion.delete, board.store, target, 1)
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0], 0)
        with board.store.db.write() as db:
            db.execute("UPDATE workspace_cleanup_plans SET state='applied' WHERE plan_id='applying-plan'")
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, target, 1)["state"], "deleted")
        with board.store.db.read() as db:
            for table in ("workflow_requests", "workflow_continuations", "workflow_routes",
                          "workspace_cleanup_plans", "decision_requests", "evaluation_decisions"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_complete_set_exceeds_list_limits_when_every_run_is_settled(self):
        board = self.board()
        first = self.closed(board, "large-set-0", macro_task="Large settled set")
        members = [first]
        count = max(macro_tasks.LIST_MAX_LIMIT, macro_tasks.TIMELINE_MAX_LIMIT) + 1
        for index in range(1, count):
            members.append(self.closed(board, f"large-set-{index}", macro_task_id=first["macroTaskId"]))
        other = self.closed(board, "large-set-other", macro_task="Retained large-set neighbor",
                            project="large-set-other")
        self.assertEqual(macro_task_deletion.preview(board.store, first["macroTaskId"])["microTaskCount"], count)
        with self.without_physical_io()[0]:
            self.assertEqual(macro_task_deletion.delete(board.store, first["macroTaskId"], count)["microTaskCount"], count)
        with board.store.db.read() as db:
            clause = ",".join("?" for _ in members)
            ids = tuple(run["runId"] for run in members)
            self.assertEqual(db.execute(f"SELECT COUNT(*) FROM workflow_runs WHERE run_id IN ({clause})", ids).fetchone()[0], 0)
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?", (other["runId"],)).fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_native_session_identity_is_deduplicated_and_failure_keeps_mark(self):
        board = self.board()
        run = self.closed(board, "native-owner", macro_task="Native owner")
        target = run["macroTaskId"]
        session_id = "11111111-1111-4111-8111-111111111111"
        now = board.store.now()
        with board.store.db.write() as db:
            for generation, mode in ((1, "initial"), (2, "native-session")):
                attempt_id = f"native-attempt-{generation}"
                receipt = {"result": {"nativeSession": {"harness": "codex", "sessionId": session_id,
                               "captured": True, "storageOwner": "harness-user-store", "resumeMode": mode},
                            "nativeCheckpoint": {"version": 1, "sessionId": session_id,
                               "taskId": run["runId"], "attemptId": attempt_id}}}
                db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                           "adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at)"
                           " VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?,?,?)",
                           (attempt_id, run["runId"], generation, "fixture", "finished", "codex", 1,
                            json.dumps(receipt), 'archived-report-v1', now, now))
        calls = []
        def delete_native(ids, *, state_dir):
            self.assertIs(state_dir, board.store.directory)
            calls.append(ids)
            if len(calls) == 1:
                raise OSError("offline adapter interruption")
            return {session_id: "already-gone"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(harness_registry, "adapter",
                                             side_effect=lambda harness: SimpleNamespace(delete_sessions=delete_native)))
            for stage in PHYSICAL_STAGES[1:]:
                stack.enter_context(patch.object(macro_task_deletion, stage, return_value=[]))
            interrupted = macro_task_deletion.delete(board.store, target, 1)
            self.assertEqual(interrupted["state"], "deleting")
            self.assertEqual(interrupted["failures"], [{"objectKind": "native-session", "path": None,
                "reason": {"code": "macro-task-deletion.physical-failed", "params": {"errorCode": "IO_ERROR"}},
                "error": {"message": "offline adapter interruption", "errno": None, "winerror": None}}])
            with board.store.db.read() as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM attempts WHERE attempt_id='native-attempt-1'").fetchone())
            completed = macro_task_deletion.delete(board.store, target, 1)
        self.assertEqual(completed["state"], "deleted")
        self.assertEqual(completed["deletionId"], interrupted["deletionId"])
        self.assertEqual(calls, [[session_id], [session_id]])
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='macro_task.deleted'").fetchone()[0], 0)

    def test_remote_native_deletion_is_retryable_and_releases_storage_lock_during_rpc(self):
        board = self.board()
        run = self.submit(board, request_id="remote-owner", kind="none", access="read",
                          create_macro={"title": "Remote owner", "goal": "Settle the session"})
        board.call("workflow_interrupt", {"runId": run["runId"]})
        board.call("workflow_cancel", {"runId": run["runId"], "note": "Ready for deletion"})
        remote = "00000000-0000-4000-8000-000000000045"
        session = {"harness": "codex", "sessionId": "remote-session"}
        now = board.store.now()
        with board.store.db.write() as db:
            db.execute("INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)"
                       " VALUES(?,'remote','win32','AMD64',?,?)", (remote, now, now))
            db.execute("INSERT INTO harness_health(node_id,harness,status) VALUES(?,'codex','ready')", (remote,))
            result = {"result": {"nativeSession": session | {"captured": True, "storageOwner": "harness-user-store",
                                                             "resumeMode": "initial"},
                                 "nativeCheckpoint": {"version": 1, "sessionId": session["sessionId"],
                                                      "taskId": run["runId"], "attemptId": "remote-attempt"}}}
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                       "adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at)"
                       " VALUES(?,'remote-attempt',?,1,'fixture','finished','codex',1,?,'archived-report-v1',?,?)",
                       (remote, run["runId"], json.dumps(result), now, now))
        online = False

        def connect(node_id):
            self.assertEqual(node_id, remote)
            with storage.locked(board.store), board.store.db.write() as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM macro_task_deletions").fetchone())
            if not online:
                raise BoardError("C4_UNAVAILABLE", "Remote relay is offline")
            return SimpleNamespace(call=delete)

        def delete(method, **fields):
            self.assertEqual(method, "delete_sessions")
            if fields["sessions"]:
                self.assertEqual(fields["sessions"], [session])
            else:
                self.assertEqual(fields["attemptTasks"], [run["runId"]])
            return {"deleted": fields["sessions"]}

        board.store.node_pool = SimpleNamespace(get=connect)
        first = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(first["state"], "deleting")
        self.assertEqual(first["failures"][0]["reason"]["params"].get("errorCode"), "C4_UNAVAILABLE", first)
        with board.store.db.read() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM attempts WHERE attempt_id='remote-attempt'").fetchone())
        online = True
        final = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(final["state"], "deleted", final)
        self.assertEqual(final["deletionId"], first["deletionId"])

    def test_remote_deletion_reclaims_material_for_historical_none_and_worktree_attempts(self):
        board = self.board()
        self.enterContext(patch.object(workflow, "_workspace_module", workspace))
        source = self.workdir("remote-source")
        workspace._git(source, "init", "-q")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Base", "--allow-empty")
        remote, foreign = str(uuid4()), str(uuid4())
        root = self.workdir("remote-material")
        ledger = Ledger(root / "node.sqlite3", remote, capacity=1)
        self.addCleanup(ledger.close)
        control = _BoardControl(SimpleNamespace(root=root, ledger=ledger, is_local_board=lambda board: False,
                                            attempt_state=lambda board: root / "boards" / board))
        now = board.store.now()
        with board.store.db.write() as db:
            owner = board_id(db)
            db.execute("INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)"
                       " VALUES(?,'remote',?,'AMD64',?,?)", (remote, sys.platform, now, now))
            db.execute("INSERT INTO harness_health(node_id,harness,status) VALUES(?,'codex','ready')", (remote,))
            seed_buddy(db, buddy_id="remote-codex", harness="codex", provider="openai",
                       model="fixture-model", effort="low", node_id=remote)

        def call(method, **fields):
            self.assertEqual(method, "delete_sessions")
            with (encode_envelope(fields | {"boardId": owner, "nodeId": remote}) as request,
                  patch.object(control, "_decode", side_effect=lambda method, payload: decode_request(
                      method, payload, board_id=owner)),
                  control.delete_sessions(request) as response):
                return decode_envelope(response)

        board.store.node_pool = SimpleNamespace(get=lambda node_id: SimpleNamespace(call=call))
        for kind in ("none", "worktree"):
            with self.subTest(kind=kind):
                macro = {"title": kind, "goal": "Settle the material"} if kind == "worktree" else None
                selection = ({"executionTarget": remote, "buddy": "remote / codex / openai / fixture-model / low"}
                             if kind == "worktree" else {})
                run = self.submit(board, request_id="remote-" + kind, kind=kind, access="read", cwd=str(source),
                                  create_macro=macro, **selection)
                run_id = run["runId"]
                group = run["macroTaskId"] or "run:" + run_id
                board.call("workflow_interrupt", {"runId": run_id})
                board.call("workflow_cancel", {"runId": run_id, "note": "Ready for deletion"})
                attempt = Attempt(owner, remote, run_id, str(uuid4()), 1)
                with board.store.db.write() as db:
                    if kind == "none":
                        # Schema 53 retains remote none only as historical evidence.
                        db.execute("UPDATE workflow_runs SET target_node_id=? WHERE run_id=?", (remote, run_id))
                    db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                               "adapter,shutdown_confirmed,session_group_id,created_at,updated_at)"
                               " VALUES(?,?,?,1,'fixture','finished','codex',1,?,?,?)",
                               (remote, attempt.attempt_id, run_id, group, now, now))

                def paths(board_identity):
                    state = root / "boards" / board_identity
                    private = micro_task_root(state, "codex", run_id) / "native" / "history.jsonl"
                    record = session_record_path(state, group, attempt.attempt_id)
                    evidence = state / "attempts" / run_id / attempt.attempt_id / "execution.stdout.log"
                    return private, record, evidence

                owned_files, foreign_files = paths(owner), paths(foreign)
                for path in owned_files + foreign_files:
                    ensure_private_dir(path.parent)
                    native_path(path).write_bytes(b"fixture\n")
                final = macro_task_deletion.delete(board.store, group, 1)
                self.assertEqual(final["state"], "deleted", final)
                self.assertFalse(any(native_path(path).exists() for path in owned_files))
                self.assertTrue(all(native_path(path).exists() for path in foreign_files))

    def test_local_node_session_deletion_requires_full_confirmation(self):
        board = self.board()
        run = self.closed(board, "local-confirm", macro_task="Local confirmation")
        session_id = "22222222-2222-4222-8222-222222222222"
        now = board.store.now()
        with board.store.db.write() as db:
            receipt = {"result": {"nativeSession": {"harness": "codex", "sessionId": session_id,
                                                    "captured": True, "storageOwner": "harness-user-store",
                                                    "resumeMode": "initial"},
                                  "nativeCheckpoint": {"version": 1, "sessionId": session_id,
                                                       "taskId": run["runId"], "attemptId": "local-attempt"}}}
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                       "adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at)"
                       " VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'local-attempt',?,1,'fixture',"
                       "'finished','codex',1,?,'archived-report-v1',?,?)",
                       (run["runId"], json.dumps(receipt), now, now))

        def unconfirmed(method, **fields):
            self.assertEqual(fields["sessions"], [{"harness": "codex", "sessionId": session_id}])
            return {"deleted": []}

        board.store.local_node = SimpleNamespace(call=unconfirmed)
        with ExitStack() as stack:
            for stage in PHYSICAL_STAGES[1:]:
                stack.enter_context(patch.object(macro_task_deletion, stage, return_value=[]))
            first = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
            self.assertEqual(first["state"], "deleting")
            self.assertEqual(first["failures"][0]["reason"]["params"]["errorCode"], "NODE_SESSION_DELETE_UNCONFIRMED")
            with board.store.db.read() as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM attempts WHERE attempt_id='local-attempt'").fetchone())
            board.store.local_node = SimpleNamespace(call=lambda method, **fields: {"deleted": fields["sessions"]})
            final = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(final["state"], "deleted", final)
        self.assertEqual(final["deletionId"], first["deletionId"])

    def test_remote_workspace_cleanup_journals_pending_and_never_opens_remote_checkout(self):
        board = self.board()
        run = self.submit(board, request_id="remote-workspace", kind="worktree",
                          create_macro={"title": "Remote workspace", "goal": "Settle the checkout"})
        run_id = run["runId"]
        claim = self.claim(board, run_id=run_id)
        self.finish_turn(board, claim)
        attempt_id = claim["claim"]["attempt"]["attemptId"]
        with patch.object(board.store.workflow, "_reclaim_checkout", return_value={"removed": False}):
            view = board.call("workflow_get", {"runId": run_id})
            board.call("workflow_cancel", {"runId": run_id, "artifactId": view["finalArtifactId"],
                                              "note": "Ready for cleanup"})
        remote = "00000000-0000-4000-8000-000000000045"
        ledger_id = "00000000-0000-4000-8000-000000000089"
        allocation_id = "ws-" + "3" * 32
        logical_root = board.directory.resolve() / "workspaces" / allocation_id / "checkout"
        now = board.store.now()
        with board.store.db.write() as db:
            db.execute("INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at,ledger_id)"
                       " VALUES(?,'remote','win32','AMD64',?,?,?)", (remote, now, now, ledger_id))
            db.execute("UPDATE workflow_runs SET target_node_id=? WHERE run_id=?", (remote, run_id))
            db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (remote, attempt_id))
            db.execute("UPDATE workflow_artifacts SET checkout_root=? WHERE run_id=? AND kind='input'",
                       (str(logical_root), run_id))
        accepted = False

        def cleanup(method, **fields):
            self.assertEqual((method, fields), ("cleanup_workspace", {"allocationId": allocation_id, "ledgerId": ledger_id}))
            with storage.locked(board.store), board.store.db.write() as db:
                self.assertEqual(db.execute("SELECT state FROM workspace_cleanup_plans WHERE run_id=?",
                                            (run_id,)).fetchone()[0], "applying")
            return {"accepted": accepted, "cleaned": accepted}

        board.store.node_pool = SimpleNamespace(get=lambda node_id: SimpleNamespace(call=cleanup))
        with board.store.db.write() as db:
            db.execute("DELETE FROM attempt_shutdown_evidence WHERE attempt_id=?", (attempt_id,))
            for evidence, admitted in (("tombstoned", False), ("spawn-not-started", True)):
                db.execute("INSERT OR REPLACE INTO attempt_shutdown_evidence VALUES (?,'execution-node',?,?)",
                           (attempt_id, json.dumps({"execution": evidence}), now))
                owners = reclamation._remote_workspaces(db, run_id)
                scope = macro_task_deletion._collect(db, run["macroTaskId"], board.directory)
                self.assertTrue(owners and scope.manifests)
                self.assertEqual(bool(owners[0]["admitted_on_node"]), admitted)
                self.assertEqual(any(row["admitted_on_node"] for row in scope.manifests), admitted)
                self.assertEqual(attempt_id in scope.never_dispatched, not admitted)
        with patch.object(board.store.workflow, "_reclaim_checkout", side_effect=AssertionError("used local checkout")):
            pending = reclamation._reclaim_workspace(board.store, run_id)
            self.assertEqual(pending["reasons"], ["NODE_WORKSPACE_CLEANUP_PENDING"])
            accepted = True
            settled = reclamation._reclaim_workspace(board.store, run_id)
        self.assertTrue(settled["removed"])
        self.assertEqual(settled["planId"], pending["planId"])
        with board.store.db.read() as db:
            scope = macro_task_deletion._collect(db, run["macroTaskId"], board.directory)
        with patch.object(board.store.node_pool, "get", side_effect=AssertionError("already reclaimed")):
            self.assertEqual(macro_task_deletion._delete_remote_workspaces(board.store, scope), [])

        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT state FROM workspace_cleanup_plans WHERE plan_id=?",
                                        (settled["planId"],)).fetchone()[0], "applied")

    def test_native_session_reused_by_other_run_refuses_deletion(self):
        board = self.board()
        owner = self.closed(board, "native-shared-owner", macro_task="Native shared owner")
        other = self.closed(board, "native-shared-other", macro_task="Native shared neighbor",
                            project="native-shared-other")
        session_id = "22222222-2222-4222-8222-222222222222"
        now = board.store.now()
        with board.store.db.write() as db:
            for run, mode, index in ((owner, "initial", 1), (other, "native-session", 2)):
                attempt_id = f"native-shared-attempt-{index}"
                receipt = {"result": {"nativeSession": {"harness": "codex", "sessionId": session_id,
                               "captured": True, "storageOwner": "harness-user-store", "resumeMode": mode},
                            "nativeCheckpoint": {"version": 1, "sessionId": session_id,
                               "taskId": run["runId"], "attemptId": attempt_id}}}
                db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                           "adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at)"
                           " VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?,?,?)",
                           (attempt_id, run["runId"], 1, "fixture", "finished", "codex", 1,
                            json.dumps(receipt), 'archived-report-v1', now, now))
        error = self.assert_code("MACRO_TASK_STORAGE_IN_USE", macro_task_deletion.preview,
                                 board.store, owner["macroTaskId"])
        self.assertIn({"objectKind": "native-session", "holderRunIds": [other["runId"]]},
                      error.details["objects"])
        self.assert_code("MACRO_TASK_STORAGE_IN_USE", macro_task_deletion.delete,
                         board.store, owner["macroTaskId"], 1)
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM macro_task_deletions").fetchone()[0], 0)

    def test_remaining_owned_fk_rows_are_removed_and_quota_cooling_is_retained(self):
        board = self.board()
        run = self.closed(board, "owned-facts", macro_task="Owned facts")
        other = self.closed(board, "other-facts", macro_task="Other facts", project="other-facts")
        uncited = self.closed(board, "uncited-facts", macro_task="Uncited facts", project="uncited-facts")
        now = board.store.now()
        with board.store.db.write() as db:
            db.execute("INSERT INTO workflow_scope_versions(run_id,scope_version,actor_role,actor_id,"
                       "write_scope_json,stopped_evidence_json,created_at) VALUES(?,?,?,?,?,?,?)",
                       (run["runId"], 900, "host", "fixture", "{}", "{}", now))
            db.execute("INSERT INTO workflow_workspace_conflicts(conflict_id,run_id,attempt_id,"
                       "observed_fingerprint,evidence_json,state,"
                       "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                       ("owned-conflict", run["runId"], "old-attempt", "fingerprint",
                        '{"manifestSha256":"manifest","blockingPaths":[]}', "abandoned", now, now))
            db.execute("INSERT INTO workflow_artifacts(artifact_id,run_id,kind,content_form,manifest_json,"
                       "shared_refs_sha256,created_at)"
                       " VALUES(?,?,?,'sealed-inline-v1',?,?,?)",
                       ("owned-workflow-artifact", run["runId"], "shared-refs", "{}", "owned-hash", now))
            db.execute("INSERT INTO workflow_integrations(integration_id,run_id,artifact_id,"
                       "strategy,binding_sha256,verification_json,actor_role,actor_id,created_at)"
                       " VALUES(?,?,?,?,?,?,?,?,?)",
                       ("owned-integration", run["runId"], "owned-workflow-artifact",
                        "not-required", "owned-binding", "{}", "host", "fixture", now))
            db.execute("INSERT INTO workflow_suggestions(suggestion_id,run_id,body,created_at)"
                       " VALUES(?,?,?,?)", ("owned-suggestion", run["runId"], "private", now))
            db.execute("INSERT INTO workspace_reservations(reservation_id,workspace_id,checkout_root,"
                       "access,holder_task_id,manifest_sha256,state,created_at)"
                       " VALUES(?,?,?,?,?,?,?,?)",
                       ("owned-reservation", "owned-workspace", "private", "read", run["runId"],
                        "fixture", "released", now))
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                       "adapter,shutdown_confirmed,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,1,'fixture','finished','codex',1,?,?)",
                       ("owned-attempt", run["runId"], now, now))
            db.execute("INSERT INTO agent_credentials(credential_id,run_id,attempt_id,token_verifier,state)"
                       " VALUES(?,?,?,?,?)",
                       ("owned-credential", run["runId"], "owned-attempt", "private", "revoked"))
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at) VALUES(?,?,?)",
                       ("owned-decision", "completed", now))
            db.execute("INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,"
                       "updated_at) VALUES(?,?,?,?)",
                       ("owned-decision", "owned-decision-request", "hash", now))
            from hey_my_buddy.blackboard.routing import router_sequence
            router_sequence.freeze_request(db, "owned-decision", snapshot={"baseInput": {"task": "private"}}, now=now)
            db.execute("INSERT INTO workflow_routes(decision_id,run_id,state,exploration,created_at)"
                       " VALUES(?,?,?,?,?)",
                       ("owned-decision", run["runId"], "resolved", "counted", now))
            seed_model_service(db, 'codex', 'fixture', 'fixture')
            db.execute("INSERT INTO model_service_cooling SELECT node_id,harness,provider,model,2,?,?,?"
                       " FROM model_services WHERE harness='codex' AND provider='fixture' AND model='fixture'",
                       (now, now, now))
            db.execute("INSERT INTO maintenance_runs(maintenance_run_id,trigger_type,buddy_id,task_id,"
                       "state,started_at,finished_at) VALUES('maintenance','manual','fixture',?,'completed',?,?)",
                       (other["runId"], now, now))
            db.execute("INSERT INTO domain_nodes(node_id,name,definition,maintenance_run_id)"
                       " VALUES('domain','Domain','Retained expertise','maintenance')")
            from hey_my_buddy.blackboard.evaluation.models import ensure_model_service
            model_id = ensure_model_service(db, 'codex', 'fixture', 'fixture', now)
            db.execute("INSERT INTO kind_summaries(harness,model_id,effort,text,maintenance_run_id)"
                       " VALUES('codex',?,'high','Retained observations','maintenance')", (model_id,))
            for task, cited in ((run, 1), (other, 1), (uncited, 0)):
                db.execute("INSERT INTO micro_task_classifications VALUES(?, 'domain','review','maintenance')",
                           (task["runId"],))
                db.execute("INSERT INTO kind_summary_evidence VALUES('codex',?,'high',?,?)",
                           (model_id, task["runId"], cited))
            db.execute("INSERT INTO routing_judgments VALUES('owned-decision','domain','review')")
            db.execute("INSERT INTO evaluation_decisions(decision_id,status,created_at)"
                       " VALUES('retained-decision','completed',?)", (now,))
            db.execute("INSERT INTO routing_judgments VALUES('retained-decision',NULL,'research')")
            db.execute("INSERT INTO commands(command_id,task_id,kind,request_hash,response_json,subject)"
                       " VALUES(?,?,?,?,?,?)",
                       ("owned-content-command", run["runId"], "workflow.fixture", "hash",
                        json.dumps({"runId": run["runId"], "private": "content"}), "host-1"))
            db.execute("INSERT INTO commands(command_id,kind,request_hash,response_json,subject)"
                       " VALUES(?,?,?,?,?)", ("owned-stop-command", "macro_task.end", "hash",
                       json.dumps({"macroTaskId": run["macroTaskId"], "private": "content"}), "host-1"))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertGreater(db.execute("SELECT COUNT(*) FROM workflow_cancellations WHERE run_id=?",
                                                (run["runId"],)).fetchone()[0], 0)
        with self.without_physical_io()[0]:
            result = macro_task_deletion.delete(board.store, run["macroTaskId"], 1)
        self.assertEqual(result["state"], "deleted")
        with board.store.db.read() as db:
            for table, column, value in (
                ("workflow_scope_versions", "run_id", run["runId"]),
                ("workflow_workspace_conflicts", "conflict_id", "owned-conflict"),
                ("workflow_artifacts", "artifact_id", "owned-workflow-artifact"),
                ("workflow_integrations", "integration_id", "owned-integration"),
                ("workflow_suggestions", "suggestion_id", "owned-suggestion"),
                ("workspace_reservations", "reservation_id", "owned-reservation"),
                ("agent_credentials", "credential_id", "owned-credential"),
                ("workflow_cancellations", "run_id", run["runId"]),
                ("workflow_routes", "decision_id", "owned-decision"),
                ("decision_requests", "decision_id", "owned-decision"),
                ("evaluation_decisions", "decision_id", "owned-decision"),
                ("micro_task_classifications", "run_id", run["runId"]),
                ("kind_summary_evidence", "run_id", run["runId"]),
                ("routing_judgments", "decision_id", "owned-decision"),
            ):
                with self.subTest(table=table):
                    self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (value,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM commands WHERE command_id='owned-content-command'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM commands WHERE command_id='owned-stop-command'").fetchone())
            self.assertEqual({row[0] for row in db.execute("SELECT run_id FROM micro_task_classifications")},
                             {other["runId"], uncited["runId"]})
            self.assertEqual({tuple(row) for row in db.execute("SELECT run_id,cited FROM kind_summary_evidence")},
                             {(other["runId"], 1), (uncited["runId"], 0)})
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM routing_judgments")],
                             [("retained-decision", None, "research")])
            for table in ("domain_nodes", "maintenance_runs", "kind_summaries"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1, table)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            cooling = db.execute("SELECT consecutive_rejections,cooling_until,last_rejected_at"
                                 " FROM model_service_cooling"
                                 " WHERE harness='codex' AND provider='fixture' AND model='fixture'").fetchone()
            self.assertEqual(tuple(cooling), (2, now, now))
            self.assertIsNotNone(db.execute("SELECT 1 FROM workflow_runs WHERE run_id=?",
                                            (other["runId"],)).fetchone())
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


    def test_marker_obeys_allocation_lock_and_reports_applying_cleanup_as_busy(self):
        from hey_my_buddy import workspace
        board = self.board()
        run = self.closed(board, 'a' * 32, macro_task='Allocation admission')
        with board.store.db.read() as db:
            identifier = db.execute("SELECT workspace_id FROM workflow_artifacts"
                                    " WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1",
                                    (run['runId'],)).fetchone()[0]
        directory = board.directory / 'workspaces' / identifier
        with workspace._lock(directory):
            self.assert_code('WORKSPACE_BUSY',macro_task_deletion.delete,board.store,run['macroTaskId'],1)
            now = board.store.now()
            with board.store.db.write() as db:
                db.execute('INSERT INTO workspace_cleanup_plans(plan_id,run_id,workspace_id,path,kind,'
                           'state,evidence_json,retention_json,created_at)'
                           ' VALUES(?,?,?,?,?,?,?,?,?)',
                           ('held-plan',run['runId'],'ws-'+'a'*32,str(directory/'checkout'),'worktree',
                            'applying','{}','{}',now))
            self.assert_code('MACRO_TASK_BUSY',macro_task_deletion.delete,board.store,run['macroTaskId'],1)
        with board.store.db.read() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM macro_task_deletions').fetchone()[0],0)

    def test_lead_owned_run_is_not_a_standalone_deletion_root(self):
        board = self.board()
        lead = self.submit(board,request_id='lead-root')
        self.finish_turn(board,self.claim(board,run_id=lead['runId']))
        owned = self.closed(board,'owned-root')
        with board.store.db.write() as db:
            turn = db.execute('SELECT turn_id FROM workflow_turns WHERE run_id=?',(lead['runId'],)).fetchone()
            db.execute('INSERT INTO workflow_lead_tasks(owned_run_id,lead_run_id,lead_turn_id,created_at) VALUES(?,?,?,?)',
                       (owned['runId'],lead['runId'],turn['turn_id'],board.store.now()))
            db.execute("UPDATE workflow_runs SET state='waiting-owned' WHERE run_id=?",(lead['runId'],))
        target = 'run:' + owned['runId']
        self.assert_code('NOT_FOUND',macro_task_deletion.preview,board.store,target)
        self.assert_code('NOT_FOUND',macro_task_deletion.delete,board.store,target,1)
        with board.store.db.read() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM macro_task_deletions').fetchone()[0],0)

    def test_shared_native_turn_without_result_receipt_retains_session(self):
        zcode = replace(HARNESS_DECLARATIONS['zcode'], session_storage_owner='harness-user-store')
        self.enterContext(patch.dict(HARNESS_DECLARATIONS, zcode=zcode))
        board = self.board()
        owner = self.closed(board,'turn-native-owner',macro_task='Native owner')
        other = self.closed(board,'turn-native-holder',macro_task='Native holder',project='other-native')
        session_id = '33333333-3333-4333-8333-333333333333'
        now = board.store.now()
        receipt = {'result':{'nativeSession':{'harness':'codex','sessionId':session_id,'captured':True,
                     'storageOwner':'harness-user-store','resumeMode':'initial'},
                    'nativeCheckpoint':{'version':1,'sessionId':session_id,'taskId':owner['runId'],
                                        'attemptId':'created-session'}}}
        with board.store.db.write() as db:
            for run,attempt_id,harness,result in ((owner,'created-session','codex',json.dumps(receipt)),
                                                 (other,'interrupted-resume','zcode',None)):
                db.execute('INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,'
                           'adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?,?,?,?)',
                           (attempt_id,run['runId'],1,'fixture','finished',harness,1,result,
                            'archived-report-v1' if result is not None else None,now,now))
            original = db.execute("SELECT workspace_id,input_manifest_sha256 FROM workflow_artifacts"
                                  " WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1", (other['runId'],)).fetchone()
            db.execute('INSERT INTO workflow_turns(turn_id,run_id,attempt_id,turn_index,resume_mode,previous_session_id,'
                       'input_json,workspace_id,workspace_manifest_sha256,access,expected_seconds,state,created_at,updated_at)'
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ('interrupted-native-turn',other['runId'],'interrupted-resume',1,'native-session',session_id,
                        '{"version":4}',original['workspace_id'],original['input_manifest_sha256'],
                        'write',60,'interrupted',now,now))
        self.assertEqual(macro_task_deletion.preview(board.store,owner['macroTaskId'])['blockerTotal'],0)
        with board.store.db.write() as db:
            db.execute("UPDATE attempts SET adapter='codex' WHERE attempt_id='interrupted-resume'")
        error = self.assert_code('MACRO_TASK_STORAGE_IN_USE',macro_task_deletion.preview,board.store,owner['macroTaskId'])
        self.assertIn({'objectKind':'native-session','holderRunIds':[other['runId']]},error.details['objects'])
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_turns SET previous_session_id='different-session' WHERE turn_id='interrupted-native-turn'")
        self.assertEqual(macro_task_deletion.preview(board.store,owner['macroTaskId'])['blockerTotal'],0)
