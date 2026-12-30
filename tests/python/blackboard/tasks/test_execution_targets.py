"""Two execution nodes exercising the service and its persisted routing bounds."""
from datetime import datetime, timedelta
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from c_two.error import ResourceNotFound

from blackboard.tasks.test_workflow import BUDDY, WorkflowTestCase
from support import FIXTURE_NODE_ID, settle_fixture_receipt
from hey_my_buddy.blackboard.catalog import catalog_store
from hey_my_buddy.blackboard.evaluation.models import current_model
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.blackboard.service import portable_dispatch
from hey_my_buddy.private_dirs import attempt_root, ensure_private_dir
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.protocol.node_client import NodeClient, NodeTarget, dispatch_input_path
from hey_my_buddy.protocol.workspace_manifest import turn_manifest
from hey_my_buddy.blackboard.store.db import board_id, execution_target
from hey_my_buddy.blackboard.tasks import reminders, storage
from hey_my_buddy.errors import BoardError

REMOTE = "00000000-0000-4000-8000-000000000045"
LEDGER = "00000000-0000-4000-8000-000000000089"
NAME = "local / dsh / deepseek-official / deepseek-flash / off"


class ExecutionTargetTests(WorkflowTestCase):
    def setUp(self):
        super().setUp()
        self.board_ = self.board()
        self.store = self.board_.store
        now = self.store.now()
        with self.store.db.write() as db:
            db.execute("INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)"
                       " VALUES(?,'remote','win32','AMD64',?,?)", (REMOTE, now, now))
            db.execute("INSERT INTO harness_health(node_id,harness,status) VALUES(?,'dsh','ready')", (REMOTE,))
        self.reading = {
            "source": "synthetic", "harnessVersion": None, "discoveredAt": None, "warnings": [],
            "discoveries": [{"harness": "dsh", "status": "complete", "accountStatus": "confirmed",
                             "reason": None, "content": None}],
            "providers": [{"harness": "dsh", "provider": "deepseek-official", "displayName": "Fixture",
                           "models": [{"id": BUDDY["model"], "efforts": ["off", "high"], "available": True,
                                       "unavailableReason": None, "unavailableContent": None, "description": "",
                                       "contextWindow": None, "inputModalities": ["text"]}]}],
        }
        remote_handle = SimpleNamespace(
            set_local_buddy_enabled=lambda changes: {"results": list(changes), "catalogDigest": "0" * 64}
        )
        self.board_.service.nodes = SimpleNamespace(
            local=SimpleNamespace(node_id=FIXTURE_NODE_ID),
            active_ids=lambda: (FIXTURE_NODE_ID, REMOTE),
            get=lambda node_id: remote_handle if node_id == REMOTE else None,
        )
        self.ids = {
            node: [row["buddyId"] for row in self.board_.evaluation.record_catalog(self.reading, node_id=node)["buddies"]]
            for node in (FIXTURE_NODE_ID, REMOTE)
        }
        self.publish("enabled", buddySettings=[
            {"buddyId": buddy, "enabled": True}
            for buddy in [self.ids[FIXTURE_NODE_ID][0], *self.ids[REMOTE]]
        ])

    def publish(self, key, **params):
        return self.board_.console_call("user_policy_publish", {"commandId": key, **params})

    def params(self, **changes):
        target = changes.get("executionTarget", "local")
        remote = target in (REMOTE, "remote")
        cwd = str(self.workdir("execution-target"))
        return {"cwd": cwd, "title": "Target routing", "task": "Inspect",
                "macroTaskId": "standalone", "checkout": "scratch" if remote else "none", "access": "read", "expectedSeconds": 1,
                "buddy": "route", **changes}

    def submit_target(self, **changes):
        return self.board_.call("workflow_submit", self.params(**changes))

    def test_local_ignores_remote_pin_and_remote_target_honors_it(self):
        self.publish("pin", preferenceChanges=[{"buddyId": self.ids[REMOTE][1], "mode": "pin"}])
        local = self.submit_target()
        remote = self.submit_target(title="Remote", executionTarget=REMOTE)
        self.assertEqual(local["buddy"]["nodeId"], FIXTURE_NODE_ID)
        self.assertEqual(local["buddy"]["effort"], "off")
        self.assertEqual(remote["buddy"]["nodeId"], REMOTE)
        self.assertEqual(remote["buddy"]["effort"], "high")
        self.assertEqual(remote["executionTarget"], {"nodeId": REMOTE, "alias": "remote", "isLocal": False})
        claim = self.board_.service.admit_execution(task_id=remote["runId"])["claim"]
        self.assertEqual(claim["attempt"]["nodeId"], REMOTE)
        self.assertNotIn("agentCredential", claim)
        with self.store.db.read() as db:
            dispatch = self.store.attempt_dispatch(db, claim["attempt"]["attemptId"])
            self.assertEqual(dispatch["dispatch_state"], "preparing-input")
            self.assertIsNone(dispatch["request_sha256"])
            self.assertIsNone(dispatch["input_ref_json"])

    def test_explicit_buddy_rejects_cross_node_and_four_part_names(self):
        for name in ("remote / " + NAME.removeprefix("local / "), NAME.removeprefix("local / ")):
            with self.subTest(name=name), self.assertRaises(BoardError) as caught:
                self.submit_target(buddy=name)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_unified_stop_fences_local_and_remote_admission(self):
        remote = self.submit_target(title="Remote to validate", executionTarget=REMOTE,
                                    buddy="remote / " + NAME.removeprefix("local / "))
        local = self.submit_target(title="Local to validate", buddy=NAME)
        self.board_.service.control["stopping"] = True
        for run in (local, remote):
            self.assertEqual(self.board_.service.admit_execution(task_id=run["runId"]),
                             {"claim": None, "reason": "service-stopping"})

    def test_interrupted_unsent_attempts_settle_without_a_pinned_ledger(self):
        with self.store.db.read() as db:
            binding = {"boardId": board_id(db), "nodeId": REMOTE}
        client = Mock()
        client.call.side_effect = ResourceNotFound("Node is offline")
        node = SimpleNamespace(node_id=REMOTE, is_local=False, binding=binding, client=client)
        scheduler = ExecutionScheduler(self.board_.service, node, live_registry=None)
        for state in ("preparing-input", "pending-unstarted"):
            with self.subTest(state=state):
                run = self.submit_target(executionTarget=REMOTE, title=state,
                                         buddy="remote / " + NAME.removeprefix("local / "))
                self.board_.service.admit_execution(task_id=run["runId"])
                row, = self.store.dispatch_snapshots(REMOTE)
                if state == "pending-unstarted":
                    scheduler._prepare(row, scheduler._binding(row))
                    row, = self.store.dispatch_snapshots(REMOTE)
                self.assertEqual((row["dispatch_state"], row["ledger_id"]), (state, None))
                self.assert_remote_interrupt(scheduler, row)
        client.call.assert_not_called()
        client.dispatch_attempt.assert_not_called()

    def ready_remote_dispatch(self):
        with self.store.db.read() as db:
            identity = board_id(db)
        self.store.bind_node_ledger(REMOTE, LEDGER)
        client = NodeClient(identity, {REMOTE: NodeTarget("test-token", Mock())})
        self.addCleanup(client.close)
        node = SimpleNamespace(board_id=identity, node_id=REMOTE, is_local=False,
                               binding={"boardId": identity, "nodeId": REMOTE}, client=client)
        scheduler = ExecutionScheduler(self.board_.service, node, live_registry=None)
        scheduler._next_node_info = float("inf")
        run = self.submit_target(executionTarget=REMOTE, buddy="remote / " + NAME.removeprefix("local / "))
        self.board_.service.admit_execution(task_id=run["runId"])
        row, = self.store.dispatch_snapshots(REMOTE)
        scheduler._prepare(row, scheduler._binding(row))
        pending, = self.store.dispatch_snapshots(REMOTE)
        self.assertEqual(pending["dispatch_state"], "pending-unstarted")
        return scheduler, pending

    def assert_remote_interrupt(self, scheduler, row, *, already_requested=False):
        path = dispatch_input_path(self.store.directory / "dispatch-inputs", scheduler._binding(row), portable=True)
        self.assertTrue(path.with_name("preparation.json").is_file())
        if row["dispatch_state"] == "pending-unstarted":
            self.assertTrue(path.is_file())
        if not already_requested:
            self.board_.call("workflow_interrupt", {"runId": row["task_id"]})
        scheduler._reconcile()
        self.assertFalse(path.parent.exists())
        self.assertEqual(self.board_.call("workflow_get", {"runId": row["task_id"]})["state"], "interrupted")
        with self.store.db.read() as db:
            settled = db.execute("SELECT execution_state,shutdown_confirmed,cleanup_pending FROM attempts"
                                 " WHERE attempt_id=?", (row["attempt_id"],)).fetchone()
            self.assertEqual(tuple(settled), ("finished", 1, 0))

    def test_pre_send_connection_failures_leave_remote_input_undispatched(self):
        scheduler, row = self.ready_remote_dispatch()
        target = scheduler.client.targets[REMOTE]
        with patch.object(target, "connection") as connection, patch.object(target, "unary") as unary:
            for error in (ResourceNotFound("Node is offline"),
                          BoardError("NODE_RECONNECT_BACKOFF", "Node is in backoff"),
                          BoardError("C4_UNAVAILABLE", "Relay is offline")):
                with self.subTest(error=error):
                    connection.side_effect = error
                    scheduler._reconcile()
                    pending, = self.store.dispatch_snapshots(REMOTE)
                    self.assertEqual((pending["dispatch_state"], pending["execution_state"], pending["current_call_id"]),
                                     ("pending-unstarted", "starting", None))
                    self.assertEqual(target.tracked, {})
            self.assert_remote_interrupt(scheduler, row)
            self.assertEqual(connection.call_count, 3)
            unary.assert_not_called()

    def test_interrupt_during_connection_wait_aborts_remote_send(self):
        scheduler, row = self.ready_remote_dispatch()
        target = scheduler.client.targets[REMOTE]

        def connect():
            self.board_.call("workflow_interrupt", {"runId": row["task_id"]})
            return object()

        with patch.object(target, "connection", side_effect=connect) as connection, patch.object(target, "unary") as unary:
            scheduler._reconcile()
            pending, = self.store.dispatch_snapshots(REMOTE)
            self.assertEqual((pending["dispatch_state"], pending["current_call_id"]), ("pending-unstarted", None))
            self.assertEqual(target.tracked, {})
            connection.side_effect = ResourceNotFound("Node went offline")
            self.assert_remote_interrupt(scheduler, row, already_requested=True)
            connection.assert_called_once()
            unary.assert_not_called()

    def test_lost_remote_reply_after_send_retains_uncertainty(self):
        scheduler, row = self.ready_remote_dispatch()
        target = scheduler.client.targets[REMOTE]

        def lose_reply(raw, method, fact, *, timeout, call_id, request):
            in_flight, = self.store.dispatch_snapshots(REMOTE)
            self.assertEqual((in_flight["dispatch_state"], in_flight["current_call_id"]), ("inflight-unknown", call_id))
            raise ResourceNotFound("Dispatch reply was lost")

        with patch.object(target, "connection", return_value=object()), patch.object(
                target, "unary", side_effect=lose_reply) as unary:
            scheduler._reconcile()
            unary.assert_called_once()
        in_flight, = self.store.dispatch_snapshots(REMOTE)
        self.assertEqual((in_flight["dispatch_state"], in_flight["execution_state"], in_flight["shutdown_confirmed"]),
                         ("inflight-unknown", "uncertain", 0))
        self.assertEqual(list(target.tracked.values()), [scheduler._binding(row)])

    def test_checkout_depends_on_resolved_node_and_cwd_is_local(self):
        self.publish("rename-local", nodeSettings=[{"nodeId": FIXTURE_NODE_ID, "alias": "main"}])
        for index, target in enumerate(("local", FIXTURE_NODE_ID, "MAIN")):
            with self.subTest(target=target):
                local = self.submit_target(executionTarget=target, title=f"Local {index}", checkout="none")
                self.assertTrue(local["executionTarget"]["isLocal"])
                for checkout in ("scratch", "macro"):
                    with self.assertRaises(BoardError) as invalid:
                        self.submit_target(executionTarget=target, checkout=checkout)
                    self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        remote = self.submit_target(executionTarget="remote", checkout="scratch")
        view = self.board_.call("workflow_get", {"runId": remote["runId"]})
        self.assertEqual(view["microTask"]["cwd"], str(self.workdir("execution-target").resolve()))
        for checkout in ("existing", "none", "macro"):
            with self.subTest(checkout=checkout), self.assertRaises(BoardError) as invalid:
                self.submit_target(executionTarget=REMOTE, checkout=checkout,
                                   **({"inputs": []} if checkout == "existing" else {}))
            self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(BoardError) as unavailable:
            self.submit_target(executionTarget=REMOTE, cwd=str(self.workdir() / "missing"))
        self.assertEqual(unavailable.exception.code, "WORKSPACE_UNAVAILABLE")

    def test_creation_key_rejects_a_different_checkout_before_and_inside_write(self):
        params = {"executionTarget": REMOTE, "buddy": "remote / " + NAME.removeprefix("local / ")}
        macro = self.board_.call("workflow_create", {"cwd": self.params()["cwd"],
                                                   "title": "Shared allocation", "goal": "Fixture"})["macroTaskId"]
        params["macroTaskId"] = macro
        self.submit_target(**params)
        with self.assertRaises(BoardError) as fast:
            self.submit_target(**params, checkout="macro")
        self.assertEqual(fast.exception.code, "CONFLICT")
        initial_submit = self.store.task_submit

        def race(packet, **fields):
            with patch.object(self.store, "task_submit", initial_submit):
                self.submit_target(**params, title="Concurrent")
            return initial_submit(packet, **fields)

        with patch.object(self.store, "task_submit", side_effect=race), self.assertRaises(BoardError) as slow:
            self.submit_target(**params, title="Concurrent", checkout="macro")
        self.assertEqual(slow.exception.code, "CONFLICT")
        self.assertEqual(slow.exception.details["checkout"], "scratch")

    def deliver_managed_turn(self, admission):
        claim = admission["claim"]
        attempt = claim["attempt"]
        attempt_id, generation = attempt["attemptId"], attempt["generation"]
        directory = ensure_private_dir(attempt_root(
            self.store.directory, attempt["adapter"], attempt["taskId"], attempt_id,
        ))
        receipt = {
            "version": 2, "taskId": attempt["taskId"], "attemptId": attempt_id,
            "generation": generation, "createdAt": self.store.now(),
            "report": {
                "status": "ok", "result": {"status": "ok", "turn": self.turn_record(admission)},
                "shutdownConfirmed": True, "terminationReason": "completed", "exitCode": 0,
            },
        }
        fsync_json(directory / RECEIPT, receipt, immutable=True)
        self.store.execution_result_reference({
            "attemptId": attempt_id, "generation": generation, "receipt": receipt_reference(directory),
            "nonce": self.store.db.execution_nonce(attempt_id, generation),
        })
        return settle_fixture_receipt(self.board_, attempt_id)

    def test_managed_portable_input_and_fixed_result_skip_git_and_cwd_claims(self):
        remote = "remote / " + NAME.removeprefix("local / ")
        run = self.submit_target(executionTarget=REMOTE, buddy=remote, access="write")
        cwd = self.params()["cwd"]
        # A claim from an existing physical execution cannot block a managed directory.
        local = self.submit_target(title="Physical work", buddy=NAME)
        other = self.claim(self.board_, run_id=local["runId"])["claim"]["attempt"]
        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (REMOTE, other["attemptId"]))
        claim = self.board_.service.admit_execution(task_id=run["runId"])
        attempt = claim["claim"]["attempt"]
        turn = claim["claim"]["turn"]["input"]
        self.assertEqual(turn["version"], 6)
        manifest = turn_manifest(self.store.directory, turn)
        self.assertEqual(set(manifest), {"kind", "workspaceId", "access", "integrator"})
        self.assertEqual(manifest["kind"], "scratch")
        with self.store.db.read() as db:
            binding = {"boardId": board_id(db), "nodeId": REMOTE, "taskId": run["runId"],
                       "attemptId": attempt["attemptId"], "generation": attempt["generation"]}
            self.assertIsNone(db.execute("SELECT 1 FROM resource_claims WHERE task_id=?", (run["runId"],)).fetchone())
        client = Mock()
        portable_dispatch.package(self.store, client, binding)
        client.call.assert_not_called()
        path = dispatch_input_path(self.store.directory / "dispatch-inputs", binding, portable=True)
        with tarfile.open(path) as archive:
            self.assertEqual(archive.getnames(), ["execution-input.json"])
            material = json.load(archive.extractfile("execution-input.json"))
        self.assertNotIn(cwd, json.dumps(material))
        self.assertNotIn("cwd", material["claim"]["task"])
        self.assertNotIn("cwd", material["claim"]["task"]["spec"])
        self.assertEqual(material["claim"]["turn"]["input"], turn)

        with patch.object(self.workspace, "seal", side_effect=AssertionError("Git sealing a fixed result")):
            self.deliver_managed_turn(claim)
        delivered = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(delivered["state"], "delivered")
        self.assertEqual([artifact["kind"] for artifact in delivered["artifacts"]], ["result"])
        self.assertTrue(delivered["unsealedChanges"])
        with self.store.db.read() as db:
            self.assertEqual(db.execute("SELECT state FROM workspace_reservations WHERE holder_task_id=?",
                                        (run["runId"],)).fetchone()[0], "held")
        self.accept_run(self.board_, delivered)
        with self.store.db.read() as db:
            self.assertIsNone(db.execute("SELECT workspace_id FROM workflow_runs WHERE run_id=?",
                                         (run["runId"],)).fetchone()[0])
            self.assertEqual(db.execute("SELECT state FROM workspace_reservations WHERE holder_task_id=?",
                                        (run["runId"],)).fetchone()[0], "released")
            self.assertEqual(db.execute("SELECT state FROM remote_managed_workspaces WHERE workspace_id=?",
                                        (manifest["workspaceId"],)).fetchone()[0], "clearing")

    def test_macro_readers_hold_allocation_through_delivery_and_conflicting_upgrades(self):
        macro = self.board_.call("workflow_create", {"cwd": self.params()["cwd"],
                                                   "title": "Shared project", "goal": "Fixture"})["macroTaskId"]
        params = {"macroTaskId": macro, "checkout": "macro", "executionTarget": REMOTE,
                  "buddy": "remote / " + NAME.removeprefix("local / ")}
        readers = [self.submit_target(**params, title=f"Reader {index}")["runId"] for index in range(2)]
        delivered = []
        for run_id in readers:
            self.deliver_managed_turn(self.board_.service.admit_execution(task_id=run_id))
            delivered.append(self.board_.call("workflow_get", {"runId": run_id}))
        workspace_id = delivered[0]["workspace"]["workspaceId"]
        self.assertEqual(delivered[1]["workspace"]["workspaceId"], workspace_id)
        with self.assertRaises(BoardError) as writer:
            self.submit_target(**params, title="Writer", access="full", accessNote="Use the whole directory")
        self.assertEqual(writer.exception.code, "PREPARATION_CONFLICT")

        def upgrade(view):
            try:
                self.continue_run(self.board_, view, access="write")
            except BoardError as error:
                return error.code
            return "accepted"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(upgrade, delivered)), ["PREPARATION_CONFLICT"] * 2)
        with self.store.db.read() as db:
            held = db.execute("SELECT access,state FROM workspace_reservations WHERE workspace_id=?",
                              (workspace_id,)).fetchall()
            self.assertEqual([tuple(row) for row in held], [("read", "held")] * 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM workflow_continuations WHERE run_id IN (?,?)",
                                        readers).fetchone()[0], 0)
        self.accept_run(self.board_, delivered[0])
        self.continue_run(self.board_, delivered[1], access="write")
        continued = self.claim(self.board_, run_id=readers[1])["claim"]["turn"]["input"]
        self.assertEqual(continued["executionWorkspace"]["workspaceId"], workspace_id)
        self.assertEqual(continued["executionWorkspace"]["access"], "write")
        with self.store.db.read() as db:
            facts = db.execute("SELECT workspace_facts_role,workspace_id FROM workflow_continuations WHERE run_id=?",
                               (readers[1],)).fetchone()
            self.assertEqual(tuple(facts), ("none", None))

    def test_offline_never_dispatched_managed_workspaces_retire_and_delete(self):
        board = self.board_
        macro = board.call('workflow_create', {'cwd': self.params()['cwd'], 'title': 'Offline', 'goal': 'Retire'})['macroTaskId']
        client = Mock()
        with self.store.db.read() as db:
            binding = {"boardId": board_id(db), "nodeId": REMOTE}
        node = SimpleNamespace(node_id=REMOTE, is_local=False, binding=binding, client=client)
        scheduler = ExecutionScheduler(board.service, node, live_registry=None)
        for checkout in ('scratch', 'macro'):
            run = self.submit_target(executionTarget=REMOTE, macroTaskId=macro, checkout=checkout,
                                     title=checkout, buddy='remote / ' + NAME.removeprefix('local / '))['runId']
            board.service.admit_execution(task_id=run)
            board.call('workflow_interrupt', {'runId': run})
            prepared, = self.store.dispatch_snapshots(REMOTE)
            scheduler._observe(prepared)
            board.call('workflow_cancel', {'runId': run, 'note': 'Cancelled before dispatch'})
        client.call.assert_not_called()
        client.dispatch_attempt.assert_not_called()
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM attempt_shutdown_evidence'
                                        " WHERE evidence_kind='board-input-not-dispatched'").fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT state FROM remote_managed_workspaces WHERE run_id IS NOT NULL').fetchone()[0],
                             'cleaned')
        offline = Mock(side_effect=BoardError('NODE_UNPAIRED', 'Node is offline'))
        self.store.node_pool = SimpleNamespace(get=offline)
        global_plan = board.call('storage_plan', {})
        remote, = [row for row in global_plan['candidates'] if row['category'] == 'remote-workspaces']
        self.assertEqual((remote['eligible'], remote['bytes'], remote['reasons']),
                         (False, None, ['retained-macro-workspace']))
        self.assertNotIn('path', remote)
        with self.assertRaises(BoardError) as invalid:
            board.call('storage_plan', {'nodeId': REMOTE})
        self.assertEqual(invalid.exception.code, 'INVALID_ARGUMENT')
        plan = board.call('storage_plan', {'macroTaskId': macro, 'nodeId': REMOTE})
        local_retirement, = plan['candidates']
        self.assertTrue(local_retirement['eligible'] and local_retirement['neverDispatched'])
        preview = board.console_call('macro_task_deletion_preview', {'macroTaskId': macro})
        self.assertEqual(preview['scope']['checkouts'], 1)
        result = board.console_call('macro_task_delete', {'macroTaskId': macro, 'microTaskCount': 2, 'confirm': True})
        self.assertEqual(result['state'], 'deleted', result)
        offline.assert_not_called()
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM remote_managed_workspaces').fetchone()[0], 0)
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_cancel_tombstones_retire_scratch_and_macro_without_remote_cleanup(self):
        board = self.board_
        macro = board.call("workflow_create", {"cwd": self.params()["cwd"], "title": "Tombstones",
                                               "goal": "Retire locally"})["macroTaskId"]
        with self.store.db.write() as db:
            db.execute("UPDATE execution_nodes SET ledger_id=? WHERE node_id=?", (LEDGER, REMOTE))
            binding = {"boardId": board_id(db), "nodeId": REMOTE}
        client = Mock()
        node = SimpleNamespace(node_id=REMOTE, is_local=False, binding=binding, client=client)
        scheduler = ExecutionScheduler(board.service, node, live_registry=None)
        scheduler._next_node_info = float("inf")
        for checkout, state in (("scratch", "pending-unstarted"), ("macro", "busy-backoff")):
            run = self.submit_target(executionTarget=REMOTE, macroTaskId=macro, checkout=checkout,
                                     title=checkout, buddy="remote / " + NAME.removeprefix("local / "))["runId"]
            admission = board.service.admit_execution(task_id=run)
            attempt_id = admission["claim"]["attempt"]["attemptId"]
            with self.store.db.write() as db:
                db.execute("UPDATE attempt_dispatches SET request_sha256=?,input_ref_json='{}',dispatch_state=?,"
                           " retry_after=? WHERE attempt_id=?",
                           ("1" * 64, state, self.store.now() if state == "busy-backoff" else None, attempt_id))
            board.call("workflow_interrupt", {"runId": run})
            if state == "busy-backoff":
                client.call.side_effect = ResourceNotFound("Node is offline before creating the tombstone")
                scheduler._reconcile()
                pending, = self.store.dispatch_snapshots(REMOTE)
                self.assertEqual((pending["dispatch_state"], pending["shutdown_confirmed"], pending["cleanup_pending"]),
                                 ("busy-backoff", 0, 1))
                self.assertEqual([call.args[0] for call in client.call.call_args_list], ["cancel_attempt"])
                client.call.reset_mock()
                client.call.side_effect = [
                    {"accepted": True, "ledgerId": LEDGER, "status": "tombstoned", "stopped": True,
                     "stopReason": "tombstoned"}, {"accepted": True},
                ]
            scheduler._reconcile()
            self.assertEqual(board.call("workflow_get", {"runId": run})["state"], "interrupted")
            if state == "pending-unstarted":
                client.call.assert_not_called()
            board.call("workflow_cancel", {"runId": run, "note": "Close the stopped attempt"})
        client.dispatch_attempt.assert_not_called()
        self.assertEqual([call.args[0] for call in client.call.call_args_list], ["cancel_attempt", "cleanup_archive"])
        with self.store.db.read() as db:
            self.assertEqual(db.execute("SELECT state FROM remote_managed_workspaces WHERE run_id IS NOT NULL")
                             .fetchone()[0], "cleaned")
        offline = Mock(side_effect=BoardError("NODE_UNPAIRED", "Node is offline"))
        self.store.node_pool = SimpleNamespace(get=offline)
        candidate, = board.call("storage_plan", {"macroTaskId": macro})["candidates"]
        self.assertTrue(candidate["neverDispatched"])
        result = board.console_call("macro_task_delete", {"macroTaskId": macro, "microTaskCount": 2, "confirm": True})
        self.assertEqual(result["state"], "deleted", result)
        offline.assert_not_called()

    def test_remote_clear_rechecks_fingerprint_and_replays_a_lost_confirmation(self):
        board = self.board_
        macro = board.call('workflow_create', {'cwd': self.params()['cwd'], 'title': 'Replay', 'goal': 'Clear'})['macroTaskId']
        run = self.submit_target(executionTarget=REMOTE, macroTaskId=macro, checkout='macro',
                                 buddy='remote / ' + NAME.removeprefix('local / '))['runId']
        self.deliver_managed_turn(board.service.admit_execution(task_id=run))
        view = board.call('workflow_get', {'runId': run})
        self.accept_run(board, view)
        identifier = view['workspace']['workspaceId']
        ledger = '00000000-0000-4000-8000-000000000089'
        with self.store.db.write() as db:
            db.execute('UPDATE execution_nodes SET ledger_id=? WHERE node_id=?', (ledger, REMOTE))
            db.execute('UPDATE remote_managed_workspaces SET node_ledger_id=? WHERE workspace_id=?', (ledger, identifier))
        fingerprint = '1' * 64
        retired = False
        busy = False
        calls = []

        def rpc(method, **fields):
            nonlocal retired
            with storage.locked(self.store), self.store.db.write():
                pass  # Both locks must be available during network work.
            if method == 'inspect_workspaces':
                self.assertEqual(fields, {'allocationIds': [identifier]})
                return {'workspaces': [{'allocationId': identifier, 'state': 'missing' if retired else 'present',
                                        'bytes': None if retired else 5, 'fingerprint': None if retired else fingerprint,
                                        'measuredAt': self.store.now(), 'missingAtPath': retired}]}
            self.assertEqual(method, 'cleanup_workspace')
            calls.append(fields)
            self.assertEqual((fields['allocationId'], fields['ledgerId']), (identifier, ledger))
            if fields['fingerprint'] != fingerprint:
                return {'accepted': False, 'cleaned': False}
            if busy:
                raise BoardError("WORKSPACE_BUSY", "Node rolled back its deletion fence")
            if not retired:
                retired = True
                raise TimeoutError('Lost confirmation after removal')
            return {'accepted': True, 'cleaned': True}

        self.store.node_pool = SimpleNamespace(get=lambda _: SimpleNamespace(call=rpc))
        first = board.call('storage_plan', {'macroTaskId': macro})
        fingerprint = '2' * 64
        stale = board.call('storage_apply', {'planId': first['planId'], 'commandId': 'stale', 'confirm': True})
        self.assertEqual(stale['skipped'][0]['reasons'], ['workspace-changed-replan'])
        self.assertFalse(retired)
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT state FROM remote_managed_workspaces WHERE workspace_id=?',
                                        (identifier,)).fetchone()[0], 'active')
        busy = True
        busy_plan = board.call('storage_plan', {'macroTaskId': macro})
        blocked = board.call('storage_apply', {'planId': busy_plan['planId'], 'commandId': 'busy', 'confirm': True})
        self.assertEqual(blocked['skipped'][0]['reasons'], ['WORKSPACE_BUSY'])
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT state FROM remote_managed_workspaces WHERE workspace_id=?',
                                        (identifier,)).fetchone()[0], 'active')
        busy = False
        next_run = self.submit_target(executionTarget=REMOTE, macroTaskId=macro, checkout='macro',
                                      title='Reuse after declining stale clear',
                                      buddy='remote / ' + NAME.removeprefix('local / '))['runId']
        self.deliver_managed_turn(board.service.admit_execution(task_id=next_run))
        next_view = board.call('workflow_get', {'runId': next_run})
        self.assertEqual(next_view['workspace']['workspaceId'], identifier)
        self.accept_run(board, next_view)
        fresh = board.call('storage_plan', {'macroTaskId': macro})
        params = {'planId': fresh['planId'], 'commandId': 'retry', 'confirm': True}
        with self.assertRaises(BoardError) as lost:
            board.call('storage_apply', params)
        self.assertEqual(lost.exception.code, 'STORAGE_INCOMPLETE')
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT state FROM remote_managed_workspaces WHERE workspace_id=?',
                                        (identifier,)).fetchone()[0], 'clearing')
        done = board.call('storage_apply', params)
        self.assertEqual(done['removedBytes'], 5)
        self.assertEqual(board.call('storage_apply', params), done)
        with self.store.db.read() as db:
            self.assertEqual(db.execute('SELECT state FROM remote_managed_workspaces WHERE workspace_id=?',
                                        (identifier,)).fetchone()[0], 'cleaned')
        self.assertEqual([call['fingerprint'] for call in calls], ['1' * 64, '2' * 64, '2' * 64, '2' * 64])
        self.assertEqual(board.call('workflow_get', {'runId': run})['finalArtifactId'], view['finalArtifactId'])
        self.assertEqual(board.call('workflow_get', {'runId': next_run})['finalArtifactId'], next_view['finalArtifactId'])

    def test_lead_macro_uses_parent_macro_and_local_project(self):
        macro = self.board_.call("workflow_create", {"cwd": self.params()["cwd"],
                                                   "title": "Lead project", "goal": "Delegate"})["macroTaskId"]
        lead = self.submit_target(buddy=NAME, macroTaskId=macro, title="Lead",
                                  access="full", accessNote="Delegate", delegationAuthority=True)
        claim = self.claim(self.board_, run_id=lead["runId"])["claim"]
        params = self.params(executionTarget=REMOTE, checkout="macro", title="Owned",
                             buddy="remote / " + NAME.removeprefix("local / "))
        del params["macroTaskId"]
        child = self.board_.call("workflow_submit", {**params, "credential": claim["agentCredential"]})
        view = self.board_.call("workflow_get", {"runId": child["runId"]})
        self.assertEqual(view["macroTaskId"], macro)
        self.assertEqual(view["leadOwnership"]["leadRunId"], lead["runId"])
        self.assertEqual(view["workspace"]["integrator"], {"role": "lead", "id": lead["runId"]})

    def test_alias_rename_updates_live_names_and_preserves_continuation_replay(self):
        run = self.submit_target(buddy=NAME)
        claim = self.claim(self.board_, run_id=run["runId"])
        self.finish_turn(self.board_, claim, seal=False)
        view = self.board_.call("workflow_get", {"runId": run["runId"]})
        args = {"runId": run["runId"], "artifactId": view["finalArtifactId"],
                "input": "Continue review", "note": "Keep the same buddy"}
        result = self.board_.call("workflow_continue", {**args, "buddy": NAME})
        self.publish("rename", nodeSettings=[{"nodeId": FIXTURE_NODE_ID, "alias": "mac-main"}],
                     buddySettings=[{"buddyId": self.ids[FIXTURE_NODE_ID][0], "alias": "Review"}])
        exact = self.board_.call("workflow_continue", {**args, "buddy": NAME})
        self.assertEqual(exact["continuationId"], result["continuationId"])
        replay = self.board_.call("workflow_continue", {**args, "buddy": "review"})
        self.assertTrue(replay["alreadyResponded"])
        self.assertEqual(replay["continuationId"], result["continuationId"])
        self.assertEqual(replay["executionTarget"], {"nodeId": FIXTURE_NODE_ID, "alias": "mac-main", "isLocal": True})
        later = self.submit_target(title="After rename", executionTarget="local")
        self.assertEqual(later["buddy"]["nodeAlias"], "mac-main")
        names = self.board_.call("workflow_get", {"buddies": True})["buddies"]
        self.assertIn(NAME.replace("local", "mac-main", 1) + " [Review]", [item["name"] for item in names])

    def test_native_session_reference_stays_on_the_original_node(self):
        run = self.submit_target(buddy=NAME)
        admitted = self.claim(self.board_, run_id=run["runId"])
        self.finish_turn(self.board_, admitted, seal=False)
        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (REMOTE, admitted["claim"]["attempt"]["attemptId"]))
        view = self.board_.call("workflow_get", {"runId": run["runId"]})
        self.continue_run(self.board_, view)
        resumed = self.claim(self.board_, run_id=run["runId"])["claim"]
        self.assertEqual(resumed["turn"]["input"]["resumeMode"], "reconstructed-new-session")
        self.assertIsNone(resumed["turn"]["input"]["previousSessionId"])

    def test_reserved_aliases_and_execution_targets(self):
        bad_aliases = [(REMOTE, "LoCaL"), (REMOTE, "ANY"), (REMOTE, REMOTE),
                       (FIXTURE_NODE_ID, "any"), (FIXTURE_NODE_ID, REMOTE), (REMOTE, "\ninvalid"),
                       (REMOTE, "split / alias"), (REMOTE, "alias [with brackets]"), (REMOTE, "x" * 65)]
        for index, (node_id, alias) in enumerate(bad_aliases):
            with self.subTest(alias=alias), self.assertRaises(BoardError) as caught:
                self.publish(f"invalid-{index}", nodeSettings=[{"nodeId": node_id, "alias": alias}])
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(BoardError) as collision:
            self.publish("alias-collision", nodeSettings=[{"nodeId": FIXTURE_NODE_ID, "alias": "ReMoTe"}])
        self.assertEqual(collision.exception.code, "ALIAS_CONFLICT")
        for target in ("ANY", None, "missing"):
            with self.subTest(target=target), self.assertRaises(BoardError) as caught:
                self.submit_target(executionTarget=target)
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_duplicate_submit_checks_the_target_at_both_boundaries(self):
        cwd = str(self.workdir("execution-target"))
        macro = self.board_.call("workflow_create", {"cwd": cwd, "title": "Duplicate target", "goal": "Fixture"})["macroTaskId"]
        first = self.submit_target(buddy=NAME, macroTaskId=macro)
        with self.assertRaises(BoardError) as fast:
            self.submit_target(executionTarget="remote", macroTaskId=macro)
        self.assertEqual(fast.exception.details["executionTarget"], first["executionTarget"])
        # Run the competing submission after the remote submission's early read
        # but before it enters task_submit's write transaction.
        initial_submit = self.store.task_submit

        def race(params, **fields):
            with patch.object(self.store, "task_submit", initial_submit):
                original = self.submit_target(title="Race", buddy=NAME, macroTaskId=macro)
            self.assertEqual(original["executionTarget"], first["executionTarget"])
            return initial_submit(params, **fields)

        with patch.object(self.store, "task_submit", side_effect=race), self.assertRaises(BoardError) as concurrent:
            self.submit_target(title="Race", executionTarget=REMOTE, macroTaskId=macro)
        self.assertEqual(concurrent.exception.code, "CONFLICT")
        self.assertEqual(concurrent.exception.details["executionTarget"], first["executionTarget"])

    def test_remote_existing_is_refused_before_checkout_preparation(self):
        with self.assertRaises(BoardError) as raised:
            self.submit_target(executionTarget=REMOTE, checkout="existing", inputs=[],
                               cwd=str(self.workdir("existing-remote")))
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(tuple(raised.exception.details["allowedCheckouts"]), ("worktree", "scratch", "macro"))

    def test_lead_router_maintenance_and_profile_stay_local(self):
        with self.assertRaisesRegex(BoardError, "local execution node"):
            self.submit_target(executionTarget="remote", delegationAuthority=True, access="full",
                               accessNote="Fixture", buddy="remote / " + NAME.removeprefix("local / "))
        remote = self.ids[REMOTE][0]
        for field, value in (("routerBuddyIds", [remote]), ("maintenanceBuddyId", remote), ("profileBuddyId", remote)):
            with self.subTest(field=field), self.assertRaises(BoardError):
                self.publish(field, configuration={field: value})

    def test_catalog_identity_and_full_name_search(self):
        local, remote = self.ids[FIXTURE_NODE_ID][0], self.ids[REMOTE][0]
        self.assertNotEqual(local, remote)
        with self.store.db.write() as db:
            db.execute("INSERT INTO buddy_infrastructure_failures(node_id,buddy_id,harness,provider,model,effort,count,last_at)"
                       " VALUES(?,?,?,?,?,?,1,?)", (REMOTE, remote, *BUDDY.values(), self.store.now()))
            db.execute("DELETE FROM buddies WHERE buddy_id=?", (remote,))
        rediscovered = self.board_.evaluation.record_catalog(self.reading, node_id=REMOTE)
        self.assertEqual(rediscovered["buddies"][0]["buddyId"], remote)
        found = catalog_store.buddies(self.board_.evaluation, {"query": NAME})["buddies"]
        self.assertEqual([item["buddyId"] for item in found], [local])

    def test_model_policy_follows_group_and_correspondence_follows_node(self):
        service = {key: BUDDY[key] for key in ("harness", "provider", "model")}
        with self.store.db.read() as db:
            original = current_model(db, *service.values(), node_id=FIXTURE_NODE_ID)
            self.assertEqual(current_model(db, *service.values(), node_id=REMOTE), original)
        self.publish("remote-model", modelServiceConcurrency=[{**service, "nodeId": REMOTE, "limit": 1}],
                     modelCorrespondenceChanges=[{**service, "nodeId": REMOTE,
                                                  "action": "generation", "displayName": "Remote model"}])
        remote = self.submit_target(executionTarget=REMOTE, buddy="remote / " + NAME.removeprefix("local / "))
        self.store.admit_execution("r" * 32, task_id=remote["runId"])
        with self.store.db.read() as db:
            self.assertEqual(current_model(db, *service.values(), node_id=FIXTURE_NODE_ID), original)
            self.assertNotEqual(current_model(db, *service.values(), node_id=REMOTE), original)
            keys = [(node, *service.values()) for node in (FIXTURE_NODE_ID, REMOTE)]
            capacity = {row["nodeId"]: (row["limit"], row["active"])
                        for row in self.store.model_capacity_rows(db, keys)}
        self.assertEqual(capacity, {FIXTURE_NODE_ID: (1, 1), REMOTE: (1, 1)})

    def test_pending_dispatches_exclude_native_silence(self):
        run = self.submit_target(buddy=NAME, expectedSeconds=900)
        claim = self.claim(self.board_, run_id=run["runId"])
        attempt_id = claim["claim"]["attempt"]["attemptId"]
        now = self.store.now()
        past = (datetime.fromisoformat(now) - timedelta(seconds=901)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET started_at=? WHERE attempt_id=?", (past, attempt_id))
            self.store.insert_attempt_dispatch(db, attempt_id, None, None)
            row = self.store.attempt_dispatch(db, attempt_id)
            self.assertEqual(row["dispatch_state"], "preparing-input")
            self.assertEqual(row["node_id"], FIXTURE_NODE_ID)
            self.assertEqual(execution_target(db, row["node_id"]), run["executionTarget"])
        self.assertIsNone(reminders.collect(self.store))
        with self.store.db.write() as db:
            db.execute(
                "UPDATE attempt_dispatches SET request_sha256=?,input_ref_json=?,dispatch_state='pending-unstarted'"
                " WHERE attempt_id=?",
                ("a" * 64, '{"location":"fixture"}', attempt_id),
            )
        self.assertIsNone(reminders.collect(self.store))
        with self.store.db.write() as db:
            self.store.update_attempt_dispatch(db, attempt_id, dispatch_state="busy-backoff", retry_after=now)
        self.assertIsNone(reminders.collect(self.store))
        with self.store.db.write() as db:
            self.store.update_attempt_dispatch(db, attempt_id, dispatch_state="accepted")
            self.assertEqual(self.store.attempt_dispatch(db, attempt_id)["request_sha256"], "a" * 64)
        reminders.collect(self.store)
        with self.store.db.read() as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT attempt_id,silence_started_at FROM attempt_reminders")], [(attempt_id, past)])

    def test_disconnected_remote_consumes_its_shared_quota_but_not_local_process_capacity(self):
        self.store.max_concurrent = 1
        service = {key: BUDDY[key] for key in ("harness", "provider", "model")}
        self.publish("shared-one", modelServiceConcurrency=[{**service, "nodeId": FIXTURE_NODE_ID, "limit": 1}])
        local = self.submit_target(title="Local shared", buddy=NAME)
        remote = self.submit_target(title="Remote shared", executionTarget=REMOTE,
                                    buddy="remote / " + NAME.removeprefix("local / "),
                                    cwd=str(self.workdir("remote-shared-project")))
        remote_claim = self.store.admit_execution("r" * 32, task_id=remote["runId"])["claim"]
        attempt_id = remote_claim["attempt"]["attemptId"]

        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET execution_state='uncertain',ownership='uncertain',connection_reason=?"
                       " WHERE attempt_id=?", ("execution-connection-unknown", attempt_id))
        blocked = self.store.admit_execution("l" * 32, task_id=local["runId"])
        self.assertIsNone(blocked["claim"])
        self.assertEqual(blocked["reason"], "model-capacity")
        self.assertEqual(self.store.capacity_report()["totalActive"], 0)

        independent = {**self.reading["providers"][0]["models"][0], "id": "independent-model"}
        reading = {**self.reading, "providers": [
            {**self.reading["providers"][0], "models": [*self.reading["providers"][0]["models"], independent]},
        ]}
        result = self.board_.evaluation.record_catalog(reading)
        other_buddy = next(item for item in result["buddies"] if item["model"] == independent["id"]
                           and item["effort"] == "off")
        self.publish("independent-enabled", buddySettings=[{"buddyId": other_buddy["buddyId"], "enabled": True}])
        other = self.submit_target(title="Independent local", buddy=NAME.replace(BUDDY["model"], independent["id"]),
                                   cwd=str(self.workdir("independent-local")))
        other_claim = self.board_.service.admit_execution("a" * 32, task_id=other["runId"])
        self.assertIsNotNone(other_claim["claim"])
        self.finish_turn(self.board_, other_claim, seal=False, nonce="a" * 32)

        group = self.board_.console_call("concurrency_group_create", {
            "requestId": "create-independent", "name": "Independent remote", "concurrencyLimit": 1,
        })["groupId"]
        self.board_.console_call("concurrency_group_assign", {
            "requestId": "split-remote", "groupId": group, "members": [{**service, "nodeId": REMOTE}],
        })
        self.assertIsNotNone(self.store.admit_execution("l" * 32, task_id=local["runId"])["claim"])
        with self.store.db.read() as db:
            per_node = {row["nodeId"]: (row["concurrencyGroupId"], row["active"])
                        for row in self.store.model_capacity_rows(db, [(node, *service.values())
                                                                     for node in (FIXTURE_NODE_ID, REMOTE)])}
        self.assertEqual(per_node[REMOTE], (group, 1))
        self.assertNotEqual(per_node[FIXTURE_NODE_ID][0], group)
        self.assertEqual(per_node[FIXTURE_NODE_ID][1], 1)

    def test_remote_cooling_excludes_local_routing_and_allows_explicit_continuation(self):
        from hey_my_buddy.blackboard.routing import cooling

        task = self.submit_target(title="Local during remote cooling", buddy=NAME)
        first = self.claim(self.board_, run_id=task["runId"])
        self.finish_turn(self.board_, first, seal=False)

        service = {key: BUDDY[key] for key in ("harness", "provider", "model")}
        self.board_.console_call("cooling_group_create", {
            "requestId": "share-local-remote-cooling", "name": "Shared subscription",
            "members": [service | {"nodeId": node_id} for node_id in (FIXTURE_NODE_ID, REMOTE)],
        })
        with self.store.db.write() as db:
            cooling.record_rejection(db, BUDDY["harness"], BUDDY["provider"], {},
                                     model=BUDDY["model"], node_id=REMOTE, now=self.store.now())
            cooldown = cooling.cooling(db, BUDDY | {"nodeId": REMOTE}, now=self.store.now())

        route = {"task": "Choose a local buddy", "expectedSeconds": 60}
        local_buddy = self.ids[FIXTURE_NODE_ID][0]
        held = self.store.decisions.request_select(route | {"requestId": "while-cooling"})
        decision = self.board_.call("selection_get", {"decisionId": held["decisionId"]})["decision"]
        self.assertEqual(decision["status"], "needs-host")
        self.assertEqual(decision["reason"], {"code": "all-candidates-cooling",
                                               "params": {"retryAt": cooldown["coolingUntil"]}})
        self.assertEqual([item["buddyId"] for item in decision["routingBasis"]["coolingBuddies"]], [local_buddy])

        self.continue_run(self.board_, task, buddy=NAME)
        resumed = self.board_.service.admit_execution(task_id=task["runId"])
        self.assertIsNotNone(resumed["claim"])
        self.assertEqual(resumed["claim"]["attempt"]["generation"], 2)

        self.assertTrue(self.board_.console_call("cooling_clear", {
            "requestId": "clear-remote-cooling", "groupId": cooldown["groupId"],
        })["cleared"])
        selected = self.store.decisions.request_select(route | {"requestId": "after-cooling"})["decision"]
        self.assertEqual(selected["status"], "completed")
        self.assertEqual(selected["selectedBuddy"]["buddyId"], local_buddy)

    def test_cooling_crosses_harnesses_and_nodes_without_sharing_concurrency(self):
        from blackboard.quota_support import seed_model_service
        from hey_my_buddy.blackboard.routing import cooling

        local = {key: BUDDY[key] for key in ("harness", "provider", "model")} | {"nodeId": FIXTURE_NODE_ID}
        remote = {"nodeId": REMOTE, "harness": "codex", "provider": "other-provider", "model": "different-model"}
        identity = (REMOTE, remote["harness"], remote["provider"], remote["model"])
        with self.store.db.write() as db:
            remote_concurrency = seed_model_service(db, *identity[1:], node_id=REMOTE, limit=1)
            cooling.record_rejection(db, remote["harness"], remote["provider"], {},
                                     model=remote["model"], node_id=REMOTE, now=self.store.now())
            self.assertEqual(cooling.cooling(db, remote, now=self.store.now())["scope"], "service")
        local_concurrency = self.board_.console_call("concurrency_group_create", {
            "requestId": "local-concurrency", "name": "Local limit", "concurrencyLimit": 1, "members": [local],
        })["groupId"]
        group = self.board_.console_call("cooling_group_create", {
            "requestId": "combine-providers", "name": "Shared quota", "members": [local, remote],
        })["groupId"]
        holder = self.submit_target(title="Local holder", buddy=NAME)
        self.assertIsNotNone(self.store.admit_execution("l" * 32, task_id=holder["runId"])["claim"])
        with self.store.db.write() as db:
            self.assertIsNone(cooling.cooling(db, remote, now=self.store.now()))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_service_cooling").fetchone()[0], 0)
            self.assertIsNone(self.store._model_service_admission_blocker(db, identity))
            capacities = {row["nodeId"]: row for row in self.store.model_capacity_rows(
                db, [(FIXTURE_NODE_ID, local["harness"], local["provider"], local["model"]), identity])}
            self.assertEqual((capacities[FIXTURE_NODE_ID]["concurrencyGroupId"], capacities[FIXTURE_NODE_ID]["active"]),
                             (local_concurrency, 1))
            self.assertEqual((capacities[REMOTE]["concurrencyGroupId"], capacities[REMOTE]["active"]),
                             (remote_concurrency, 0))
            self.assertEqual({row["coolingGroupId"] for row in capacities.values()}, {group})
            cooling.record_rejection(db, local["harness"], local["provider"], {},
                                     model=local["model"], now=self.store.now())
            self.assertEqual(cooling.cooling(db, remote, now=self.store.now())["groupId"], group)
        self.assertTrue(self.board_.console_call("cooling_clear", {
            "requestId": "clear-group-by-model", **remote,
        })["cleared"])
        with self.store.db.write() as db:
            self.assertIsNone(cooling.cooling(db, local, now=self.store.now()))
            cooling.record_rejection(db, remote["harness"], remote["provider"], {},
                                     model=remote["model"], node_id=REMOTE, now=self.store.now())
            self.assertEqual(cooling.cooling(db, local, now=self.store.now())["consecutiveRejections"], 2)
            cooling.clear_on_success(db, local["harness"], local["provider"], model=local["model"],
                                     started_at="2099-01-01T00:00:00.000Z")
            self.assertEqual(cooling.providers(db, remote["harness"], node_id=REMOTE), [])

    def test_full_group_predicate_stays_scale_free_over_a_thousand_services(self):
        from blackboard.quota_support import seed_model_service

        # One full quota group across 1050 model services must exclude its queued
        # members through one bounded SQL predicate: a per-service clause chain
        # would cross SQLite's expression depth limit and fail the whole scan.
        with self.store.db.write() as db:
            for index in range(1050):
                seed_model_service(db, "dsh", f"deepseek-scale-{index}", "deepseek-flash")
            shared = db.execute(
                "SELECT concurrency_group_id FROM model_services WHERE provider='deepseek-scale-0'").fetchone()[0]
            db.execute("UPDATE model_services SET concurrency_group_id=? WHERE provider LIKE 'deepseek-scale-%'", (shared,))
            db.execute("UPDATE concurrency_groups SET concurrency_limit=1 WHERE group_id=?", (shared,))
        holder = self.submit_target(title="Scale holder", buddy=NAME)
        claim = self.store.admit_execution("s" * 32, task_id=holder["runId"])["claim"]
        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET model_provider='deepseek-scale-0' WHERE attempt_id=?",
                       (claim["attempt"]["attemptId"],))
        with self.store.db.read() as db:
            self.assertGreaterEqual(len(self.store._claim_candidates(db)[1]), 1050)
            rows, _groups = self.store._claim_candidates(db)
            self.assertNotIn(holder["runId"], {row["task_id"] for row in rows})
        other = self.submit_target(title="Untouched group", executionTarget=REMOTE,
                                   buddy="remote / " + NAME.removeprefix("local / "))
        self.assertIsNotNone(self.store.admit_execution("t" * 32, task_id=other["runId"])["claim"])

    def test_dispatch_binding_allows_equal_digests_and_rejects_replacement(self):
        run = self.submit_target(buddy=NAME)
        claim = self.claim(self.board_, run_id=run["runId"])
        attempt_id = claim["claim"]["attempt"]["attemptId"]
        with self.store.db.write() as db:
            self.store.insert_attempt_dispatch(db, attempt_id, "a" * 64, {"location": "fixture"})
            digests = {"receipt_sha256": "b" * 64, "archive_sha256": "c" * 64}
            for _ in range(2):
                self.store.update_attempt_dispatch(db, attempt_id, dispatch_state="accepted", **digests)
            for field in digests:
                with self.subTest(field=field), self.assertRaises(BoardError) as caught:
                    self.store.update_attempt_dispatch(db, attempt_id, dispatch_state="accepted", **{field: "d" * 64})
                self.assertEqual(caught.exception.code, "NODE_ARCHIVE_MISMATCH")
            actual = self.store.attempt_dispatch(db, attempt_id)
            self.assertEqual({field: actual[field] for field in digests}, digests)
