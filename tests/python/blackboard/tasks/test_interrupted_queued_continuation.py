"""Interrupting a queued continuation preserves the original answer binding."""
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.errors import BoardError


class CancelledContinuationTests(WorkflowTestCase):
    def cancelled_unconsumed(self):
        board = self.board()
        run = self.submit(board, kind='worktree')
        self.finish_turn(board, self.claim(board), disposition='attention')
        view = board.call('workflow_get', {'runId': run['runId']})
        params = {'runId': run['runId'], 'requestId': view['activeRequest']['requestId'],
                  'input': 'Continue the original task'}
        first = board.call('workflow_continue', params)
        board.call('workflow_interrupt', {'runId': run['runId']})
        return board, run, params, first

    def test_identical_continue_replays_without_reviving_interrupted_work(self):
        board, run, params, first = self.cancelled_unconsumed()
        replay = board.call('workflow_continue', params)
        self.assertEqual(replay['continuationId'], first['continuationId'])
        self.assertTrue(replay['alreadyResponded'])
        self.assertEqual(replay['state'], 'interrupted')
        self.assertNotEqual(replay['nextRequestId'], params['requestId'])
        self.assertIsNone(self.claim(board, run_id=run['runId'])['claim'])
        renewed = board.call('workflow_continue', {**params, 'requestId': replay['nextRequestId']})
        self.assertNotEqual(renewed['continuationId'], first['continuationId'])
        self.assertIsNotNone(self.claim(board, run_id=run['runId'])['claim'])
        with board.store.db.read() as connection:
            answers = dict(connection.execute(
                'SELECT request_id,response_id FROM workflow_requests WHERE run_id=?', (run['runId'],)))
            self.assertEqual(answers, {params['requestId']: first['continuationId'],
                                       replay['nextRequestId']: renewed['continuationId']})

    def test_changed_input_cannot_requeue_the_cancelled_response(self):
        board, run, params, first = self.cancelled_unconsumed()
        with self.assertRaises(BoardError) as raised:
            board.call('workflow_continue', {**params, 'input': 'Do different work'})
        self.assertEqual(raised.exception.code, 'CONFLICT')
        self.assertEqual(board.call('workflow_get', {'runId': run['runId']})['state'], 'interrupted')
        with board.store.db.read() as connection:
            row = connection.execute('SELECT state FROM workflow_continuations WHERE continuation_id=?',
                                     (first['continuationId'],)).fetchone()
        self.assertEqual(row['state'], 'cancelled')

    def test_cancelled_run_replays_the_original_binding_without_reopening(self):
        board, run, params, first = self.cancelled_unconsumed()
        board.call('workflow_cancel', {'runId': run['runId'], 'note': 'Stopped by Host'})
        replay = board.call('workflow_continue', params)
        self.assertEqual(replay['continuationId'], first['continuationId'])
        self.assertEqual(replay['state'], 'cancelled')
        self.assertEqual(replay['actions'], ['get'])
