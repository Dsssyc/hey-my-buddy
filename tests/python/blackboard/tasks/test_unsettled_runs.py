"""Action replies carry a bounded reminder scoped to the caller's work."""
from blackboard.tasks import test_lead_owned as lead_helpers
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.cli.blocking import await_run


class UnsettledRunsTests(WorkflowTestCase):
    lead = lead_helpers.LeadOwnedTests.lead
    owned = lead_helpers.LeadOwnedTests.owned

    def test_macro_scope_orders_oldest_then_id_and_counts_all(self):
        board = self.board()
        root = self.submit(board, kind='none', create_macro={'title': 'Reminder scope', 'goal': 'Check'})
        macro_id = root['macroTaskId']
        self.assertNotIn('unsettledRuns', root)
        stopped = []
        for index in range(7):
            row = self.submit(board, kind='none', request_id=f'settle-{index}', macroTaskId=macro_id)
            stopped.append(row['runId'])
            board.call('workflow_interrupt', {'runId': row['runId']})
        outside = self.submit(board, kind='none', request_id='outside')
        board.call('workflow_interrupt', {'runId': outside['runId']})
        uncertain = self.submit(board, kind='none', request_id='uncertain', macroTaskId=macro_id)['runId']
        self.claim(board, run_id=uncertain)
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_runs SET state='awaiting-host' WHERE run_id=?", (uncertain,))
            db.execute("UPDATE workflow_runs SET updated_at='2026-01-01T01:00:00.000Z' WHERE macro_task_id=?", (macro_id,))
            db.execute("UPDATE workflow_runs SET updated_at='2026-01-01T00:00:00.000Z' WHERE run_id=?", (stopped[-1],))
        reply = board.call('workflow_get', {'runId': root['runId'], 'includeUnsettled': True})
        reminder = reply['unsettledRuns']
        self.assertEqual(reminder['scope'], {'macroTaskId': macro_id})
        self.assertEqual(reminder['totalCount'], 7)
        self.assertEqual([item['runId'] for item in reminder['items']], [stopped[-1], *sorted(stopped[:-1])[:4]])
        self.assertTrue(all(item['actions'] == ['continue', 'cancel', 'get'] for item in reminder['items']))
        interrupted = board.call('workflow_interrupt', {'runId': root['runId']})
        self.assertEqual(interrupted['unsettledRuns']['totalCount'], 7)
        amended = board.call('workflow_amend', {'macroTaskId': macro_id, 'goal': 'Revised'})
        self.assertEqual(amended['unsettledRuns']['totalCount'], 8)
        self.assertNotIn('unsettledRuns', board.call('task_observe', {'runId': root['runId']}))
        self.assertNotIn('unsettledRuns', board.call('workflow_get', {'runId': root['runId']}))

    def test_await_requests_the_reminder_once_after_it_stops_waiting(self):
        board = self.board()
        current = self.submit(board, kind='none')
        other = self.submit(board, kind='none', request_id='unsettled')
        for run in (current, other):
            board.call('workflow_interrupt', {'runId': run['runId']})
        calls = []

        def service(operation, params, _state_dir):
            calls.append((operation, params))
            return board.call(operation, params)

        reply = await_run({'runId': current['runId'], 'waitSeconds': 1}, state_dir=board.directory, service=service)
        self.assertEqual(reply['outcome'], 'interrupted')
        self.assertEqual(reply['unsettledRuns']['totalCount'], 1)
        self.assertEqual(reply['unsettledRuns']['items'][0]['runId'], other['runId'])
        self.assertEqual(calls[1:], [('workflow_get', {'runId': current['runId'], 'includeUnsettled': True})])

    def test_lead_reminder_excludes_roots_and_host_reminder_excludes_owned_work(self):
        board = self.board(max_concurrent=4)
        parent, claim = self.lead(board)
        first = self.owned(board, claim, title='First owned')
        second = self.owned(board, claim, title='Second owned')
        board.call('workflow_interrupt', {'runId': first['runId'], 'credential': claim['agentCredential']})
        host = self.submit(board, kind='none', request_id='separate-root')
        self.assertNotIn('unsettledRuns', host)
        reply = board.call('workflow_get', {'runId': second['runId'], 'includeUnsettled': True,
                                          'credential': claim['agentCredential']})
        self.assertEqual(reply['unsettledRuns']['scope'], {'leadRunId': parent['runId']})
        self.assertEqual([item['runId'] for item in reply['unsettledRuns']['items']], [first['runId']])
