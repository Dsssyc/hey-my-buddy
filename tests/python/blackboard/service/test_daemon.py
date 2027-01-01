"""The daemon sizes admission without starting idle execution processes."""
from __future__ import annotations

import os
import io
import json
from unittest.mock import Mock, patch

from c_two.error import CoreError

from support import BoardTestCase
from hey_my_buddy import locking
from hey_my_buddy.blackboard.service.daemon import Daemon, _env_int
from hey_my_buddy.cli.daemon import start_node
from hey_my_buddy.cli.daemon import main
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.transport import LIFETIME_LOCKS, ServiceError


class DaemonAdmissionTests(BoardTestCase):
    def test_cleanup_propagates_native_shutdown_failure(self):
        daemon = Daemon(self.directory / "state", start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        error = CoreError("lifecycle", "fixture shutdown failure")
        with patch("hey_my_buddy.blackboard.service.daemon.cc.shutdown", side_effect=error):
            with self.assertRaises(CoreError) as caught:
                daemon.cleanup()
        self.assertIs(caught.exception, error)

    def test_scheduling_issues_share_the_service_issue_event_and_health_view(self):
        board = self.board()
        board.store.record_service_issue('admission', OSError('temporarily unavailable'))
        head = board.store.head()
        board.store.record_service_issue('admission', OSError('temporarily unavailable'))
        self.assertEqual(board.store.head(), head)
        self.assertEqual(board.call('health', {})['serviceIssues'][0]['stage'], 'admission')
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute('SELECT kind FROM events ORDER BY seq DESC LIMIT 1').fetchone()[0],
                             'service.issue')

    def test_machine_ceiling_is_store_admission_only(self):
        with patch.dict(os.environ, {"HMB_MAX_CONCURRENT": "3"}):
            daemon = Daemon(self.directory / "state", start_node=start_node)
        self.assertEqual(daemon.store.max_concurrent, 3)
        self.assertFalse(hasattr(daemon, "pool"))
        self.assertIsNone(daemon.scheduler)

    def test_construction_does_not_start_an_execution(self):
        launch = Mock()
        daemon = Daemon(self.directory / "state", start_node=launch)
        launch.assert_not_called()
        self.assertFalse(hasattr(daemon, "_sweeper"))

    def test_zero_drain_delivers_connected_stops_before_observers_exit(self):
        daemon = Daemon(self.directory / "state", start_node=start_node)
        daemon.directory.mkdir(parents=True)
        order = []
        daemon.scheduler = Mock()
        daemon.scheduler.send_pending_stops.side_effect = lambda: order.append("sent")
        daemon.store.workflow.cancel_for_service_stop = Mock(return_value=(
            {"queued": 0, "active": 0}, set()))
        with patch.object(daemon, "cancel_queued", return_value=0), patch.object(
            daemon, "cancel_active", return_value=0), patch.object(
            daemon, "drain", side_effect=lambda _seconds: order.append("drain") or []):
            reply = daemon.on_stop({"drainSeconds": 0})
        self.assertEqual(order, ["sent", "drain"])
        self.assertTrue(reply["stopped"])
        self.assertTrue(daemon.stopping.is_set())

    def test_invalid_environment_values_are_refused_instead_of_defaulted_or_clamped(self):
        for name in ("HMB_MAX_CONCURRENT",):
            with self.subTest(name=name), patch.dict(os.environ, {name: "invalid"}):
                with self.assertRaises(BoardError) as caught:
                    _env_int(name, 8)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        for value in ("0", "33", "-1"):
            with self.subTest(value=value), patch.dict(os.environ, {"HMB_MAX_CONCURRENT": value}):
                with self.assertRaises(BoardError) as caught:
                    Daemon(self.directory / "state", start_node=start_node)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    def test_a_held_lifetime_lock_refuses_the_second_daemon_with_the_shared_explanation(self):
        daemon = Daemon(self.directory / "state", start_node=start_node)
        daemon.directory.mkdir(parents=True)
        holder = os.open(daemon.directory / LIFETIME_LOCKS[0], os.O_CREAT | os.O_RDWR, 0o600)
        try:
            locking.lock(holder)
            with self.assertRaises(ServiceError) as caught:
                daemon.acquire_exclusive()
        finally:
            os.close(holder)
        self.assertEqual(caught.exception.code, "ALREADY_RUNNING")
        self.assertEqual(caught.exception.details["lock"], LIFETIME_LOCKS[0])
        self.assertIn("lifetime locks", caught.exception.message)



    def test_cancel_failure_is_visible_and_remaining_tasks_are_cancelled(self):
        daemon = Daemon(self.directory / "state", start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.store.initialize()
        for method, stage, source, work, empty in (
            (daemon.cancel_queued, "cancel-queued", "autonomous_tasks",
             [{"runId": "one", "state": "queued"}, {"runId": "two", "state": "queued"}], []),
            (daemon.cancel_active, "cancel-active", "active_work",
             {"attempts": [{"taskId": "three"}, {"taskId": "four"}]}, {"attempts": []}),
        ):
            with self.subTest(stage=stage), patch.object(daemon.store, source, return_value=work), \
                 patch.object(daemon.store, "task_cancel", side_effect=[BoardError("CONFLICT", "fixture cancellation refused"), {}]) as cancel:
                self.assertEqual(method(None), 1)
                self.assertEqual(cancel.call_count, 2)
            issue = next(item for item in daemon.store.service_issues() if item["stage"] == stage)
            self.assertEqual(issue["code"], "CONFLICT")
            with patch.object(daemon.store, source, return_value=work), \
                 patch.object(daemon.store, "task_cancel", return_value={}):
                self.assertEqual(method(None), 2)
            self.assertNotIn(stage, [item["stage"] for item in daemon.store.service_issues()])
            daemon.store.record_service_issue(stage, BoardError("CONFLICT", "earlier cancellation refused"))
            with patch.object(daemon.store, source, return_value=empty):
                self.assertEqual(method(None), 0)
            self.assertNotIn(stage, [item["stage"] for item in daemon.store.service_issues()])

    def test_invalid_startup_setting_uses_the_existing_startup_error_record(self):
        with patch.dict(os.environ, {"HMB_STATE_DIR": str(self.directory), "HMB_MAX_CONCURRENT": "invalid"}), \
             patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(main(), 2)
        error = json.loads((self.directory / "startup-error.json").read_text(encoding="utf-8"))
        self.assertEqual(error["code"], "INVALID_ARGUMENT")
        self.assertIn("HMB_MAX_CONCURRENT", error["message"])
        self.assertIn("INVALID_ARGUMENT", stderr.getvalue())

    def test_native_startup_timeout_uses_the_existing_startup_error_record(self):
        error = CoreError("lifecycle", "fixture lifecycle failure without timeout wording")
        error.lifecycle_kind = "startup_timeout"
        with patch.dict(os.environ, {"HMB_STATE_DIR": str(self.directory)}), \
             patch.object(Daemon, "run", side_effect=error), \
             patch("hey_my_buddy.cli.daemon.signal.signal"), \
             patch("sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(main(), 2)
        failure = json.loads((self.directory / "startup-error.json").read_text(encoding="utf-8"))
        self.assertEqual(failure, {"code": "SERVICE_START_TIMEOUT", "message": str(error)})
        self.assertIn("SERVICE_START_TIMEOUT", stderr.getvalue())

    def test_runtime_identity_failure_prevents_startup_and_records_the_cause(self):
        from hey_my_buddy.install import runtime
        for cause in (BoardError('RUNTIME_NOT_READY', 'unusable READY marker'),
                      OSError('cannot read runtime paths'), ValueError('invalid runtime metadata')):
            with self.subTest(cause=type(cause).__name__), \
                 patch.dict(os.environ, {"HMB_STATE_DIR": str(self.directory)}), \
                 patch.object(runtime, 'resolve_runtime', side_effect=cause), \
                 patch.object(Daemon, 'run') as run, \
                 patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(main(), 2)
                run.assert_not_called()
            failure = json.loads((self.directory / 'startup-error.json').read_text(encoding='utf-8'))
            self.assertEqual(failure['code'], cause.code if isinstance(cause, BoardError) else 'RUNTIME_IDENTITY_INVALID')
            self.assertNotEqual(failure.get('runtimeIdentity'), 'runtime:unavailable')

    def test_other_native_errors_are_reraised_even_with_timeout_wording(self):
        for category, kind in (("lifecycle", "shutdown_timeout"), ("transport", "startup_timeout"), (None, None)):
            with self.subTest(category=category, kind=kind):
                error = CoreError(category, "server did not become ready within 5.000s")
                error.lifecycle_kind = kind
                with patch.dict(os.environ, {"HMB_STATE_DIR": str(self.directory)}), \
                     patch.object(Daemon, "run", side_effect=error), \
                     patch("hey_my_buddy.cli.daemon.signal.signal"):
                    with self.assertRaises(CoreError) as caught:
                        main()
                self.assertIs(caught.exception, error)
        self.assertFalse((self.directory / "startup-error.json").exists())

    def test_reclamation_failure_is_visible_and_does_not_drop_durable_candidates(self):
        daemon = Daemon(self.directory / 'state', start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.store.initialize()
        with patch('hey_my_buddy.blackboard.tasks.reclamation.workspace_candidates', return_value=['one', 'two']), \
             patch.object(daemon.store.workflow, '_reclaim_checkout', side_effect=[OSError('fixture cleanup refused'), {'removed': True}]) as cleanup:
            daemon._reclaim_storage()
        self.assertEqual(cleanup.call_count, 2)
        issue = daemon.store.service_issues()[0]
        self.assertEqual((issue['stage'], issue['code']), ('workspace-cleanup', 'OSError'))
        daemon.store.db.close()
        recovered = Daemon(daemon.directory, start_node=start_node)
        self.addCleanup(recovered.store.db.close)
        recovered.store.initialize()
        self.assertEqual(recovered.store.service_issues(), [issue])
        with patch('hey_my_buddy.blackboard.tasks.reclamation.workspace_candidates', return_value=['one', 'two']), \
             patch.object(recovered.store.workflow, '_reclaim_checkout', return_value={'removed': True}) as cleanup:
            recovered._reclaim_storage()
        self.assertEqual(cleanup.call_count, 2)
        self.assertEqual(recovered.store.service_issues(), [])

    def test_maintenance_reclaims_at_startup_and_every_sixty_seconds(self):
        daemon = Daemon(self.directory / 'state', start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.store.initialize()
        clock = [0]
        daemon.stopping = Mock()
        daemon.stopping.is_set.side_effect = lambda: clock[0] >= 64
        def wait(seconds):
            clock[0] += seconds
            return False
        daemon.stopping.wait.side_effect = wait
        reclaimed = []
        with patch('hey_my_buddy.blackboard.service.daemon.time.monotonic', side_effect=lambda: clock[0]), \
             patch.object(daemon, '_reclaim_storage', side_effect=lambda: reclaimed.append(clock[0])), \
             patch.object(daemon.store, 'recover_executions') as recover:
            daemon._maintain()
        self.assertEqual(reclaimed, [0, 60])
        recover.assert_not_called()

    def test_reclamation_exception_keeps_maintenance_alive(self):
        for failure in (BoardError('STORAGE_UNSAFE', 'fixture storage root'), OSError('fixture I/O'),
                        RuntimeError('fixture unexpected failure')):
            with self.subTest(failure=type(failure).__name__):
                daemon = Daemon(self.directory / type(failure).__name__, start_node=start_node)
                self.addCleanup(daemon.store.db.close)
                daemon.store.initialize()
                clock = [0]
                daemon.stopping = Mock()
                daemon.stopping.is_set.side_effect = lambda: clock[0] >= 20
                def wait(seconds):
                    clock[0] += seconds
                    return False
                daemon.stopping.wait.side_effect = wait
                with patch('hey_my_buddy.blackboard.service.daemon.time.monotonic', side_effect=lambda: clock[0]), \
                     patch.object(daemon, '_reclaim_storage', side_effect=failure), \
                     patch.object(daemon.store, 'recover_executions') as recover:
                    daemon._maintain()
                recover.assert_not_called()
                issues = daemon.store.service_issues()
                self.assertEqual(issues[0]['stage'], 'storage-reclamation')
                self.assertEqual(issues[0]['message'], str(failure))


    def test_clearing_an_absent_service_issue_does_not_open_a_writer(self):
        daemon = Daemon(self.directory / 'empty-service-issues', start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.store.initialize()
        with patch.object(daemon.store.db, 'write', side_effect=AssertionError('empty issue acquired the writer')):
            daemon.store.clear_service_issue('storage-reclamation')

    def test_drain_waits_for_local_node_cleanup_and_ignores_foreign_inbound_wait(self):
        daemon = Daemon(self.directory / 'drain-local-cleanup', start_node=start_node)
        self.addCleanup(daemon.store.db.close)
        daemon.store.initialize()
        daemon.node = Mock(node_id='local-node', board_id='local-board')
        daemon.scheduler = Mock()
        cleaning = {'boardId': 'local-board', 'nodeId': 'local-node', 'taskId': 't1',
                    'attemptId': 'a1', 'generation': 1, 'status': 'cleaning', 'stopped': True}
        daemon.node.unresolved.side_effect = [[], [cleaning], []]
        with patch.object(daemon.store, 'active_work', return_value={'attempts': [], 'queuedTasks': []}), \
             patch.object(daemon.store, 'has_pending_cleanup', side_effect=[True, False, False]), \
             patch('hey_my_buddy.blackboard.service.daemon.time.sleep') as sleep:
            self.assertEqual(daemon.drain(5), [])
        self.assertEqual(sleep.call_count, 2)

        foreign = {'boardId': 'remote-board', 'nodeId': 'local-node', 'taskId': 't2',
                   'attemptId': 'a2', 'generation': 1, 'status': 'running', 'stopped': False}
        daemon.node.unresolved.side_effect = None
        daemon.node.unresolved.return_value = [foreign]
        with patch.object(daemon.store, 'active_work', return_value={'attempts': [], 'queuedTasks': []}), \
             patch.object(daemon.store, 'has_pending_cleanup', return_value=False), \
             patch('hey_my_buddy.blackboard.service.daemon.time.sleep') as sleep:
            self.assertEqual(daemon.drain(5), [])
        sleep.assert_not_called()
