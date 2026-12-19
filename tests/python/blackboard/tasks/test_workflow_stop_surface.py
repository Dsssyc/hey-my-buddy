"""Public receipt/wait boundaries preserve whole-micro-task stop evidence."""
import os
from pathlib import Path
import unittest

from hey_my_buddy.cli.blocking import await_run
from cli.test_blocking import Clock as VirtualClock
from blackboard.tasks.test_workflow import NONCE, WorkflowTestCase


class ReceiptStopTests(WorkflowTestCase):
    def test_cancel_racing_with_normal_yield_cannot_requeue(self):
        board = self.board()
        self.register(board)
        run = self.submit(board)
        claim = self.claim(board)
        board.call("workflow_interrupt", {"runId": run["runId"]})
        self.finish_turn(board, claim, disposition="attention")
        view = board.call("workflow_get", {"runId": run["runId"]})
        self.assertEqual(view["state"], "interrupted")
        self.assertEqual(view["task"]["state"], "interrupted")
        self.assertFalse(any(request["state"] == "open" for request in view["requests"]))
        self.assertTrue(view["shutdown"]["selfConfirmed"])

    def test_release_proof_clears_cancelled_workspace_reservation(self):
        board = self.board()
        self.register(board)
        run = self.submit(board)
        claim = self.claim(board)["claim"]["attempt"]
        board.call("workflow_interrupt", {"runId": run["runId"]})
        board.store.release_execution(({'attemptId': claim['attemptId'], 'generation': claim['generation'], 'nonce': NONCE, 'evidence': {'spawnIntentWritten': False}, 'reason': 'owner never spawned'})["attemptId"], reason="execution-process-not-created")
        view = board.call("workflow_get", {"runId": run["runId"], "includeAudit": True})
        self.assertEqual(view["state"], "interrupted")
        self.assertEqual(view["task"]["state"], "interrupted")
        self.assertEqual(view["shutdown"]["unconfirmedCount"], 0)
        self.assertTrue(all(row["state"] == "released" for row in view["audit"]["reservations"]))
        replacement = self.submit(board, request_id="reuse-actual-checkout")
        self.assertNotEqual(replacement["runId"], run["runId"])

    def test_execution_result_named_turn_is_opaque_data(self):
        board = self.board()
        self.register(board)
        run = board.submit_execution(**{"requestId": "execution", "task": "opaque data", "cwd": str(self.workdir()),
                                       "adapter": "command", "argv": ["true"], "expectedSeconds": 1800})
        attempt = self.claim(board)["claim"]["attempt"]
        board.call('execution_result', {'attemptId': attempt['attemptId'], 'generation': attempt['generation'], 'nonce': NONCE, 'status': 'ok', 'shutdownConfirmed': True, 'result': {'turn': {'outcome': {'disposition': 'attention'}}}})
        view = board.call("task_get", {"runId": run["task"]["runId"]})["task"]
        self.assertEqual(view["state"], "completed")
        self.assertNotIn("workflow", view)

    def test_current_summary_and_audit_preserve_full_report(self):
        board = self.board()
        self.register(board)
        run = self.submit(board)
        outcome = {"disposition": "completed", "summary": "s" * 6000, "remaining": [], "decisions": [], "artifacts": [], "request": None}
        self.finish_turn(board, self.claim(board), outcome=outcome)
        view = board.call("workflow_get", {"runId": run["runId"], "includeAudit": True})
        self.assertEqual(view["currentTurn"]["summary"], outcome["summary"])
        self.assertNotIn("summaryTruncated", view["currentTurn"])
        self.assertEqual(view["audit"]["turns"][0]["outcome"]["summary"], "s" * 6000)


class MicroTaskStopWaitTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(os.environ["HMB_STATE_DIR"])

    def test_cancelled_micro_task_never_becomes_success_from_a_late_completed_execution(self):
        run = {"runId": "parent", "state": "completed", "workflowState": "cancelled", "revision": 9,
               "actions": ["cancel", "get"],
               "resultAvailable": True, "shutdownConfirmed": True,
               "workflowShutdown": {"selfConfirmed": True, "descendantsConfirmed": True,
                                    "unconfirmedRunIds": [], "unconfirmedCount": 0, "truncated": False}}

        def service(method, params, directory):
            self.assertIs(directory, self.state)
            if method == 'task_observe':
                return dict(run)
            if method == "workflow_get":
                return {"state": "cancelled", "actions": run["actions"],
                        "finalArtifactId": None, "activeRequest": None}
            if method == "task_result":
                return {**run, "result": {"status": "ok", "turn": {"outcome": {"disposition": "completed", "summary": "done", "remaining": []}}}}
            if method == "workflow_get" and params.get("includeUnsettled"):
                return {}
            raise AssertionError(f"unexpected operation {method}")

        result = await_run({"runId": "parent", "waitSeconds": 1}, state_dir=self.state, service=service, clock=VirtualClock())
        self.assertEqual(result["outcome"], "cancelled")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["workflowState"], "cancelled")
        self.assertEqual(result["actions"], ["cancel", "get"])

    def test_cancelled_parent_uses_the_message_wait_until_descendants_stop(self):
        clock = VirtualClock()
        pending = {"selfConfirmed": True, "descendantsConfirmed": False, "unconfirmedRunIds": ["child"], "unconfirmedCount": 1, "truncated": False}
        run = {"runId": "parent", "state": "cancelled", "workflowState": "cancelled", "revision": 9,
               "actions": ["cancel", "get"],
               "resultAvailable": True, "shutdownConfirmed": True, "workflowShutdown": pending}
        calls = []

        def service(method, params, directory):
            self.assertIs(directory, self.state)
            calls.append((method, params))
            if method == "task_observe":
                self.assertEqual(params["runId"], "parent")
                if sum(m == "task_observe" for m, _ in calls) == 1:
                    return dict(run)
                clock.advance(0.1)
                run["workflowShutdown"] = {**pending, "descendantsConfirmed": True, "unconfirmedRunIds": [], "unconfirmedCount": 0}
                return dict(run)
            if method == "workflow_get":
                return {"state": "cancelled", "actions": run["actions"],
                        "finalArtifactId": None, "activeRequest": None}
            if method == "task_result":
                return {**run, "result": {"status": "cancelled"}}
            if method == "workflow_get" and params.get("includeUnsettled"):
                return {}
            raise AssertionError(f"unexpected operation {method}")

        result = await_run({"runId": "parent", "waitSeconds": 1}, state_dir=self.state, service=service, clock=clock)
        self.assertEqual(result["outcome"], "cancelled")
        self.assertTrue(result["shutdownConfirmed"])
        self.assertTrue(result["shutdown"]["descendantsConfirmed"])
        self.assertEqual(sum(method == "task_observe" for method, _ in calls), 2)

    def test_unknown_descendant_stop_expires_only_the_wait(self):
        clock = VirtualClock()
        pending = {"selfConfirmed": True, "descendantsConfirmed": False, "unconfirmedRunIds": ["child"], "unconfirmedCount": 1, "truncated": False}
        run = {"runId": "parent", "state": "cancelled", "workflowState": "cancelled", "revision": 9,
               "actions": ["cancel", "get"],
               "resultAvailable": True, "shutdownConfirmed": True, "workflowShutdown": pending}
        observes = 0

        def service(method, params, directory):
            nonlocal observes
            self.assertIs(directory, self.state)
            if method == "task_observe":
                observes += 1
                if observes == 2:
                    clock.advance(1)
                return dict(run)
            if method == "workflow_get" and params.get("includeUnsettled"):
                return {}
            raise AssertionError(f"unexpected operation {method}")

        result = await_run({"runId": "parent", "waitSeconds": 1}, state_dir=self.state, service=service, clock=clock)
        self.assertEqual(result["outcome"], "wait-timeout")
        self.assertFalse(result["shutdownConfirmed"])
        self.assertEqual(result["shutdown"]["unconfirmedRunIds"], ["child"])

    def test_micro_task_wait_timeout_expires_only_the_wait_and_names_current_commands(self):
        clock = VirtualClock()
        run = {"runId": "parent", "state": "running", "workflowState": "executing", "revision": 9,
               "actions": ["await", "get", "interrupt"],
               "resultAvailable": False, "shutdownConfirmed": False}
        calls = []

        def service(method, params, directory):
            self.assertIs(directory, self.state)
            calls.append(method)
            if method == "task_observe":
                if len(calls) == 2:
                    clock.advance(1)
                return dict(run)
            if method == "workflow_get" and params.get("includeUnsettled"):
                return {}
            raise AssertionError(f"await must stay read-only, but called {method!r}")

        result = await_run({"runId": "parent", "waitSeconds": 1}, state_dir=self.state, service=service, clock=clock)
        self.assertEqual(result["outcome"], "wait-timeout")
        self.assertTrue(result["timedOut"])
        self.assertEqual(set(calls) - {"task_observe", "workflow_get"}, set(), "a timeout never starts or cancels the micro task")
        self.assertEqual(result["actions"], ["await", "get", "interrupt"])
