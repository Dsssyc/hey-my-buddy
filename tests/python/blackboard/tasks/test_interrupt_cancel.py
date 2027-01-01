"""Interrupt requests stop and cancel requires a stopped tree."""
import json

from blackboard.tasks import test_lead_owned as lead_helpers
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.errors import BoardError
from support import prove_node_stop


class InterruptCancelTests(WorkflowTestCase):
    lead = lead_helpers.LeadOwnedTests.lead
    owned = lead_helpers.LeadOwnedTests.owned

    def get(self, board, run_id):
        return board.call("workflow_get", {"runId": run_id})

    def open_conflict(self, board, run_id):
        view = self.get(board, run_id)
        evidence = {"manifestSha256": "fixture", "blockingPaths": ["outside.txt"], "entries": []}
        with board.store.db.write() as connection:
            connection.execute(
                "INSERT INTO workflow_workspace_conflicts(conflict_id,run_id,attempt_id,turn_id,"
                "observed_fingerprint,evidence_json,state,resolved_paths_json,conflicting_paths_json,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,'open','[]','[]',?,?)",
                ("conflict-" + run_id, run_id, view["currentTurn"]["attemptId"], view["currentTurn"]["turnId"],
                 "fixture", json.dumps(evidence), board.store.now(), board.store.now()),
            )

    def assert_no_cancellation(self, board, run_ids, before):
        self.assertEqual(board.store.head(), before)
        for run_id in run_ids:
            self.assertIsNone(self.get(board, run_id)["cancellation"])
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM events WHERE kind IN ('workflow.interrupted',"
                "'workflow.lead_task_interrupted')").fetchone()[0], 0)

    def test_descendant_conflict_refuses_before_cancelling_lead_tree(self):
        board = self.board()
        root, claim = self.lead(board)
        child = self.owned(board, claim)
        self.finish_turn(board, {"claim": claim}, disposition="attention")
        self.finish_turn(board, self.claim(board, run_id=child["runId"]), disposition="attention")
        self.open_conflict(board, child["runId"])
        requests = self.get(board, child["runId"])["requests"]
        before = board.store.head()
        with self.assertRaises(BoardError) as refused:
            board.call("workflow_cancel", {"runId": root["runId"], "note": "Close the tree"})
        self.assertEqual(refused.exception.code, "CONFLICT")
        self.assert_no_cancellation(board, (root["runId"], child["runId"]), before)
        self.assertEqual(self.get(board, child["runId"])["requests"], requests)

    def test_failed_target_keeps_failure_while_waiting_for_shutdown(self):
        board = self.board()
        root = self.submit(board)
        claim = self.claim(board)
        self.finish_turn(board, claim, runner_status="failed", exit_code=1, seal=False)
        attempt_id = claim["claim"]["attempt"]["attemptId"]
        with board.store.db.write() as connection:
            connection.execute("UPDATE attempts SET shutdown_confirmed=0 WHERE attempt_id=?", (attempt_id,))
        packet = {"runId": root["runId"], "note": "Record the actual failure"}
        with self.assertRaises(BoardError) as refused:
            board.call("workflow_cancel", packet)
        self.assertEqual(refused.exception.code, "SHUTDOWN_UNCONFIRMED")
        interrupt = board.call("workflow_interrupt", {"runId": root["runId"]})
        self.assertEqual(interrupt["actions"], ["await", "inquire", "get"])
        self.assertEqual(self.get(board, root["runId"])["state"], "failed")
        with board.store.db.write() as connection:
            connection.execute("UPDATE attempts SET shutdown_confirmed=1 WHERE attempt_id=?", (attempt_id,))
        board.call("workflow_cancel", packet)
        self.assertEqual(self.get(board, root["runId"])["cancellation"]["executionStatus"], "failed")

    def test_active_run_cannot_be_cancelled_until_interrupt_is_proven(self):
        board = self.board()
        run_id = self.submit(board)["runId"]
        claim = self.claim(board)
        packet = {"runId": run_id, "note": "Close after stop"}
        before = board.store.head()
        with self.assertRaises(BoardError) as refused:
            board.call("workflow_cancel", packet)
        self.assertEqual(refused.exception.code, "SHUTDOWN_UNCONFIRMED")
        self.assert_no_cancellation(board, (run_id,), before)
        requested = board.call("workflow_interrupt", {"runId": run_id})
        self.assertEqual(requested["actions"], ["await", "inquire", "get"])
        replay = board.call("workflow_interrupt", {"runId": run_id})
        self.assertEqual(replay["stopEventId"], requested["stopEventId"])
        self.assertTrue(replay["alreadyRequested"])
        self.finish_turn(board, claim, runner_status="cancelled", seal=False)
        stopped = self.get(board, run_id)
        self.assertEqual(stopped["state"], "interrupted")
        self.assertEqual(stopped["actions"], ["continue", "cancel", "get"])
        with self.assertRaises(BoardError) as refused:
            board.call("workflow_interrupt", {"runId": run_id})
        self.assertEqual(refused.exception.code, "CONFLICT")
        cancelled = board.call("workflow_cancel", packet)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.get(board, run_id)["cancellation"]["executionStatus"], "interrupted")
        replay = board.call("workflow_cancel", packet)
        self.assertEqual(replay["cancellationId"], cancelled["cancellationId"])
        self.assertTrue(replay["alreadyResponded"])

    def test_node_owner_tombstone_keeps_raw_stop_and_returns_control_to_host(self):
        board = self.board()
        run_id = self.submit(board)["runId"]
        attempt = self.claim(board)["claim"]["attempt"]
        settled, = prove_node_stop(board, attempt["attemptId"], status="tombstoned",
                                   reason="spawn-not-started", node_owner=True)
        run = self.get(board, run_id)
        self.assertEqual(run["state"], "interrupted")
        self.assertEqual(run["task"]["state"], "interrupted")
        self.assertEqual(settled["attempt"]["result"]["status"], "cancelled")
        self.assertEqual(settled["attempt"]["result"]["terminationReason"], "node-owner-stop")
        self.assertEqual(run["actions"], ["continue", "cancel", "get"])

    def test_queued_run_interrupt_creates_an_origin_and_cancel_closes_it(self):
        board = self.board()
        run_id = self.submit(board)["runId"]
        packet = {"runId": run_id, "note": "Superseded before admission"}
        with self.assertRaises(BoardError) as refused:
            board.call("workflow_cancel", packet)
        self.assertEqual(refused.exception.code, "CONFLICT")
        interrupted = board.call("workflow_interrupt", {"runId": run_id})
        request_id = interrupted["requestId"]
        run = self.get(board, run_id)
        self.assertEqual(run["activeRequest"]["requestId"], request_id)
        self.assertEqual(run["activeRequest"]["reason"]["code"], "workflow.interrupted-before-turn")
        board.call("workflow_cancel", packet)
        run = self.get(board, run_id)
        self.assertIsNone(run["activeRequest"])
        self.assertEqual(run["requests"][0]["state"], "cancelled")

    def test_host_boundary_can_be_concluded_without_an_intermediate_cancel(self):
        board = self.board()
        run_id = self.submit(board)["runId"]
        self.finish_turn(board, self.claim(board), disposition="attention")
        before = self.get(board, run_id)
        self.assertEqual(before["state"], "awaiting-host")
        self.assertIn("cancel", before["actions"])
        result = board.call("workflow_cancel", {"runId": run_id, "note": "The boundary needs no continuation"})
        view = self.get(board, run_id)
        self.assertEqual(result["state"], "cancelled")
        self.assertIsNone(view["activeRequest"])
        self.assertFalse(any(request["state"] == "open" for request in view["requests"]))
        self.assertIsNotNone(view["cancellation"])

    def test_stopped_outcomes_keep_their_execution_status(self):
        board = self.board()
        for status in ("failed", "cancelled", "delivered"):
            with self.subTest(status=status):
                run_id = self.submit(board, request_id=status, kind="worktree")["runId"]
                claim = self.claim(board, run_id=run_id)
                if status == "cancelled":
                    board.call("workflow_interrupt", {"runId": run_id})
                self.finish_turn(board, claim, runner_status="ok" if status == "delivered" else status,
                                 exit_code=1 if status == "failed" else 0, seal=status == "delivered")
                before = self.get(board, run_id)
                packet = {"runId": run_id, "note": "Reviewed the stopped outcome"}
                if status == "delivered":
                    packet["artifactId"] = before["finalArtifactId"]
                board.call("workflow_cancel", packet)
                self.assertEqual(self.get(board, run_id)["cancellation"]["executionStatus"], "interrupted" if status == "cancelled" else status)
