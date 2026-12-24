"""Native silence scheduling, observation and durable delivery."""
from admission import admit_execution
from contextlib import contextmanager
from support import BoardTestCase, FakeClock, enable_fixture_buddy
import uuid
from unittest.mock import patch
from hey_my_buddy.blackboard.tasks import reminders


class ReminderFacts(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.fixture = self.board(clock=self.clock)
        self.store = self.fixture.store
        self.client = self.fixture.client()

    def claim_native(self, expected=100):
        from hey_my_buddy.blackboard.tasks import workflow
        from mock_workspace import MockWorkspace

        self.catalog_fixture()
        enable_fixture_buddy(self.store, {"harness": "dsh", "provider": "deepseek-official", "model": "deepseek-flash", "effort": "off"})
        workspace = MockWorkspace(self.directory)
        self.enterContext(patch.object(workflow, '_workspace_module', workspace))
        cwd = str(self.workdir())
        submitted = self.client.workflow_submit(
            title='reminder', task='observe', cwd=cwd, macroTaskId='standalone',
            buddy='local / dsh / deepseek-official / deepseek-flash / off', checkout='existing', access='read',
            inputs=[], expectedSeconds=expected)
        self.task = self.client.get(runId=submitted['runId'])
        self.nonce = 'n' * 32
        self.attempt = admit_execution(self.client, self.nonce)['claim']['attempt']

    def activity(self, sequence, phase='streaming-model', **extra):
        return self.client.progress(self.attempt['attemptId'], self.attempt['generation'], self.nonce, 'native event', data={'activity': {'phase': phase, 'eventSeq': sequence,
                                                                     'lastNativeActivityAt': self.clock(), **extra}})

    def records(self):
        return [event['payload'] for event in self.client.read_events(after=0, limit=200)['events']
                if event['kind'] == 'attempt.reminder']

    def consume(self):
        return self.store.task_observe({'runId': self.task['runId'], 'reminderWaitId': str(uuid.uuid4())})

    def test_crossing_expected_seconds_preserves_a_native_silence_deadline(self):
        self.claim_native(expected=2)
        self.set_silence_threshold(5)
        self.assertEqual(reminders.collect(self.store), 5)
        self.clock.advance(3)
        with patch.object(self.store.db, 'write', side_effect=AssertionError('unexpected writer')):
            self.assertEqual(reminders.collect(self.store), 2)
        self.assertEqual(self.records(), [])
        self.assertNotIn('reminder', self.consume())
        self.assertEqual(self.client.get(runId=self.task['runId'])['state'], 'running')
        self.clock.advance(2)
        self.assertIsNone(reminders.collect(self.store))
        self.assertEqual(self.consume()['reminder']['elapsedSeconds'], 5)

    def set_silence_threshold(self, seconds):
        with self.store.db.write() as db:
            db.execute('UPDATE reminder_settings SET silence_seconds=? WHERE id=1', (seconds,))

    def test_due_reminder_is_rechecked_after_a_concurrent_completion(self):
        self.claim_native()
        self.set_silence_threshold(5)
        self.clock.advance(5)
        original_write = self.store.db.write

        @contextmanager
        def complete_before_collect_write():
            with original_write() as connection:
                connection.execute("UPDATE attempts SET execution_state='finished',result_json='{}',result_form='current-report-v2'"
                                   ' WHERE attempt_id=?', (self.attempt['attemptId'],))
            with original_write() as connection:
                yield connection

        with patch.object(self.store.db, 'write', side_effect=complete_before_collect_write):
            self.assertIsNone(reminders.collect(self.store))
        self.assertEqual(self.records(), [])

    def test_silence_keeps_native_timestamp_tool_fact_and_ignores_renewal(self):
        self.claim_native()
        self.set_silence_threshold(5)
        self.activity(1, 'tool-running')
        native_at = self.clock()
        self.clock.advance(5)
        self.assertIsNone(reminders.collect(self.store))
        first = self.consume()['reminder']
        self.assertEqual((first['kind'], first['lastNativeEventAt'], first['toolInProgress']),
                         ('native-silence', native_at, True))
        self.assertTrue(self.client.get(runId=self.task['runId'])['selectedAttempt']['reminders']['possiblyStuck'])
        self.clock.advance(5)
        self.client.progress(self.attempt['attemptId'], self.attempt['generation'], self.nonce)
        self.assertIsNone(reminders.collect(self.store))
        self.assertNotIn('reminder', self.consume())
        self.assertEqual(len(self.records()), 1)
        self.activity(2)
        self.assertFalse(self.client.get(runId=self.task['runId'])['selectedAttempt']['reminders']['possiblyStuck'])
        self.clock.advance(5)
        reminders.collect(self.store)
        second = self.consume()['reminder']
        self.assertEqual(second['lastNativeEventAt'], '2026-01-01T00:00:10.000Z')
        self.assertFalse(second['toolInProgress'])
        self.assertEqual(len(self.records()), 2)

    def test_wait_receipt_replays_after_lost_reply_without_consuming_new_silence(self):
        self.claim_native()
        self.set_silence_threshold(5)
        self.clock.advance(20)
        self.assertIsNone(reminders.collect(self.store))
        params = {'runId': self.task['runId'], 'reminderWaitId': 'lost-reply'}
        first = self.store.task_observe(params)['reminder']
        self.clock.advance(1)
        self.activity(1)
        self.clock.advance(5)
        self.assertIsNone(reminders.collect(self.store))
        with patch.object(self.store.db, 'write', side_effect=AssertionError('unexpected writer')):
            self.assertEqual(self.store.task_observe(params)['reminder'], first)
        second = self.consume()['reminder']
        self.assertGreater(second['reminderId'], first['reminderId'])
        self.assertEqual(second['elapsedSeconds'], 26)
        self.assertNotIn('reminder', self.consume())

    def test_prompt_observation_does_not_reset_silence_or_invent_a_native_event(self):
        self.claim_native()
        self.set_silence_threshold(5)
        self.clock.advance(3)
        self.client.progress(self.attempt['attemptId'], self.attempt['generation'], self.nonce, 'prompt sent', data={'activity': {'phase': 'waiting-model', 'eventSeq': 0,
                                                              'observedAt': self.clock()}})
        self.assertEqual(reminders.collect(self.store), 2)
        self.clock.advance(2)
        reminders.collect(self.store)
        self.assertIsNone(self.consume()['reminder']['lastNativeEventAt'])

    def test_unknown_stop_does_not_suppress_or_stop_reminders(self):
        self.claim_native()
        self.set_silence_threshold(5)
        with self.store.db.write() as db:
            db.execute("UPDATE attempts SET execution_state='uncertain',ownership='uncertain',"
                       " connection_reason='attempt-uncertain-after-restart' WHERE attempt_id=?",
                       (self.attempt['attemptId'],))
        self.clock.advance(10)
        reminders.collect(self.store)
        view = self.consume()
        self.assertEqual(view['reminder']['kind'], 'native-silence')
        self.assertEqual(view['attemptState'], 'uncertain')
        self.assertFalse(view['shutdownConfirmed'])

    def test_observed_time_and_sequence_only_receipts_count_as_native_activity(self):
        self.claim_native()
        self.set_silence_threshold(5)
        for sequence, observed in ((1, True), (2, False)):
            self.clock.advance(3)
            native_at = self.clock()
            activity = {'phase': 'tool-running', 'eventSeq': sequence}
            if observed:
                activity['observedAt'] = native_at
            self.client.progress(self.attempt['attemptId'], self.attempt['generation'], self.nonce, 'native event', data={'activity': activity})
            self.assertEqual(reminders.collect(self.store), 5)
            self.clock.advance(5)
            reminders.collect(self.store)
            self.assertEqual(self.consume()['reminder']['lastNativeEventAt'], native_at)
