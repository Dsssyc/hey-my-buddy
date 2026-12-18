"""Creation receipts are the only authority for selecting user-store sessions."""
from contextlib import contextmanager
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hey_my_buddy.blackboard.tasks.worker_sessions import deletable_sessions, handle, session_references
from hey_my_buddy.protocol.harness_declarations import HARNESS_DECLARATIONS


class WorkerDeletionInventoryTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("CREATE TABLE attempts (attempt_id TEXT, task_id TEXT, node_id TEXT, adapter TEXT, "
                                "execution_state TEXT, shutdown_confirmed INTEGER, result_json TEXT, result_form TEXT)")
        self.connection.execute("CREATE TABLE workflow_turns (attempt_id TEXT, run_id TEXT, "
                                "resume_mode TEXT, previous_session_id TEXT)")
        self.store = SimpleNamespace(db=self)

    @contextmanager
    def read(self):
        yield self.connection

    def add(self, task="selected", attempt="a1", session="owned", *, owner="harness-user-store",
            mode="initial", state="finished", stopped=1, checkpoint=True, completed=False,
            captured=True, adapter="codex", native_harness=None, binding_task=None, binding_attempt=None,
            result_form="current-report-v2", node_id="local-id"):
        result = {"nativeSession": {"harness": native_harness or adapter, "sessionId": session, "captured": captured,
                                   "storageOwner": owner, "resumeMode": mode}}
        if checkpoint:
            result["nativeCheckpoint"] = {"version": 1, "sessionId": session,
                                          "taskId": binding_task or task, "attemptId": binding_attempt or attempt}
        if completed:
            result["turn"] = {"taskId": binding_task or task, "attemptId": binding_attempt or attempt,
                              "sessionId": session, "resumeMode": mode, "provenance": {
                                  "harness": "codex", "nativeThreadId": session, "nativeTurnStarted": True,
                                  "nativeTurnCompleted": True, "turnEnd": "completed"}}
        self.connection.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?)",
                                (attempt, task, node_id, adapter, state, stopped, json.dumps({"result": result}), result_form))

    def test_filters_task_set_and_storage_owner_without_changing_listing(self):
        self.add()
        self.add(task="second", attempt="a2", session="second-owned")
        self.add(task="unselected", attempt="a3", session="unselected-owned")
        self.add(attempt="a4", session="private", owner="hey-my-buddy-micro-task")
        selected = deletable_sessions(self.store, {"selected", "second"})
        self.assertEqual([row["sessionId"] for row in selected], ["owned", "second-owned"])
        self.assertEqual({row["taskId"] for row in selected}, {"selected", "second"})
        self.assertTrue(all(row["storageOwner"] == "harness-user-store" for row in selected))
        listing = handle(self.store, {})
        self.assertEqual(listing["count"], 4)
        self.assertEqual(listing["harnesses"], ["antigravity", "codex"])
        self.assertEqual(set(listing), {"harnesses", "sessions", "count"})
        self.assertEqual(deletable_sessions(self.store, set()), [])

    def test_resumed_sessions_require_creation_receipt_and_merge_attempts(self):
        self.add(attempt="a2", mode="native-session")
        self.add(attempt="a3", session="foreign-resume", mode="native-session")
        self.add(task="other", attempt="a4", session="foreign-resume")
        self.assertEqual(deletable_sessions(self.store, {"selected"}), [])
        self.add(attempt="a1")
        self.add(attempt="a5", session="recreated", mode="reconstructed-new-session")
        selected = deletable_sessions(self.store, {"selected"})
        self.assertEqual([row["sessionId"] for row in selected], ["owned", "recreated"])
        self.assertEqual(selected[0]["attemptIds"], ["a1", "a2"])

    def test_unproven_or_unstopped_receipts_are_excluded(self):
        cases = [{"state": "executing"}, {"stopped": 0}, {"checkpoint": False},
                 {"captured": False}, {"binding_task": "foreign"}, {"binding_attempt": "foreign"},
                 {"mode": "unknown"}, {"owner": "unknown"}, {"adapter": "dsh"},
                 {"native_harness": "dsh"}, {"session": ""}]
        for index, changes in enumerate(cases):
            self.add(attempt=f"a{index}", **changes)
        self.assertEqual(deletable_sessions(self.store, {"selected"}), [])

    def test_completed_turn_binding_is_shared_with_history_listing(self):
        self.add(checkpoint=False, completed=True, result_form="archived-report-v1")
        self.add(attempt="bad", session="unbound", checkpoint=False, completed=True, binding_task="foreign",
                 result_form="archived-report-v1")
        self.add(attempt="bad-checkpoint", session="unbound-checkpoint", completed=True, result_form="archived-report-v1")
        self.connection.execute("UPDATE attempts SET result_json=json_set(result_json, "
                                "'$.result.nativeCheckpoint.attemptId', 'foreign') WHERE attempt_id='bad-checkpoint'")
        self.add(attempt="current", session="current-without-checkpoint", checkpoint=False, completed=True)
        self.assertEqual(deletable_sessions(self.store, {"selected"}), handle(self.store, {})["sessions"])
        self.assertEqual([row["sessionId"] for row in deletable_sessions(self.store, {"selected"})], ["owned"])

    def test_session_creation_and_references_keep_harness_namespaces_separate(self):
        zcode = replace(HARNESS_DECLARATIONS['zcode'], session_storage_owner='harness-user-store')
        self.enterContext(patch.dict(HARNESS_DECLARATIONS, zcode=zcode))
        self.add(attempt='codex-created')
        self.add(attempt='zcode-created', adapter='zcode')
        self.add(attempt='zcode-continuation', adapter='zcode', mode='native-session')
        self.add(attempt='codex-only', session='codex-only')
        self.add(attempt='zcode-reused', adapter='zcode', session='codex-only', mode='native-session')
        self.add(attempt='zcode-mismatched', adapter='zcode', native_harness='codex', session='mismatched')
        self.add(attempt='zcode-no-checkpoint', adapter='zcode', session='unbound', checkpoint=False,
                 completed=True, result_form='archived-report-v1')

        deletable = {(row['harness'], row['sessionId']): row['attemptIds']
                     for row in deletable_sessions(self.store, {'selected'})}
        self.assertEqual(deletable, {('codex', 'owned'): ['codex-created'], ('codex', 'codex-only'): ['codex-only'],
                                     ('zcode', 'owned'): ['zcode-continuation', 'zcode-created']})
        self.assertEqual(handle(self.store, {})['harnesses'], ['antigravity', 'codex', 'zcode'])
        references = session_references(self.connection, {('local-id', 'codex', 'owned'), ('local-id', 'zcode', 'codex-only')})
        self.assertEqual({row['attemptId'] for row in references}, {'codex-created', 'zcode-reused'})

    def test_the_real_antigravity_declaration_keeps_its_user_store_sessions_in_their_own_namespace(self):
        # No patched declaration: `antigravity` itself stores sessions in the user's own store.
        self.assertEqual(HARNESS_DECLARATIONS['antigravity'].session_storage_owner, 'harness-user-store')
        self.add(attempt='antigravity-created', adapter='antigravity', session='agy-owned')
        self.add(attempt='antigravity-continuation', adapter='antigravity', session='agy-owned', mode='native-session')
        self.add(attempt='antigravity-resumes-codex', adapter='antigravity', session='owned', mode='native-session')
        self.add(attempt='antigravity-mismatched', adapter='antigravity', native_harness='codex', session='mismatched')
        self.add(attempt='antigravity-no-checkpoint', adapter='antigravity', session='unbound', checkpoint=False)
        deletable = {(row['harness'], row['sessionId']): row['attemptIds']
                     for row in deletable_sessions(self.store, {'selected'})}
        self.assertEqual(deletable, {('antigravity', 'agy-owned'): ['antigravity-continuation', 'antigravity-created']})
        self.assertEqual(handle(self.store, {})['harnesses'], ['antigravity', 'codex'])
        references = session_references(self.connection, {('local-id', 'antigravity', 'agy-owned')})
        self.assertEqual({row['attemptId'] for row in references}, {'antigravity-created', 'antigravity-continuation'})

    def test_session_reference_and_creation_bind_to_execution_node(self):
        self.add(task="local-creator", attempt="local", session="shared")
        self.add(task="remote-creator", attempt="remote", session="shared", node_id="remote-id")
        self.add(task="local-creator", attempt="remote-reused", session="shared",
                 node_id="remote-id", mode="native-session")
        self.connection.execute(
            "INSERT INTO attempts VALUES ('remote-pending','remote-resumed','remote-id','codex','starting',0,NULL,NULL)")
        self.connection.execute("INSERT INTO workflow_turns VALUES ('remote-pending','remote-resumed','native-session','shared')")
        self.assertEqual([row['attemptIds'] for row in deletable_sessions(self.store, {'local-creator'})], [['local']])
        self.assertEqual({row['taskId'] for row in session_references(
            self.connection, {('local-id', 'codex', 'shared')})}, {'local-creator'})
        self.assertEqual({row['taskId'] for row in session_references(
            self.connection, {('remote-id', 'codex', 'shared')})}, {'remote-creator', 'remote-resumed', 'local-creator'})
