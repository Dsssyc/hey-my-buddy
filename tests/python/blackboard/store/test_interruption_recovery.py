"""Death is established by full identity; receipt and native recovery share settlement."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import Mock, patch

from admission import admit_execution
from support import BoardTestCase, InProcessBoard
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.blackboard.tasks import interruption
from hey_my_buddy.blackboard.service.execution_scheduler import _ExecutionObservation
from hey_my_buddy.errors import BoardError
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol import process_identity as processes
from hey_my_buddy.protocol.execution import fsync_json, RECEIPT


class CommitFailingConnection:
    """Delegate one cached SQLite connection, failing its next COMMIT once.

    ``Database.write`` holds its per-thread connection in a cache; substituting
    that entry lets the real transaction run every statement and fail exactly
    at ``connection.execute("COMMIT")``, with no product test hook.
    """

    def __init__(self, connection):
        self._connection = connection
        self.fail_commit = False
        self.statements = []

    def execute(self, sql, parameters=()):
        self.statements.append(sql)
        if self.fail_commit and sql == "COMMIT":
            self.fail_commit = False  # The fault is removed after firing once.
            raise RuntimeError("commit failed")
        return self._connection.execute(sql, parameters)

    def __getattr__(self, attribute):
        return getattr(self._connection, attribute)

IDENTITY = {'bootId': 'macos:00000000-0000-0000-0000-000000000001', 'pid': 123,
            'startedAt': 123250000, 'jobName': None}


class InterruptionRecoveryTests(BoardTestCase):
    def claimed(self, *, identity=True):
        self.case_index = getattr(self, 'case_index', 0) + 1
        board = InProcessBoard(self.directory / f'case-{self.case_index}')
        self._stack.append(board)
        client = board.client()
        task = board.submit_execution(requestId='interruption', task='work', adapter='command',
                             cwd=str(self.workdir()), argv=['echo', 'work'], expectedSeconds=1800)['task']
        claim = admit_execution(client, 'n' * 32)['claim']
        actor = {'attemptId': claim['attempt']['attemptId'], 'generation': claim['attempt']['generation'],
                 'nonce': 'n' * 32}
        native_path(board.directory / 'attempts' / task['runId'] / actor['attemptId']).mkdir(parents=True)
        if identity:
            board.call('execution_progress', {**actor, 'processIdentity': IDENTITY})
            journal = self.journal(board, actor['attemptId'])
            native_path(Path(journal['path']).parent).mkdir(parents=True, exist_ok=True)
            processes.NativeProcessJournal(Path(journal['path']), journal['binding'])
        return board, client, task, claim, actor

    @staticmethod
    def journal(board, attempt_id):
        with board.store.db.read() as connection:
            attempt = dict(board.store._attempt_row(connection, attempt_id))
        return {'path': str(processes.native_process_journal_path(interruption._directory(board.store, attempt), IDENTITY)),
                'binding': {'taskId': attempt['task_id'], 'attemptId': attempt_id, 'generation': attempt['generation']}}

    def test_identity_is_immutable_and_nonce_generation_are_authenticated(self):
        board, _, _, _, actor = self.claimed()
        board.call('execution_progress', {**actor, 'processIdentity': IDENTITY})
        for change, code in (({'nonce': 'wrong'}, 'UNAUTHORIZED'), ({'generation': 2}, 'STALE_GENERATION'),
                             ({'processIdentity': {**IDENTITY, 'pid': 456}}, 'CONFLICT')):
            with self.subTest(change=change), self.assertRaises(BoardError) as caught:
                board.call('execution_progress', {**actor, 'processIdentity': IDENTITY, **change})
            self.assertEqual(caught.exception.code, code)
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM attempt_process_identities').fetchone()[0], 1)
            self.assertEqual(interruption.read_identity(connection, actor['attemptId']), IDENTITY)

    def test_verified_windows_progress_records_the_marker_root_not_the_reporter(self):
        windows = {'pid': 301, 'startedAt': 1339247086400000000,
                   'jobName': 'Local\\HeyMyBuddy-00000000-0000-4000-8000-0000000000d1'}
        reporter = {'pid': 402, 'startedAt': 815, 'jobName': windows['jobName']}
        for stored in ('absent', 'recorded'):
            with self.subTest(stored=stored):
                board, _client, task, _claim, actor = self.claimed(identity=False)
                evidence = board.directory / 'attempts' / task['runId'] / actor['attemptId']
                fsync_json(evidence / 'spawn.marker', {'taskId': task['runId'], 'attemptId': actor['attemptId'],
                                                       'generation': 1, 'processIdentity': windows})
                if stored == 'recorded':
                    board.call('execution_progress', {**actor, 'processIdentity': windows})
                seen = []

                def verify(attempt_id, reported, root):
                    seen.append((attempt_id, reported, root))
                    return root

                board.store.execution_progress({**actor, 'processIdentity': reporter}, verify_identity=verify)
                self.assertEqual(seen, [(actor['attemptId'], reporter, windows)])
                with board.store.db.read() as connection:
                    self.assertEqual(interruption.read_identity(connection, actor['attemptId']), windows)
                self.assertTrue(board.store.execution_identity_confirmed(actor['attemptId']))

    def test_refused_progress_confirms_no_identity(self):
        board, _client, _task, _claim, actor = self.claimed(identity=False)
        reporter = {'pid': 402, 'startedAt': 815,
                    'jobName': 'Local\\HeyMyBuddy-00000000-0000-4000-8000-0000000000d2'}
        with self.assertRaises(BoardError) as caught:
            board.store.execution_progress({**actor, 'processIdentity': reporter},
                                           verify_identity=lambda *_args: None)
        self.assertEqual(caught.exception.code, 'UNAUTHORIZED')
        with board.store.db.read() as connection:
            self.assertIsNone(interruption.read_identity(connection, actor['attemptId']))
        self.assertFalse(board.store.execution_identity_confirmed(actor['attemptId']))

    def test_failed_identity_commit_does_not_confirm_the_report(self):
        board, _client, _task, _claim, actor = self.claimed(identity=False)
        windows = {'pid': 301, 'startedAt': 1339247086400000000,
                   'jobName': 'Local\\HeyMyBuddy-00000000-0000-4000-8000-0000000000d3'}
        # Substitute this thread's cached connection so the real transaction
        # fails at Database.write's own COMMIT, after every statement ran.
        with board.store.db.connect() as connection:
            proxy = CommitFailingConnection(connection)
        board.store.db._connections[(threading.get_ident(), 0)] = proxy
        proxy.fail_commit = True
        with self.assertRaises(RuntimeError):
            board.store.execution_progress({**actor, 'processIdentity': windows},
                                           verify_identity=lambda *_args: windows)
        # Both writes were issued inside the transaction; the failed COMMIT is
        # the last statement, so the failure is the commit and nothing earlier.
        issued = ' '.join(proxy.statements)
        self.assertIn('INSERT INTO attempt_process_identities', issued)
        self.assertIn('identity_confirmed_at', issued)
        self.assertEqual(proxy.statements[-1], 'COMMIT')
        with board.store.db.read() as connection:
            self.assertIsNone(interruption.read_identity(connection, actor['attemptId']))
        self.assertFalse(board.store.execution_identity_confirmed(actor['attemptId']))
        # The failed commit fences nothing: the same report, retried through
        # the service path after the fault is gone, confirms normally.
        board.call('execution_progress', {**actor, 'processIdentity': windows})
        with board.store.db.read() as connection:
            self.assertEqual(interruption.read_identity(connection, actor['attemptId']), windows)
        self.assertTrue(board.store.execution_identity_confirmed(actor['attemptId']))

    def test_normal_startup_waits_for_endpoint_without_unknown_or_reconnect_events(self):
        from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler, _RecoveredExecution
        from hey_my_buddy.protocol.run_identity import RunIdentity
        for acknowledgement in ('during-missing-read', 'after-first-wait'):
            with self.subTest(acknowledgement=acknowledgement):
                board, client, task, claim, actor = self.claimed(identity=False)
                scheduler = ExecutionScheduler(board.service, live_registry=board.live_registry)
                binding = {'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': 1}
                with board.store.db.read() as db:
                    directory = interruption._directory(board.store, board.store._attempt_row(db, actor['attemptId']))
                location = _RecoveredExecution(directory, binding, RunIdentity(
                    task_id=task['runId'], attempt_id=actor['attemptId'], generation=1, invocation_id='execution'))
                endpoint = Mock()
                endpoint.connect.side_effect = scheduler._stopping.set
                reads = []

                def publish_endpoint(*_args, **_kwargs):
                    view = client.get(runId=task['runId'])
                    self.assertNotEqual(view['attemptState'], 'uncertain')
                    reads.append(view['attemptState'])
                    if len(reads) == 1:
                        self.assertFalse(board.store.execution_identity_confirmed(actor['attemptId']))
                        if acknowledgement == 'during-missing-read':
                            # Publication and its acknowledgement can finish after
                            # open reported absence but before that read returns.
                            board.call('execution_progress', {**actor, 'processIdentity': IDENTITY, 'phase': 'executing'})
                        return None
                    return endpoint

                with patch('hey_my_buddy.blackboard.service.execution_scheduler.read_execution_endpoint',
                           side_effect=publish_endpoint), patch(
                           'hey_my_buddy.blackboard.service.execution_scheduler.inspect_process_identity',
                           return_value='alive'), patch.object(
                           scheduler, '_watch_connection', return_value=Mock(error=None)):
                    scheduler._observed[actor['attemptId']] = _ExecutionObservation(
                        task['runId'], scheduler._condition)
                    scheduler._monitor(claim, location, IDENTITY)
                self.assertEqual(len(reads), 2)
                if acknowledgement == 'after-first-wait':
                    self.assertEqual(client.get(runId=task['runId'])['attemptState'], 'starting')
                    board.call('execution_progress', {**actor, 'processIdentity': IDENTITY, 'phase': 'executing'})
                view = client.get(runId=task['runId'])
                self.assertEqual(view['attemptState'], 'executing')
                self.assertEqual(view['selectedAttempt']['ownership'], 'owned')
                self.assertEqual(view['selectedAttempt']['issues'], [])
                self.assertIsNone(view['queueReason'])
                self.assertEqual(board.store.resource_claims()[0]['state'], 'held')
                with board.store.db.read() as db:
                    events = db.execute("SELECT kind FROM events WHERE attempt_id=? AND kind IN"
                        " ('attempt.uncertain','execution.unknown','execution.connected',"
                        " 'execution.issue','execution.issue_resolved')", (actor['attemptId'],)).fetchall()
                self.assertEqual(events, [])

    def test_normal_endpoint_close_after_completion_is_quiet_but_cleanup_failures_remain_visible(self):
        board, client, task, _, actor = self.claimed()
        board.call('execution_result', {**actor, 'status': 'ok', 'result': {}, 'shutdownConfirmed': True})
        head = board.store.head()
        board.store.execution_connection(actor['attemptId'], connected=False)
        board.store.record_execution_issue(actor['attemptId'], 'connection',
                                           BoardError('EXECUTION_UNKNOWN', 'The execution endpoint is unavailable'))
        self.assertEqual(board.store.head(), head)
        self.assertEqual(client.get(runId=task['runId'])['selectedAttempt']['issues'], [])
        board.store.record_execution_issue(actor['attemptId'], 'endpoint-cleanup', OSError('cleanup failed'))
        self.assertEqual(client.get(runId=task['runId'])['selectedAttempt']['issues'][0]['stage'], 'endpoint-cleanup')

    def test_boot_changed_or_absent_execution_settles_and_releases_capacity(self):
        for observed in ('boot-changed', 'identity-absent'):
            board, client, task, _, actor = self.claimed()
            with self.subTest(observed=observed), patch.object(processes, 'inspect_process_identity', return_value=observed):
                self.assertEqual(len(board.store.recover_executions()), 1)
            view = client.get(runId=task['runId'])
            self.assertEqual(view['terminationReason'], 'interrupted')
            self.assertTrue(view['shutdownConfirmed'])
            self.assertEqual(view['interruptionEvidence']['kind'], observed)
            self.assertEqual(board.store.resource_claims(), [])

    def test_live_and_unknown_identity_keep_capacity_and_no_receipt_handoff(self):
        for observed in ('alive', 'unknown'):
            board, _, _, _, _ = self.claimed()
            with self.subTest(observed=observed), patch.object(processes, 'inspect_process_identity', return_value=observed), \
                    patch('hey_my_buddy.protocol.execution.read_execution_receipt') as read:
                self.assertEqual(board.store.recover_executions(), [])
                read.assert_not_called()
            self.assertEqual(board.store.capacity_report()['totalActive'], 1)

    def test_startup_keeps_a_live_execution_uncertain_and_accepts_its_result(self):
        board, client, task, _, actor = self.claimed()
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
        self.assertEqual(client.get(runId=task['runId'])['attemptState'], 'uncertain')
        board.call('execution_result', {**actor, 'status': 'ok', 'result': {'finalText': 'done'},
                                       'shutdownConfirmed': True})
        self.assertEqual(client.get(runId=task['runId'])['state'], 'completed')

    def test_replaying_progress_preserves_restart_wait_and_attempt_revision(self):
        board, client, task, _, actor = self.claimed()
        activity = {'phase': 'tool-running', 'observedAt': '2026-10-16T00:00:00Z', 'eventSeq': 1}
        progress = {**actor, 'processIdentity': IDENTITY,
                    'data': {'activity': activity, 'waitingReason': None, 'waitingReasonSeq': 1}}
        self.assertEqual(board.call('execution_progress', progress)['activity'], 'recorded')
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
        head = board.store.head()
        with board.store.db.read() as db:
            before = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'attempt-uncertain-after-restart')

        with patch.object(board.store, 'now', return_value='2099-01-01T00:00:00Z'):
            replay = board.call('execution_progress', progress)

        self.assertEqual(replay, {'recorded': True, 'head': head, 'activity': 'unchanged'})
        self.assertEqual(board.store.head(), head)
        with board.store.db.read() as db:
            after = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual(after['updated_at'], before['updated_at'])
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'attempt-uncertain-after-restart')

    def test_replaying_startup_acknowledgement_is_idempotent_before_and_after_restart(self):
        board, client, task, _, actor = self.claimed(identity=False)
        startup = {**actor, 'processIdentity': IDENTITY, 'phase': 'executing'}
        self.assertTrue(board.call('execution_progress', startup)['recorded'])
        head_executing = board.store.head()
        with board.store.db.read() as db:
            confirmed = board.store._attempt_row(db, actor['attemptId'])
        with patch.object(board.store, 'now', return_value='2099-01-01T00:00:00Z'):
            replay_executing = board.call('execution_progress', startup)
        self.assertEqual(replay_executing['head'], head_executing)
        self.assertEqual(board.store.head(), head_executing)
        with board.store.db.read() as db:
            after_executing = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(after_executing['revision'], confirmed['revision'])
        self.assertEqual(after_executing['updated_at'], confirmed['updated_at'])

        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
        head_uncertain = board.store.head()
        with board.store.db.read() as db:
            uncertain = board.store._attempt_row(db, actor['attemptId'])
        with patch.object(board.store, 'now', return_value='2099-01-02T00:00:00Z'):
            replay_uncertain = board.call('execution_progress', startup)
        self.assertEqual(replay_uncertain['head'], head_uncertain)
        self.assertEqual(board.store.head(), head_uncertain)
        with board.store.db.read() as db:
            after_uncertain = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(after_uncertain['revision'], uncertain['revision'])
        self.assertEqual(after_uncertain['updated_at'], uncertain['updated_at'])
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'attempt-uncertain-after-restart')

        non_startup = board.call('execution_progress',
                                 {**actor, 'processIdentity': IDENTITY, 'phase': 'tool-running'})
        self.assertGreater(non_startup['head'], head_uncertain)
        events = client.read_events(after=head_uncertain)['events']
        self.assertEqual([(event['kind'], event['payload']['phase']) for event in events],
                         [('attempt.progress', 'tool-running')])

    def test_replaying_nonempty_waiting_reason_preserves_connection_reasons_until_reconnected(self):
        waiting = {'code': 'router-input-unknown', 'params': {}}
        for mode, expected_reason in (('restart', 'attempt-uncertain-after-restart'),
                                      ('disconnect', 'execution-connection-unknown')):
            with self.subTest(mode=mode):
                board, client, task, _, actor = self.claimed()
                payload = {**actor, 'data': {'waitingReason': waiting, 'waitingReasonSeq': 1}}
                board.call('execution_progress', payload)
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')
                if mode == 'restart':
                    with patch.object(processes, 'inspect_process_identity', return_value='alive'):
                        self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
                else:
                    self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
                head = board.store.head()
                with board.store.db.read() as db:
                    before = board.store._attempt_row(db, actor['attemptId'])
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], expected_reason)

                with patch.object(board.store, 'now', return_value='2099-01-03T00:00:00Z'):
                    replay = board.call('execution_progress', payload)
                self.assertEqual(replay, {'recorded': True, 'head': head, 'activity': None})
                self.assertEqual(board.store.head(), head)
                with board.store.db.read() as db:
                    after = board.store._attempt_row(db, actor['attemptId'])
                self.assertEqual(after['revision'], before['revision'])
                self.assertEqual(after['updated_at'], before['updated_at'])
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], expected_reason)

                self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=True))
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')

    def test_receipt_reception_clears_waiting_reason_regardless_of_reconnect_order(self):
        from support import publish_result_receipt

        waiting = {'code': 'router-input-unknown', 'params': {}}
        for order in ('reconnect-then-receipt', 'receipt-then-reconnect'):
            with self.subTest(order=order):
                board, client, task, _, actor = self.claimed()
                board.call('execution_progress', {**actor, 'data': {'waitingReason': waiting,
                                                                    'waitingReasonSeq': 1}})
                self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
                reference = publish_result_receipt(board.directory, {
                    **actor, 'status': 'ok', 'shutdownConfirmed': True, 'result': {'text': 'done'}})
                if order == 'reconnect-then-receipt':
                    self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=True))
                    self.assertEqual(board.call('execution_result', reference), {'received': True})
                else:
                    self.assertEqual(board.call('execution_result', reference), {'received': True})
                    self.assertFalse(board.store.execution_connection(actor['attemptId'], connected=True))
                view = client.get(runId=task['runId'])
                self.assertEqual(view['attemptState'], 'finalizing')
                self.assertIsNone(view['queueReason'])

    def test_unconfirmed_result_commit_clears_waiting_facts_without_a_connection_reason(self):
        board, client, task, _, actor = self.claimed()
        # A live wait and an unknown probe are legal while the attempt holds no
        # result; committing one must settle both without inventing a restart.
        with board.store.db.write() as db:
            db.execute("UPDATE attempts SET probe_unknown=1, waiting_reason='router-input-unknown'"
                       " WHERE attempt_id=?", (actor['attemptId'],))
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')
        board.store.execution_result({**actor, 'status': 'ok', 'result': {'finalText': 'unconfirmed'},
                                      'shutdownConfirmed': False},
                                     stop_evidence={'kind': 'identity-absent', 'native': 'journal'})
        with board.store.db.read() as db:
            row = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((row['execution_state'], row['connection_reason'], row['probe_unknown'],
                          row['waiting_reason'], row['result_json'] is not None),
                         ('uncertain', None, 0, None, True))
        view = client.get(runId=task['runId'])
        self.assertEqual(view['state'], 'reconciliation-needed')
        self.assertIsNone(view['queueReason'])

    def test_probe_unknown_survives_disconnect_and_reconnect_until_a_ready_probe(self):
        unknown_probe = {'harness': 'codex', 'status': 'unknown',
                         'lastProbe': {'status': 'unknown'}}
        ready_probe = {'harness': 'codex', 'status': 'ready',
                       'lastProbe': {'status': 'complete'}}
        for cleared in (False, True):
            with self.subTest(cleared=cleared):
                board, client, task, _, actor = self.claimed()
                with board.store.db.write() as db:
                    db.execute("UPDATE attempts SET model_harness='codex' WHERE attempt_id=?", (actor['attemptId'],))
                with patch.object(board.service.harnesses, 'refresh', return_value=unknown_probe):
                    board.call('harness_prepare', {**actor, 'commandId': f'unknown-probe-{cleared}'})
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'harness-probe-unknown')
                if cleared:
                    with patch.object(board.service.harnesses, 'refresh', return_value=ready_probe):
                        board.call('harness_prepare', {**actor, 'commandId': f'ready-probe-{cleared}'})
                    self.assertIsNone(client.get(runId=task['runId'])['queueReason'])
                # The connection reason names the disconnect while it lasts; the
                # probe flag outlives it on the attempt row.
                self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'execution-connection-unknown')
                self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=True))
                self.assertEqual(client.get(runId=task['runId'])['queueReason'],
                                 None if cleared else 'harness-probe-unknown')

    def test_first_disconnect_after_restart_flips_the_connection_reason_once(self):
        board, client, task, _, actor = self.claimed()
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'attempt-uncertain-after-restart')
        head = board.store.head()
        with board.store.db.read() as db:
            before = board.store._attempt_row(db, actor['attemptId'])
        self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
        view = client.get(runId=task['runId'])
        self.assertEqual(view['queueReason'], 'execution-connection-unknown')
        self.assertEqual(view['selectedAttempt']['ownership'], 'uncertain')
        self.assertGreater(board.store.head(), head)
        with board.store.db.read() as db:
            after = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(after['revision'], before['revision'] + 1)
        # The same failed probe is idempotent: no second event, no second bump.
        replay_head = board.store.head()
        self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
        self.assertEqual(board.store.head(), replay_head)
        with board.store.db.read() as db:
            replay = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual(replay['revision'], after['revision'])
        self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=True))
        self.assertIsNone(client.get(runId=task['runId'])['queueReason'])

    def test_waiting_reasons_arriving_while_uncertain_land_on_the_attempt_row(self):
        waiting = {'code': 'router-input-unknown', 'params': {}}
        for mode, expected_reason in (('restart', 'attempt-uncertain-after-restart'),
                                      ('disconnect', 'execution-connection-unknown')):
            with self.subTest(mode=mode):
                board, client, task, _, actor = self.claimed()
                if mode == 'restart':
                    with patch.object(processes, 'inspect_process_identity', return_value='alive'):
                        self.assertEqual(board.store.reconcile_startup()['uncertain'], 1)
                else:
                    self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=False))
                head = board.store.head()
                # A wait recorded while the connection is unresolved changes no
                # connection fact and appends its own event.
                board.call('execution_progress', {**actor, 'data': {'waitingReason': waiting,
                                                                    'waitingReasonSeq': 1}})
                self.assertEqual(board.store.head(), head + 1)
                with board.store.db.read() as db:
                    attempt = board.store._attempt_row(db, actor['attemptId'])
                self.assertEqual(attempt['waiting_reason'], 'router-input-unknown')
                self.assertEqual(attempt['connection_reason'], expected_reason)
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], expected_reason)
                # Clearing the wait is the same honest row update.
                board.call('execution_progress', {**actor, 'data': {'waitingReason': None,
                                                                    'waitingReasonSeq': 2}})
                with board.store.db.read() as db:
                    attempt = board.store._attempt_row(db, actor['attemptId'])
                self.assertIsNone(attempt['waiting_reason'])
                self.assertEqual(attempt['connection_reason'], expected_reason)
                # After a reconnect the last recorded wait reappears unaided.
                board.call('execution_progress', {**actor, 'data': {'waitingReason': waiting,
                                                                    'waitingReasonSeq': 3}})
                self.assertTrue(board.store.execution_connection(actor['attemptId'], connected=True))
                self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')

    def test_waiting_hints_require_their_paired_sequence(self):
        board, _, _, _, actor = self.claimed()
        waiting = {'code': 'router-input-unknown', 'params': {}}
        for data in ({'waitingReason': waiting},
                     {'waitingReasonSeq': 1},
                     {'waitingReason': None, 'waitingReasonSeq': True},
                     {'waitingReason': None, 'waitingReasonSeq': 0},
                     {'waitingReason': waiting, 'waitingReasonSeq': '1'},
                     {'waitingReason': None, 'waitingReasonSeq': 1.5},
                     {'waitingReason': waiting, 'waitingReasonSeq': 2**63},
                     {'waitingReason': waiting, 'waitingReasonSeq': None}):
            with self.subTest(data=data), self.assertRaises(BoardError) as caught:
                board.call('execution_progress', {**actor, 'data': data})
            self.assertEqual(caught.exception.code, 'INVALID_ARGUMENT')
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 0))

    def test_waiting_hint_sequences_advance_monotonically_and_ignore_old_ones(self):
        board, client, task, _, actor = self.claimed()
        waiting = {'code': 'router-input-unknown', 'params': {}}

        def hint(reason, seq):
            return board.call('execution_progress', {**actor, 'data': {
                'waitingReason': reason, 'waitingReasonSeq': seq}})

        head = board.store.head()
        hint(waiting, 2)
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']),
                         ('router-input-unknown', 2))
        self.assertEqual(board.store.head(), head + 1)
        # An unchanged confirmation with a newer sequence advances the barrier
        # without a second event: the budget observation's wake fact.
        head = board.store.head()
        hint(None, 5)
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 5))
        self.assertEqual(board.store.head(), head + 1)
        head = board.store.head()
        hint(None, 6)
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 6))
        self.assertEqual(board.store.head(), head)
        # A late replay of an older dispatch never rewrites the cleared wait.
        self.assertTrue(hint(waiting, 5)['recorded'])
        self.assertTrue(hint(waiting, 1)['recorded'])
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 6))
        self.assertEqual(board.store.head(), head)
        self.assertIsNone(client.get(runId=task['runId'])['queueReason'])

    def test_an_out_of_order_clear_keeps_a_late_old_waiting_hint_from_reviving_the_wait(self):
        from support import publish_result_receipt

        board, client, task, _, actor = self.claimed()
        waiting = {'code': 'router-input-unknown', 'params': {}}
        # The higher-sequence clear lands first; the older in-flight wait replay
        # of a dispatch_uncertain redelivery arrives afterwards.
        board.call('execution_progress', {**actor, 'data': {'waitingReason': waiting,
                                                             'waitingReasonSeq': 3}})
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')
        board.call('execution_progress', {**actor, 'data': {'waitingReason': None,
                                                             'waitingReasonSeq': 4}})
        self.assertIsNone(client.get(runId=task['runId'])['queueReason'])
        board.call('execution_progress', {**actor, 'data': {'waitingReason': waiting,
                                                             'waitingReasonSeq': 3}})
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 4))
        self.assertIsNone(client.get(runId=task['runId'])['queueReason'])
        # After the receipt is received no waiting hint is accepted at all, so
        # an even later replay cannot revive the wait either.
        reference = publish_result_receipt(board.directory, {
            **actor, 'status': 'ok', 'shutdownConfirmed': True, 'result': {'text': 'done'}})
        self.assertEqual(board.call('execution_result', reference), {'received': True})
        self.assertTrue(board.call('execution_progress', {**actor, 'data': {
            'waitingReason': waiting, 'waitingReasonSeq': 9}})['recorded'])
        with board.store.db.read() as db:
            attempt = board.store._attempt_row(db, actor['attemptId'])
        self.assertEqual((attempt['waiting_reason'], attempt['waiting_hint_seq']), (None, 4))

    def test_authenticated_reconnection_restores_ownership_claims_and_waiting_reason_once(self):
        board, client, task, _, actor = self.claimed()
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            board.store.reconcile_startup()
        self.assertEqual(board.store.resource_claims()[0]['state'], 'retained')
        board.store.execution_connection(actor['attemptId'], connected=True)
        view = client.get(runId=task['runId'])
        self.assertEqual(view['attemptState'], 'executing')
        self.assertEqual(view['selectedAttempt']['ownership'], 'owned')
        self.assertIsNone(view['queueReason'])
        self.assertEqual(board.store.resource_claims()[0]['state'], 'held')
        head = board.store.head()
        board.store.execution_connection(actor['attemptId'], connected=True)
        self.assertEqual(board.store.head(), head)
        board.store.execution_connection(actor['attemptId'], connected=False)
        view = client.get(runId=task['runId'])
        self.assertEqual(view['attemptState'], 'uncertain')
        self.assertEqual(view['selectedAttempt']['ownership'], 'uncertain')
        self.assertEqual(board.store.resource_claims()[0]['state'], 'retained')
        board.call('execution_progress', {**actor, 'data': {'waitingReason':
                   {'code': 'router-input-unknown', 'params': {}}, 'waitingReasonSeq': 1}})
        board.store.execution_connection(actor['attemptId'], connected=True)
        self.assertEqual(client.get(runId=task['runId'])['queueReason'], 'router-input-unknown')

    def test_receipt_is_used_before_native_journal_and_commits_through_result(self):
        board, client, task, claim, actor = self.claimed()
        with board.store.db.read() as connection:
            attempt = dict(board.store._attempt_row(connection, actor['attemptId']))
        root = interruption._directory(board.store, attempt)
        receipt = {'version': 2, 'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': actor['generation'],
                   'createdAt': board.store.now(),
                   'report': {'status': 'ok', 'result': {'finalText': 'durable'}, 'shutdownConfirmed': True}}
        fsync_json(root / RECEIPT, receipt)
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch.object(processes, 'read_native_process_journal') as journal:
            response = board.store.recover_executions(actor['attemptId'])
            self.assertEqual(len(response), 1)
            journal.assert_not_called()
        self.assertEqual(client.result(runId=task['runId'])['result'], {'finalText': 'durable'})
        with board.store.db.read() as connection:
            self.assertIsNone(connection.execute("SELECT kind FROM commands WHERE kind='execution.result'").fetchone())
        self.assertEqual(board.store.recover_executions(), [])

    def test_credentials_are_cleaned_by_service_after_complete_stop_on_each_exit_path(self):
        for exit_path in ('delivered', 'crashed', 'forced'):
            with self.subTest(exit_path=exit_path):
                board, client, task, _, actor = self.claimed()
                root = Path(self.journal(board, actor['attemptId'])['path']).parent
                credential = root / 'agent-credential.json'
                native_path(credential).write_text('private fixture')
                if exit_path == 'delivered':
                    board.call('execution_result', {**actor, 'status': 'ok', 'shutdownConfirmed': True})
                elif exit_path == 'forced':
                    client.cancel(runId=task['runId'])
                    board.store.record_execution_deadline(actor['attemptId'], 'forced-stop')
                with patch.object(processes, 'inspect_process_identity', return_value='alive'):
                    board.store.recover_executions()
                self.assertTrue(native_path(credential).exists(), 'execution identity still exists')
                with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
                    board.store.recover_executions()
                self.assertTrue(client.get(runId=task['runId'])['shutdownConfirmed'])
                self.assertFalse(native_path(credential).exists())
                with board.store.db.read() as connection:
                    self.assertFalse(board.store._attempt_row(connection, actor['attemptId'])['cleanup_pending'])

    def test_native_stop_unknown_keeps_credentials_until_complete_proof_arrives(self):
        board, client, task, _, actor = self.claimed()
        root = Path(self.journal(board, actor['attemptId'])['path']).parent
        credential = root / 'agent-credential.json'
        native_path(credential).write_text('private fixture')
        startup = root / 'execution-start.json'
        fsync_json(startup, {'claim': {'agentCredential': 'private fixture'}})
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch.object(interruption, '_stop_native', return_value=(False, None)):
            board.store.recover_executions()
        self.assertFalse(client.get(runId=task['runId'])['shutdownConfirmed'])
        self.assertTrue(native_path(credential).exists())
        self.assertTrue(native_path(startup).exists())
        with board.store.db.read() as connection:
            self.assertTrue(board.store._attempt_row(connection, actor['attemptId'])['cleanup_pending'])
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            board.store.recover_executions()
        self.assertTrue(client.get(runId=task['runId'])['shutdownConfirmed'])
        self.assertFalse(native_path(credential).exists())
        self.assertFalse(native_path(startup).exists())

    def test_credential_cleanup_failure_is_visible_and_retried_without_losing_receipt(self):
        board, client, task, _, actor = self.claimed()
        root = Path(self.journal(board, actor['attemptId'])['path']).parent
        credential = root / 'agent-credential.json'
        native_path(credential).write_text('private fixture')
        receipt = {'version': 2, 'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': actor['generation'],
                   'createdAt': board.store.now(), 'report': {'status': 'ok', 'shutdownConfirmed': True}}
        fsync_json(root / RECEIPT, receipt)
        original = native_path(root / RECEIPT).read_bytes()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch('hey_my_buddy.private_dirs.cleanup_attempt_credentials', side_effect=OSError('remove denied')):
            board.store.recover_executions()
        issues = client.get(runId=task['runId'])['selectedAttempt']['issues']
        self.assertTrue(any(issue['stage'] == 'credential-cleanup' and 'remove denied' in issue['message']
                            for issue in issues), issues)
        self.assertTrue(native_path(credential).exists())
        self.assertEqual(native_path(root / RECEIPT).read_bytes(), original)
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            board.store.recover_executions()
        self.assertFalse(native_path(credential).exists())
        self.assertEqual(native_path(root / RECEIPT).read_bytes(), original)
        self.assertFalse(client.get(runId=task['runId'])['selectedAttempt']['issues'])

    def test_failed_recovery_commit_retains_exact_receipt_and_credentials(self):
        board, client, task, _, actor = self.claimed()
        root = Path(self.journal(board, actor['attemptId'])['path']).parent
        credential = root / 'agent-credential.json'
        native_path(credential).write_text('private fixture')
        receipt = {'version': 2, 'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': actor['generation'],
                   'createdAt': board.store.now(), 'report': {'status': 'ok', 'shutdownConfirmed': True}}
        fsync_json(root / RECEIPT, receipt)
        original = native_path(root / RECEIPT).read_bytes()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch.object(board.store, 'execution_result', side_effect=RuntimeError('commit failed')):
            self.assertEqual(board.store.recover_executions(), [])
        self.assertEqual(native_path(root / RECEIPT).read_bytes(), original)
        self.assertTrue(native_path(credential).exists())
        self.assertTrue(any(issue['stage'] == 'recovery' for issue in
                            client.get(runId=task['runId'])['selectedAttempt']['issues']))
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
        self.assertEqual(native_path(root / RECEIPT).read_bytes(), original)
        self.assertFalse(native_path(credential).exists())

    def test_unknown_connection_logs_diagnostics_and_deduplicates_a_stable_issue(self):
        from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
        board, client, task, _, actor = self.claimed()
        scheduler = ExecutionScheduler(board.service, live_registry=board.live_registry)
        with self.assertLogs(level='WARNING') as logs:
            scheduler._unknown(actor['attemptId'], BoardError('LIVE_UNAVAILABLE', 'connect failed',
                io_kind='permission_denied', raw_os_error=13, io_operation='connect', connectionId=1, cause='first'))
            head = board.store.head()
            scheduler._unknown(actor['attemptId'], BoardError('LIVE_UNAVAILABLE', 'connect failed again',
                io_kind='permission_denied', raw_os_error=13, io_operation='connect', connectionId=2, cause='second'))
        self.assertEqual(board.store.head(), head)
        issue = client.get(runId=task['runId'])['selectedAttempt']['issues'][0]
        self.assertEqual(issue['code'], 'EXECUTION_UNKNOWN')
        self.assertEqual(issue['message'], 'The execution connection is unavailable')
        for field in ('io_kind', 'raw_os_error', 'io_operation', 'connectionId', 'first', 'second'):
            self.assertIn(field, '\n'.join(logs.output))
        self.assertFalse(client.get(runId=task['runId'])['shutdownConfirmed'])

    def test_refused_receipt_is_never_replayed_and_settles_failed_with_released_capacity(self):
        from hey_my_buddy.buddy.runtime.receipts import deliver_receipt
        board, client, task, _, actor = self.claimed()
        directory = Path(self.journal(board, actor['attemptId'])['path']).parent
        binding = {'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': actor['generation']}
        receipt = {'version': 2, **binding, 'createdAt': board.store.now(),
                   'report': {'status': 'invalid-status', 'shutdownConfirmed': True}}
        fsync_json(directory / RECEIPT, receipt)
        original = native_path(directory / RECEIPT).read_bytes()
        self.assertEqual(board.store.capacity_report()['totalActive'], 1)
        self.assertFalse(deliver_receipt(client, receipt, directory, nonce=actor['nonce']))
        refusal = {'code': 'INVALID_ARGUMENT', 'message': "status must be 'ok', 'failed' or 'cancelled'"}
        self.assertFalse(native_path(directory / 'result-delivery.json').exists())
        # A rejection records no stop proof. Until the root is absent it still
        # owns capacity; recovery must not replay its invalid report afterwards.
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            self.assertEqual(board.store.recover_executions(), [])
        self.assertEqual(board.store.capacity_report()['totalActive'], 1)
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
             patch.object(board.store, 'execution_result', wraps=board.store.execution_result) as commit:
            self.assertEqual(len(board.store.recover_executions()), 1)
        self.assertEqual(commit.call_count, 1)
        self.assertEqual(commit.call_args.args[0]['status'], 'failed')
        view = client.get(runId=task['runId'])
        self.assertEqual(view['state'], 'failed')
        self.assertEqual(view['selectedAttempt']['result']['result']['receiptRejection'], refusal)
        self.assertNotIn('microTaskError', view['selectedAttempt']['result']['result'])
        self.assertIn('INVALID_ARGUMENT', view['selectedAttempt']['result']['error'])
        self.assertIn(refusal['message'], view['selectedAttempt']['result']['error'])
        self.assertTrue(view['shutdownConfirmed'])
        self.assertEqual(board.store.capacity_report()['totalActive'], 0)
        self.assertEqual(native_path(directory / RECEIPT).read_bytes(), original)

    def test_unchanged_progress_notifies_observer_without_creating_an_event(self):
        board, _, _, _, actor = self.claimed()
        scheduler = Mock()
        board.service.execution_scheduler = scheduler
        head = board.store.head()
        response = board.call('execution_progress', {**actor, 'data': {'waitingReason': None,
                                                                       'waitingReasonSeq': 1}})
        self.assertTrue(response['recorded'])
        self.assertEqual(board.store.head(), head)
        scheduler.wake_attempt.assert_called_once_with(actor['attemptId'])

    def test_no_receipt_preserves_the_persisted_stop_reason(self):
        for initiator, expected in (('console', 'console-stop'), ('service', 'service-stop'),
                                    ('unknown', 'unknown-stop')):
            board, client, task, _, actor = self.claimed()
            client.cancel(runId=task['runId'])
            with board.store.db.write() as connection:
                connection.execute('UPDATE attempts SET stop_initiator=? WHERE attempt_id=?', (initiator, actor['attemptId']))
            with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
                board.store.recover_executions()
            view = client.get(runId=task['runId'])
            self.assertEqual(view['terminationReason'], expected)
            self.assertEqual(view['state'], 'cancelled')
            self.assertTrue(view['shutdownConfirmed'])

    def test_missing_spawn_intent_after_restart_proves_no_process_was_created(self):
        board, client, task, _, actor = self.claimed(identity=False)
        # A live creator may be between admission and intent publication.
        self.assertEqual(board.store.recover_executions(), [])
        self.assertEqual(board.store.capacity_report()['totalActive'], 1)
        self.assertEqual(board.store.reconcile_startup()['interrupted'], 1)
        view = client.get(runId=task['runId'])
        self.assertEqual(view['attemptState'], 'finished')
        self.assertTrue(view['shutdownConfirmed'])
        self.assertEqual(board.store.capacity_report()['totalActive'], 0)
        event = [event for event in board.store.events_read({'limit': 200})['events']
                 if event['kind'] == 'attempt.released'][0]
        self.assertEqual(event['payload']['releaseEvidence'], 'processCreated=false')
        self.assertEqual(event['payload']['reason'],
                         {'code': 'execution-process-not-created', 'params': {}})

    def test_written_intent_without_identity_cannot_be_guessed_from_elapsed_time(self):
        board, _, task, _, actor = self.claimed(identity=False)
        fsync_json(board.directory / 'attempts' / task['runId'] / actor['attemptId'] / 'spawn.intent',
                   {'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': 1})
        self.assertEqual(board.store.reconcile_startup()['interrupted'], 0)
        self.assertEqual(board.store.capacity_report()['totalActive'], 1)

    def test_missing_journal_settles_without_claiming_native_shutdown(self):
        board, client, task, _, actor = self.claimed()
        native_path(Path(self.journal(board, actor['attemptId'])['path'])).unlink()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
        view = client.get(runId=task['runId'])
        self.assertFalse(view['shutdownConfirmed'])
        self.assertEqual(view['terminationReason'], 'interrupted')
        self.assertTrue(board.store.resource_claims())

    def test_finished_interruption_can_gain_native_stop_proof(self):
        board, client, task, _, actor = self.claimed()
        attempt_id = actor['attemptId']
        journal = self.journal(board, attempt_id)
        native_path(Path(journal['path'])).unlink()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
            original = client.result(runId=task['runId'])['selectedAttempt']['result']
            self.assertFalse(original['shutdownConfirmed'])
            with board.store.db.write() as connection:
                connection.execute("UPDATE attempts SET execution_state='finished',cleanup_pending=0,"
                                   "connection_reason=NULL,probe_unknown=0,waiting_reason=NULL WHERE attempt_id=?",
                                   (attempt_id,))
            self.assertEqual(board.store.recover_executions(), [])
            self.assertFalse(client.get(runId=task['runId'])['shutdownConfirmed'])
            processes.NativeProcessJournal(Path(journal['path']), journal['binding'])
            self.assert_idempotently_confirmed(board, client, task, actor, original, state='failed')

    def test_superseded_attempt_records_stop_without_settling_the_new_generation(self):
        board, _, task, _, actor = self.claimed()
        attempt_id, task_id = actor['attemptId'], task['runId']
        journal = self.journal(board, attempt_id)
        native_path(Path(journal['path'])).unlink()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
        with board.store.db.write() as connection:
            original = json.loads(board.store._attempt_row(connection, attempt_id)['result_json'])
            connection.execute("UPDATE attempts SET execution_state='finished',connection_reason=NULL,"
                               "probe_unknown=0,waiting_reason=NULL WHERE attempt_id=?", (attempt_id,))
            connection.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,"
                               " created_at,updated_at) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),?,?,?,?,?,?,?,?)",
                               ('new-generation', task_id, 2, 'fixture', 'executing', 'command',
                                board.store.now(), board.store.now()))
            connection.execute("UPDATE tasks SET state='running',active_attempt_id=?,selected_attempt_id=? WHERE task_id=?",
                               ('new-generation', 'new-generation', task_id))
            original_task = dict(board.store._task_row(connection, {'runId': task_id}))
        processes.NativeProcessJournal(Path(journal['path']), journal['binding'])
        with (
            patch.object(processes, 'inspect_process_identity', return_value='identity-absent'),
            patch.object(board.store.workflow, 'seal_interrupted_turn') as seal,
        ):
            self.assertEqual(len(board.store.recover_executions(attempt_id)), 1)
            seal.assert_not_called()
        with board.store.db.read() as connection:
            self.assertEqual(dict(board.store._task_row(connection, {'runId': task_id})), original_task)
            attempt = board.store._attempt_row(connection, attempt_id)
            self.assertEqual(json.loads(attempt['result_json']), {**original, 'shutdownConfirmed': True})
            self.assertIsNotNone(connection.execute("SELECT 1 FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                                    (attempt_id,)).fetchone())
        self.assertEqual(board.store.resource_claims(), [])
        head = board.store.head()
        self.assertEqual(board.store.recover_executions(attempt_id), [])
        self.assertEqual(board.store.head(), head)

    def assert_idempotently_confirmed(self, board, client, task, actor, original, *, state):
        self.assertEqual(len(board.store.recover_executions()), 1)
        final = client.get(runId=task['runId'])
        self.assertEqual(final['state'], state)
        self.assertEqual(final['attemptState'], 'finished')
        self.assertTrue(final['shutdownConfirmed'])
        self.assertEqual(board.store.resource_claims(), [])
        payload = client.result(runId=task['runId'])['selectedAttempt']['result']
        self.assertEqual(payload, {**original, 'shutdownConfirmed': True})
        self.assertIsNotNone(final['selectedAttempt']['shutdownEvidence'])
        head = board.store.head()
        self.assertEqual(board.store.recover_executions(), [])
        self.assertEqual(board.store.head(), head)

    def test_partial_native_journal_can_gain_proof_on_the_next_recovery(self):
        board, client, task, _, actor = self.claimed()
        journal = self.journal(board, actor['attemptId'])
        native = {**IDENTITY, 'pid': 456}
        fsync_json(Path(journal['path']), {'binding': journal['binding'], 'pending': ['a' * 32],
                                          'identities': [native]})
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch.object(processes, 'stop_orphan_process', return_value='orphan-stopped'):
            self.assertEqual(len(board.store.recover_executions()), 1)
            first = client.result(runId=task['runId'])['selectedAttempt']['result']
            self.assertFalse(first['shutdownConfirmed'])
            self.assertTrue(board.store.resource_claims())
            fsync_json(Path(journal['path']), {'binding': journal['binding'], 'pending': [], 'identities': [native]})
            self.assert_idempotently_confirmed(board, client, task, actor, first, state='failed')
        with board.store.db.read() as db:
            stored = db.execute('SELECT evidence_kind FROM attempt_interruptions WHERE attempt_id=?',
                                (actor['attemptId'],)).fetchone()[0]
        self.assertEqual(stored, first['result']['interruptionEvidence']['kind'])
        self.assertEqual(client.get(runId=task['runId'])['selectedAttempt']['shutdownEvidence']['kind'], 'orphan-stopped')

    def test_bad_receipt_is_visible_once_and_does_not_block_startup_or_later_attempts(self):
        cases = (
            ('json', '{bad json', 'INVALID_ARGUMENT'),
            ('shape', {'wrong': 'envelope'}, 'INVALID_ARGUMENT'),
            ('binding', {'bindingMismatch': True}, 'INVALID_ARGUMENT'),
            ('result', {'status': 'not-a-status'}, 'INVALID_ARGUMENT'),
            ('artifacts', {'status': 'ok', 'artifacts': [{'location': str(self.directory / 'missing')}],
                           'shutdownConfirmed': True}, 'ARTIFACT_MISSING'),
            ('limit', {'status': 'ok', 'artifacts': [{}] * 101}, 'INVALID_ARGUMENT'),
        )
        for name, bad, code in cases:
            with self.subTest(case=name):
                board, client, task, _, actor = self.claimed()
                good_task = board.submit_execution(requestId='later', task='later', adapter='command',
                    cwd=str(self.workdir(name + '-later')), argv=['echo', 'later'], expectedSeconds=1800)['task']
                good = admit_execution(client, 'g' * 32)['claim']
                good_actor = {'attemptId': good['attempt']['attemptId'], 'generation': 1, 'nonce': 'g' * 32}
                board.call('execution_progress', {**good_actor, 'processIdentity': IDENTITY})
                with board.store.db.read() as db:
                    attempt = dict(board.store._attempt_row(db, actor['attemptId']))
                    later = dict(board.store._attempt_row(db, good_actor['attemptId']))
                envelope = {'version': 2, 'taskId': task['runId'], 'attemptId': actor['attemptId'], 'generation': 1,
                            'createdAt': board.store.now(),
                            'report': {'status': 'ok', 'result': {'native': name}, 'shutdownConfirmed': True}}
                if name == 'shape':
                    envelope = bad
                elif name == 'binding':
                    envelope['attemptId'] = 'different-attempt'
                elif name != 'json':
                    envelope['report'] = bad
                path = interruption._directory(board.store, attempt) / RECEIPT
                fsync_json(path, envelope)
                if name == 'json':
                    native_path(path).write_text(bad, encoding="utf-8", newline="\n")
                later_root = interruption._directory(board.store, later)
                native_path(later_root).mkdir(parents=True)
                fsync_json(later_root / RECEIPT, {
                    'version': 2, 'taskId': good_task['runId'], 'attemptId': good_actor['attemptId'], 'generation': 1,
                    'createdAt': board.store.now(),
                    'report': {'status': 'ok', 'result': {'native': 'later'}, 'shutdownConfirmed': True}})
                with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
                    self.assertEqual(board.store.reconcile_startup()['interrupted'], 2)
                    self.assertEqual(client.get(runId=good_task['runId'])['state'], 'completed')
                    result = client.get(runId=task['runId'])['selectedAttempt']['result']
                    self.assertEqual(result['status'], 'failed')
                    marker = 'microTaskError' if name == 'artifacts' else 'receiptRejection'
                    self.assertEqual(result['result'][marker]['code'], code)
                    self.assertNotIn('receiptRejection' if name == 'artifacts' else 'microTaskError', result['result'])
                    head = board.store.head()
                    self.assertEqual(board.store.recover_executions(), [])
                    self.assertEqual(board.store.head(), head)
                    board.store.reconcile_startup()
                    self.assertEqual(board.store.head(), head)

    def test_service_deadline_reason_is_a_durable_attempt_fact(self):
        board, client, task, _, actor = self.claimed()
        first = board.store.record_execution_deadline(actor['attemptId'], 'service-stop')
        second = board.store.record_execution_deadline(actor['attemptId'], 'forced-stop')
        self.assertEqual(first, second)
        with board.store.db.write() as db:
            db.execute("DELETE FROM events WHERE kind='execution.deadline'")
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            board.store.recover_executions()
        view = client.get(runId=task['runId'])
        self.assertEqual(view['terminationReason'], 'service-stop')
        self.assertEqual(view['selectedAttempt']['forceReason'], 'service-stop')

    def test_unsettled_recovery_retains_startup_credentials_with_a_bad_receipt(self):
        from hey_my_buddy.protocol.execution import STARTUP, LIVE
        board, client, task, _, actor = self.claimed()
        with board.store.db.read() as db:
            attempt = dict(board.store._attempt_row(db, actor['attemptId']))
        directory = interruption._directory(board.store, attempt)
        fsync_json(directory / STARTUP, {'nonce': 'private nonce'})
        fsync_json(directory / LIVE, {'token': 'private token'})
        fsync_json(directory / RECEIPT, {'bad': 'receipt'})
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
             patch.object(interruption, '_stop_native', return_value=(False, None)):
            board.store.recover_executions()
        self.assertTrue(native_path(directory / STARTUP).exists())
        # A failed endpoint reap keeps the sole cleanup credential for retry.
        self.assertTrue(native_path(directory / LIVE).exists())
        self.assertTrue(native_path(directory / RECEIPT).exists())
        self.assertFalse(client.get(runId=task['runId'])['shutdownConfirmed'])

    def test_reaped_child_before_identity_ack_confirms_no_native_work(self):
        board, client, task, _, actor = self.claimed(identity=False)
        with patch.object(processes, 'inspect_process_identity') as inspect:
            self.assertEqual(len(board.store.recover_executions(actor['attemptId'],
                stopped_evidence={'kind': 'creator-reaped', 'exitCode': 1})), 1)
            inspect.assert_not_called()
        self.assertTrue(client.get(runId=task['runId'])['shutdownConfirmed'])
        self.assertEqual(board.store.capacity_report()['totalActive'], 0)

    def test_live_spawn_marker_without_identity_ack_enters_the_shared_observer(self):
        from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
        board, client, task, _, actor = self.claimed(identity=False)
        evidence = board.directory / 'attempts' / task['runId'] / actor['attemptId']
        fsync_json(evidence / 'spawn.marker', {'taskId': task['runId'], 'attemptId': actor['attemptId'],
                                             'generation': 1, 'processIdentity': IDENTITY})
        with patch.object(processes, 'inspect_process_identity', return_value='alive'):
            board.store.reconcile_startup()
        scheduler = ExecutionScheduler(board.service, live_registry=board.live_registry)
        def retain_observer(claim, *_args):
            scheduler._observed[claim['attempt']['attemptId']] = _ExecutionObservation(
                claim['task']['taskId'], scheduler._condition)
        with patch.object(scheduler, '_start_observer', side_effect=retain_observer) as observe:
            scheduler._resume_executions()
            scheduler._resume_executions()
        observe.assert_called_once()
        recovered, location, identity = observe.call_args.args
        self.assertEqual(identity, IDENTITY)
        self.assertEqual(recovered['attempt']['attemptId'], actor['attemptId'])
        self.assertIsNone(location.process)
        with board.store.db.read() as connection:
            attempt = board.store._attempt_row(connection, actor['attemptId'])
            self.assertIsNone(attempt['identity_confirmed_at'])
            self.assertEqual(location.execution_directory, interruption._directory(board.store, attempt))
        self.assertEqual(client.get(runId=task['runId'])['attemptState'], 'uncertain')
        self.assertEqual(board.store.resource_claims()[0]['state'], 'retained')

    def test_marker_without_identity_ack_confirms_no_native_creation_after_exit(self):
        board, client, task, _, actor = self.claimed(identity=False)
        evidence = board.directory / 'attempts' / task['runId'] / actor['attemptId']
        fsync_json(evidence / 'spawn.marker', {'taskId': task['runId'], 'attemptId': actor['attemptId'],
                                             'generation': 1, 'processIdentity': IDENTITY})
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent') as inspect:
            self.assertEqual(len(board.store.recover_executions()), 1)
            self.assertEqual(inspect.call_count, 1)
        self.assertTrue(client.get(runId=task['runId'])['shutdownConfirmed'])
        self.assertEqual(board.store.capacity_report()['totalActive'], 0)

    def test_seal_retry_updates_interruption_kind_to_match_the_committed_result(self):
        board, client, task, _, actor = self.claimed()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch.object(interruption, '_stop_native', return_value=(True, 'orphan-stopped')), \
                patch.object(board.store.workflow, 'seal_interrupted_turn',
                             side_effect=BoardError('GIT_FAILED', 'temporary seal failure')):
            self.assertEqual(board.store.recover_executions(), [])
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
        with board.store.db.read() as db:
            kind = db.execute('SELECT evidence_kind FROM attempt_interruptions WHERE attempt_id=?',
                              (actor['attemptId'],)).fetchone()[0]
        self.assertEqual(kind, client.get(runId=task['runId'])['interruptionEvidence']['kind'])
        self.assertEqual(kind, 'identity-absent')

    def test_failed_endpoint_reap_retains_its_credential_and_retries_after_settlement(self):
        from hey_my_buddy.protocol.execution import STARTUP, LIVE
        board, client, task, _, actor = self.claimed()
        with board.store.db.read() as db:
            attempt = dict(board.store._attempt_row(db, actor['attemptId']))
        directory = interruption._directory(board.store, attempt)
        fsync_json(directory / STARTUP, {'nonce': 'private nonce'})
        fsync_json(directory / LIVE, {'token': 'private token'})
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch('hey_my_buddy.protocol.execution.cleanup_execution_endpoint',
                      return_value={'status': 'unverified', 'reason': 'temporary cleanup failure'}):
            self.assertEqual(len(board.store.recover_executions()), 1)
        self.assertEqual(client.get(runId=task['runId'])['attemptState'], 'finished')
        self.assertFalse(native_path(directory / STARTUP).exists())
        self.assertTrue(native_path(directory / LIVE).exists())
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch('hey_my_buddy.protocol.execution.cleanup_execution_endpoint',
                      return_value={'status': 'reaped', 'reason': None}) as reap:
            self.assertEqual(board.store.recover_executions(), [])
            reap.assert_called_once()
        self.assertFalse(native_path(directory / LIVE).exists())
        self.assertFalse(client.get(runId=task['runId'])['selectedAttempt']['issues'])
        self.assertEqual(board.store.resource_claims(), [])

    def test_released_admission_cannot_later_commit_a_result(self):
        board, _, _, _, actor = self.claimed(identity=False)
        board.store.release_execution(actor['attemptId'], reason='execution-process-not-created')
        with self.assertRaises(BoardError) as refused:
            board.call('execution_result', {**actor, 'status': 'ok', 'result': {'late': True},
                                           'shutdownConfirmed': True})
        self.assertEqual(refused.exception.code, 'ATTEMPT_FINISHED')


    def test_service_stop_between_admission_and_creation_releases_as_cancelled(self):
        board, client, task, _, actor = self.claimed(identity=False)
        board.store.task_cancel({'runId': task['runId'], 'note': 'service stop'}, initiator='service')
        board.store.release_execution(actor['attemptId'], reason='service-stopped-before-launch')
        final = client.get(runId=task['runId'])
        self.assertEqual(final['state'], 'cancelled')
        self.assertEqual(final['stopInitiator'], 'service')
        self.assertEqual(board.store.resource_claims(), [])
        self.assertTrue(final['shutdownConfirmed'])

    def test_finished_result_still_cleans_the_execution_secrets_after_crash(self):
        from hey_my_buddy.protocol.execution import STARTUP, LIVE
        board, client, task, _, actor = self.claimed()
        with board.store.db.read() as db:
            attempt = dict(board.store._attempt_row(db, actor['attemptId']))
        directory = interruption._directory(board.store, attempt)
        fsync_json(directory / STARTUP, {'nonce': 'private nonce'})
        fsync_json(directory / LIVE, {'token': 'private token'})
        board.call('execution_result', {**actor, 'status': 'ok', 'result': {'already': 'committed'},
                                       'shutdownConfirmed': True})
        with patch.object(processes, 'inspect_process_identity', return_value='alive'), \
                patch('hey_my_buddy.protocol.execution.cleanup_execution_endpoint') as reap:
            self.assertEqual(board.store.recover_executions(), [])
            reap.assert_not_called()
        self.assertTrue(native_path(directory / STARTUP).exists())
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'), \
                patch('hey_my_buddy.protocol.execution.cleanup_execution_endpoint',
                      return_value={'status': 'reaped', 'reason': None}):
            self.assertEqual(board.store.recover_executions(), [])
        self.assertFalse(native_path(directory / STARTUP).exists())
        self.assertFalse(native_path(directory / LIVE).exists())
        with board.store.db.read() as db:
            self.assertEqual(board.store._attempt_row(db, actor['attemptId'])['cleanup_pending'], 0)
        self.assertEqual(client.result(runId=task['runId'])['result'], {'already': 'committed'})
        self.assertEqual(client.get(runId=task['runId'])['state'], 'completed')

    def test_creator_reaping_proof_survives_a_private_cleanup_retry(self):
        board, client, task, _, actor = self.claimed(identity=False)
        with patch.object(board.store, 'complete_execution_cleanup', side_effect=OSError('temporary cleanup write')):
            self.assertEqual(board.store.recover_executions(actor['attemptId'],
                stopped_evidence={'kind': 'creator-reaped', 'exitCode': 1}), [])
        self.assertEqual(client.get(runId=task['runId'])['attemptState'], 'finished')
        with patch.object(processes, 'inspect_process_identity') as inspect:
            self.assertEqual(board.store.recover_executions(), [])
            inspect.assert_not_called()
        with board.store.db.read() as db:
            self.assertEqual(board.store._attempt_row(db, actor['attemptId'])['cleanup_pending'], 0)

    def test_late_native_stop_keeps_cancelled_result_and_records_its_stop_reason_separately(self):
        board, client, task, _, actor = self.claimed()
        board.store.task_cancel({'runId': task['runId']}, initiator='service')
        journal = self.journal(board, actor['attemptId'])
        native_path(Path(journal['path'])).unlink()
        with patch.object(processes, 'inspect_process_identity', return_value='identity-absent'):
            self.assertEqual(len(board.store.recover_executions()), 1)
            original = client.result(runId=task['runId'])['selectedAttempt']['result']
            self.assertEqual(original['status'], 'cancelled')
            self.assertIsNone(original['terminationReason'])
            processes.NativeProcessJournal(Path(journal['path']), journal['binding'])
            self.assert_idempotently_confirmed(board, client, task, actor, original, state='cancelled')
        final = client.get(runId=task['runId'])
        self.assertEqual(final['terminationReason'], 'service-stop')
        self.assertEqual(final['selectedAttempt']['shutdownEvidence']['detail']['terminationReason'], 'service-stop')


class ReleaseReasonContinuationTests(WorkflowTestCase):
    def test_release_reason_belongs_to_the_selected_attempt_after_continuation(self):
        board = self.board()
        submitted = self.submit(board)
        first = self.claim(board, run_id=submitted['runId'])['claim']['attempt']
        self.assertIsNone(board.call('task_get', {'runId': submitted['runId']})['task']['selectedAttempt']['releaseReason'])

        board.store.release_execution(first['attemptId'], reason='execution-process-not-created')
        released = board.call('task_get', {'runId': submitted['runId']})['task']['selectedAttempt']
        self.assertEqual(released['attemptId'], first['attemptId'])
        self.assertEqual(released['releaseReason'],
                         {'code': 'execution-process-not-created', 'params': {}})

        view = board.call('workflow_get', {'runId': submitted['runId']})
        board.call('workflow_continue', {'runId': submitted['runId'],
                                         'turnId': view['currentTurn']['turnId'],
                                         'input': 'Retry after the process was never created'})
        second = self.claim(board, claim_request_id='second-admission', run_id=submitted['runId'])['claim']['attempt']
        self.assertNotEqual(second['attemptId'], first['attemptId'])
        current = board.call('task_get', {'runId': submitted['runId']})['task']['selectedAttempt']
        self.assertEqual(current['attemptId'], second['attemptId'])
        self.assertIsNone(current['releaseReason'])

        board.store.release_execution(second['attemptId'], reason='service-stopped-before-launch')
        self.assertEqual(board.call('task_get', {'runId': submitted['runId']})['task']['selectedAttempt']['releaseReason'],
                         {'code': 'service-stopped-before-launch', 'params': {}})
        with board.store.db.read() as connection:
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT payload_json FROM events "
                "WHERE task_id=? AND attempt_id=? AND kind='attempt.released'",
                (submitted['runId'], second['attemptId']),
            ).fetchall()
        self.assertTrue(any('events_task_idx' in row['detail'] for row in plan), plan)


class QueueReasonProjectionTests(WorkflowTestCase):
    """Every task queueReason entry point reads one identical attempt projection."""

    def views(self, board, run_id, *, lead_id=None):
        from hey_my_buddy.blackboard.store.store import task_queue_reason
        from hey_my_buddy.blackboard.tasks import macro_tasks
        with board.store.db.read() as connection:
            task_row = board.store._task_row(connection, {"runId": run_id})
            direct = task_queue_reason(connection, task_row)
            group_id = f"run:{lead_id}" if lead_id is not None else f"run:{run_id}"
            timeline = [row for row in macro_tasks.macro_task_timeline(board.store, {"macroTaskId": group_id})["rows"]
                        if row["runId"] == run_id]
            owned = (board.store.workflow._owned_turn_context(connection, lead_id, None)["ownedMicroTasks"]
                     if lead_id is not None else [])
        result = {
            "task_get": board.call("task_get", {"runId": run_id})["task"]["queueReason"],
            "direct": direct,
            "workflow_get": board.call("workflow_get", {"runId": run_id})["queueReason"],
            "timeline": timeline[0]["queueReason"] if timeline else None,
        }
        if lead_id is not None:
            matched = [item for item in owned if item["runId"] == run_id]
            self.assertEqual(len(matched), 1)
            result["lead_owned_sql"] = matched[0]["queueReason"]
        return result

    def assert_views(self, board, run_id, expected, *, lead_id=None):
        views = self.views(board, run_id, lead_id=lead_id)
        self.assertEqual(views, {entry: expected for entry in views})

    def attach_to_lead(self, board, run_id, *, suffix):
        lead_id = self.submit(board, request_id=f"req-lead-{suffix}", cwd=str(self.workdir(f"lead-{suffix}")))["runId"]
        lead_claim = self.claim(board, claim_request_id=f"c-lead-{suffix}", run_id=lead_id)
        self.finish_turn(board, lead_claim, disposition="completed")
        with board.store.db.write() as connection:
            connection.execute(
                "INSERT INTO workflow_lead_tasks(owned_run_id, lead_run_id, lead_turn_id, created_at) VALUES(?,?,?,?)",
                (run_id, lead_id, lead_claim["claim"]["turn"]["turnId"], board.store.now()),
            )
        return lead_id

    def test_every_entry_point_projects_the_active_attempt_identically(self):
        from support import publish_result_receipt

        waiting = {"code": "router-input-unknown", "params": {}}
        board = self.board()
        run_id = self.submit(board)["runId"]
        lead_id = self.attach_to_lead(board, run_id, suffix="live")
        claim = self.claim(board, run_id=run_id)["claim"]
        actor = {"attemptId": claim["attempt"]["attemptId"], "generation": claim["attempt"]["generation"],
                 "nonce": "n" * 16}
        # An unknown probe shows until a recorded wait outranks it.
        with board.store.db.write() as connection:
            connection.execute("UPDATE attempts SET probe_unknown=1 WHERE attempt_id=?", (actor["attemptId"],))
        self.assert_views(board, run_id, "harness-probe-unknown", lead_id=lead_id)
        board.call("execution_progress", {**actor, "data": {"waitingReason": waiting,
                                                             "waitingReasonSeq": 1}})
        self.assert_views(board, run_id, "router-input-unknown", lead_id=lead_id)
        # A disconnect outranks both while it lasts and returns to the wait.
        self.assertTrue(board.store.execution_connection(actor["attemptId"], connected=False))
        self.assert_views(board, run_id, "execution-connection-unknown", lead_id=lead_id)
        self.assertTrue(board.store.execution_connection(actor["attemptId"], connected=True))
        self.assert_views(board, run_id, "router-input-unknown", lead_id=lead_id)
        # Receipt reception settles every wait at every entry point.
        reference = publish_result_receipt(board.directory, {
            **actor, "status": "ok", "shutdownConfirmed": True, "result": {"text": "done"}})
        self.assertEqual(board.call("execution_result", reference), {"received": True})
        self.assert_views(board, run_id, None, lead_id=lead_id)

        # A committed result reads as no reason even while the attempt is still
        # uncertain with no confirmed stop.
        board = self.board()
        run_id = self.submit(board, request_id="req-result", cwd=str(self.workdir("result")))["runId"]
        lead_id = self.attach_to_lead(board, run_id, suffix="result")
        claim = self.claim(board, claim_request_id="c-result", run_id=run_id)["claim"]
        actor = {"attemptId": claim["attempt"]["attemptId"], "generation": claim["attempt"]["generation"],
                 "nonce": "n" * 16}
        with board.store.db.write() as connection:
            connection.execute("UPDATE attempts SET probe_unknown=1, waiting_reason='router-input-unknown'"
                               " WHERE attempt_id=?", (actor["attemptId"],))
        board.store.execution_result({**actor, "status": "ok", "result": {"finalText": "unconfirmed"},
                                      "shutdownConfirmed": False},
                                     stop_evidence={"kind": "identity-absent", "native": "journal"})
        with board.store.db.read() as connection:
            row = board.store._attempt_row(connection, actor["attemptId"])
        self.assertEqual((row["execution_state"], row["result_form"] is not None), ("uncertain", True))
        self.assert_views(board, run_id, None, lead_id=lead_id)
