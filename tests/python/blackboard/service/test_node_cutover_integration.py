"""Real Blackboard, Execution Node and execution-process recovery boundaries."""
from contextlib import closing
import json
import os
import signal
import sqlite3
import sys
import unittest

from support import BoardTestCase, wait_for
from hey_my_buddy.protocol.client import BoardClient
from hey_my_buddy.protocol.local_node import attach_local_node, stop_local_node
from hey_my_buddy.protocol.node_client import attempt_directory
from hey_my_buddy.protocol.process_identity import inspect_process_identity


class NodeCutoverIntegrationTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.client = BoardClient(self.directory, autostart=False)

    def start_board(self, *, capacity=2, cutpoints=False):
        command = None
        if cutpoints:
            command = "blackboard/service/fixtures/node_cutover.py"
        return self.daemon(env={"HMB_MAX_CONCURRENT": str(capacity)}, fixture=command)

    def submit(self, name, *, hold=True):
        release = self.directory / (name + ".release")
        starts = self.directory / (name + ".starts")
        script = (
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "with Path(sys.argv[1]).open('a') as file: file.write(str(os.getpid())+'\\n')\n"
            "while not Path(sys.argv[2]).exists(): time.sleep(.02)\n"
            "print('synthetic work finished', flush=True)\n"
        )
        if not hold:
            release.touch()
        self.addCleanup(release.touch)
        task = self.submit_execution(requestId=name, task="Test the production execution path",
                                     cwd=str(self.workdir(name)), adapter="command", expectedSeconds=60,
                                     argv=[sys.executable, "-c", script, str(starts), str(release)])["task"]
        return task["runId"], starts, release

    def row(self, run_id):
        with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            result = db.execute(
                "SELECT a.*,d.dispatch_state,d.current_call_id,d.request_sha256,d.archive_sha256,d.input_ref_json"
                " FROM attempts a JOIN attempt_dispatches d USING(attempt_id) WHERE a.task_id=?"
                " ORDER BY a.generation DESC LIMIT 1", (run_id,)).fetchone()
            return dict(result) if result else {}

    def until(self, predicate, run_id=None):
        value = wait_for(predicate, timeout=25)
        detail = self.row(run_id) if run_id else None
        self.assertTrue(value, detail)
        return value

    def finished(self, run_id, *, cleaned=True):
        return self.until(lambda: (row if (row := self.row(run_id)).get("shutdown_confirmed")
                                   and (not cleaned or not row["cleanup_pending"]) else None), run_id)

    def restart(self, process):
        result = self.client.call("service_control", {"action": "restart"})
        self.assertTrue(result["executionsPreserved"])
        self.assertEqual(process.wait(timeout=20), 0)

    def node(self):
        node = attach_local_node(self.directory)
        self.addCleanup(node.client.close)
        return node

    @staticmethod
    def binding(node, row):
        return node.binding | {"taskId": row["task_id"], "attemptId": row["attempt_id"],
                               "generation": row["generation"]}

    def test_admission_is_replayed_after_blackboard_dies_before_dispatch(self):
        hold = self.directory / "hold-dispatch"
        hold.touch()
        try:
            with self.start_board(cutpoints=True) as process:
                run_id, starts, _release = self.submit("pre-dispatch", hold=False)
                self.until((self.directory / "admitted-before-dispatch").exists)
                admitted = self.row(run_id)
                self.assertEqual(admitted["dispatch_state"], "pending-unstarted")
                self.assertFalse(starts.exists())
                process.kill()
                process.wait(timeout=10)
        finally:
            hold.unlink(missing_ok=True)
        with self.start_board():
            completed = self.finished(run_id)
            self.assertEqual(completed["attempt_id"], admitted["attempt_id"])
            self.assertEqual(completed["request_sha256"], admitted["request_sha256"])
            self.assertEqual(len(starts.read_text().splitlines()), 1)

    def test_capacity_refusal_retries_reserved_attempt_after_both_daemons_restart(self):
        with self.start_board(capacity=1) as process:
            first, starts, release = self.submit("fill-node")
            self.until(starts.exists, first)
            self.restart(process)
        with self.start_board(capacity=3) as process:
            second, second_starts, _ = self.submit("backoff", hold=False)
            refused = self.until(lambda: row if (row := self.row(second)).get("dispatch_state") == "busy-backoff" else None,
                                 second)
            self.assertEqual(refused["execution_state"], "starting")
            self.assertFalse(second_starts.exists())
            third, third_starts, _ = self.submit("cancel-backoff")
            self.until(lambda: self.row(third).get('dispatch_state') == 'busy-backoff', third)
            self.client.cancel(runId=third, note='cancel during node capacity backoff')
            cancelled = self.finished(third)
            node = self.node()
            self.assertEqual(node.client.query_attempt(self.binding(node, cancelled))['status'], 'tombstoned')
            self.assertFalse(third_starts.exists())
            self.restart(process)
        stop_local_node(self.directory, require_idle=False)
        with self.start_board():
            self.assertEqual(self.node().call("node_info")["capacity"], 2)
            release.touch()
            self.finished(first)
            completed = self.finished(second)
            self.assertEqual(completed["attempt_id"], refused["attempt_id"])
            self.assertEqual(completed["request_sha256"], refused["request_sha256"])
            self.assertNotEqual(completed["current_call_id"], refused["current_call_id"])
            self.assertEqual(len(second_starts.read_text().splitlines()), 1)

    def test_cancel_pending_admission_installs_a_tombstone(self):
        hold = self.directory / "hold-dispatch"
        hold.touch()
        with self.start_board(cutpoints=True):
            try:
                run_id, starts, _ = self.submit("cancel-pending")
                self.until((self.directory / "admitted-before-dispatch").exists)
                self.client.cancel(runId=run_id, note="cancel before dispatch")
            finally:
                hold.unlink(missing_ok=True)
            done = self.finished(run_id)
            node = self.node()
            observation = node.client.query_attempt(self.binding(node, done))
            self.assertTrue(observation["stopped"])
            self.assertEqual(observation["status"], "tombstoned")
            self.assertEqual(json.loads(done["result_json"])["status"], "cancelled")
            self.assertFalse(starts.exists())

    def test_cleanup_receipt_loss_retries_after_blackboard_restart(self):
        (self.directory / "lose-cleanup-reply").touch()
        with self.start_board(cutpoints=True) as process:
            run_id, _starts, _ = self.submit("lost-cleanup", hold=False)
            self.until((self.directory / "cleanup-reply-lost").exists, run_id)
            row = self.finished(run_id, cleaned=False)
            self.assertEqual(row["cleanup_pending"], 1)
            node = self.node()
            self.assertEqual(node.client.query_attempt(self.binding(node, row))["status"], "cleaned")
            self.restart(process)
        with self.start_board():
            self.assertEqual(self.finished(run_id)["attempt_id"], row["attempt_id"])

    def test_valid_old_generation_archive_cannot_settle_its_successor(self):
        replay = self.directory / 'replay-old-archive.json'
        with self.start_board() as process:
            run_id, starts, release = self.submit('old-generation')
            self.until(starts.exists, run_id)
            first = self.row(run_id)
            node = self.node()
            binding = self.binding(node, first)
            self.restart(process)
        release.touch()
        archived = self.until(lambda: view if (view := node.client.query_attempt(binding))['stopped'] else None)
        sha256 = archived['archiveSha256']
        node.client.pull_archive(binding | {'archiveSha256': sha256}, self.directory / 'old-archive.tar')
        replay.write_text(json.dumps({'archiveSha256': sha256, 'receiptSha256': archived['receiptSha256']}))
        with self.start_board(cutpoints=True):
            self.finished(run_id)
            # A command is the suite's model-free execution. Queue the same
            # command again so the real admission path assigns generation two.
            with closing(sqlite3.connect(self.directory / 'board.sqlite3')) as db, db:
                db.execute("UPDATE tasks SET state='queued', active_attempt_id=NULL WHERE task_id=?", (run_id,))
            def refused():
                view = self.client.get(runId=run_id)['selectedAttempt']
                return view if any(issue['code'] == 'NODE_ARCHIVE_BINDING' for issue in view['issues']) else None
            try:
                view = self.until(refused, run_id)
                self.assertEqual(view['generation'], 2)
                self.assertNotEqual(view['attemptId'], first['attempt_id'])
                self.assertIsNone(self.row(run_id)['result_json'])
            finally:
                replay.unlink(missing_ok=True)
            self.assertEqual(self.finished(run_id)['generation'], 2)
            self.assertEqual(len(starts.read_text().splitlines()), 2)

    def test_offline_blackboard_does_not_hold_the_execution_open(self):
        with self.start_board() as process:
            run_id, starts, release = self.submit("offline-result")
            self.until(starts.exists, run_id)
            row = self.row(run_id)
            node = self.node()
            binding = self.binding(node, row)
            epoch = node.call("node_info")["runtimeIdentity"]
            self.restart(process)
        release.touch()
        archived = self.until(lambda: view if (view := node.client.query_attempt(binding))["stopped"] else None, run_id)
        self.assertEqual(archived["status"], "archived")
        self.assertIsNone(self.row(run_id)["result_json"])
        with self.start_board():
            self.assertEqual(node.call("node_info")["runtimeIdentity"], epoch)
            done = self.finished(run_id)
            self.assertEqual(done["archive_sha256"], archived["archiveSha256"])
            evidence = self.directory / "attempts" / run_id / done["attempt_id"] / "node-result"
            self.assertTrue((evidence / "result-receipt.json").is_file())
            self.assertEqual(node.client.query_attempt(binding)["status"], "cleaned")
            self.assertFalse((attempt_directory(node.root, binding) / "files").exists())

    @unittest.skipIf(os.name == "nt", "POSIX process kill cutpoint")
    def test_killing_the_node_leaves_the_execution_alive_for_reattachment(self):
        with self.start_board():
            run_id, starts, release = self.submit("node-crash")
            self.until(starts.exists, run_id)
            row = self.row(run_id)
            node = self.node()
            old = node.call("node_info")
            marker = attempt_directory(node.root, self.binding(node, row)) / "spawn.marker"
            identity = json.loads(marker.read_text())["processIdentity"]
            os.kill(old["pid"], signal.SIGKILL)
            self.assertEqual(inspect_process_identity(identity), "alive")
            def replaced():
                try:
                    candidate = node.call("node_info")
                except Exception:
                    return None
                return candidate if candidate["runtimeIdentity"] != old["runtimeIdentity"] else None
            newer = self.until(replaced, run_id)
            self.assertNotEqual(old["pid"], newer["pid"])
            self.assertEqual(json.loads(marker.read_text())["processIdentity"], identity)
            release.touch()
            self.finished(run_id)
            self.assertEqual(len(starts.read_text().splitlines()), 1)


from blackboard.tasks import test_workflow as workflow_fixture


class NodeFeedbackIntegrationTests(workflow_fixture.WorkflowTestCase):
    def test_maintenance_and_profile_rounds_replay_after_a_lost_synchronous_reply(self):
        from pathlib import Path
        from support import seed_buddy
        from hey_my_buddy.blackboard.evaluation.models import current_model
        from hey_my_buddy.blackboard.routing import router

        board = self.board()
        source = self.workdir("maintenance-source")
        run = self.submit(board, request_id="maintenance-evidence", task="Repair a parser",
                          cwd=str(source), kind="worktree")
        self.finish_turn(board, self.claim(board, run_id=run["runId"]))
        self.accept_run(board, board.call("workflow_get", {"runId": run["runId"]}))
        with board.store.db.write() as db:
            for name in ('maintenance', 'profile', 'target'):
                seed_buddy(db, buddy_id=f'dsh:fixture:{name}:off', harness='dsh', provider='fixture',
                           model=name, effort='off', now=board.store.now())
            router._write_settings(db, {"maintenanceBuddyId": "dsh:fixture:maintenance:off",
                                       "modelResponseWaitSeconds": 60})
            target = current_model(db, 'dsh', 'fixture', 'target')
        board.console_call("user_policy_publish", {"commandId": "private-profile", "configuration": {
            "profileBuddyId": "dsh:fixture:profile:off", "modelResponseWaitSeconds": 60}})
        maintain = board.console_call("maintenance_start", {})
        profile = board.console_call("profile_start", {"modelId": target})
        board.close()

        self.catalog_fixture()
        fixture = Path(__file__).parent / 'fixtures'
        python_tests = Path(__file__).resolve().parents[2]
        search = os.pathsep.join([str(fixture), str(python_tests), os.environ.get("PYTHONPATH", "")])
        with self.daemon(env={"PYTHONPATH": search, "HMB_TEST_NODE_FEEDBACK": "1", "HMB_MAX_CONCURRENT": "2"}):
            def both_finished():
                with closing(sqlite3.connect(self.directory / 'board.sqlite3')) as db:
                    return db.execute("SELECT count(*) FROM attempts WHERE task_id IN (?,?)"
                                      " AND shutdown_confirmed=1 AND cleanup_pending=0",
                                      (maintain['runId'], profile['runId'])).fetchone()[0] == 2
            self.assertTrue(wait_for(both_finished, timeout=35))
            for method in ('maintenance_answer', 'profile_answer'):
                self.assertTrue((self.directory / (method + '.lost')).is_file(), method)
                self.assertTrue((self.directory / (method + '.replayed')).is_file(), method)
            with closing(sqlite3.connect(self.directory / 'board.sqlite3')) as db:
                events = db.execute("SELECT kind, COUNT(*) FROM events WHERE kind IN"
                                    " ('maintenance.answer_checked','profile.answer_checked') GROUP BY kind").fetchall()
                self.assertEqual(dict(events), {'maintenance.answer_checked': 1, 'profile.answer_checked': 1})
                self.assertEqual(db.execute("SELECT state FROM maintenance_runs").fetchone()[0], 'completed')
                self.assertEqual(db.execute("SELECT state FROM profile_runs").fetchone()[0], 'completed')
