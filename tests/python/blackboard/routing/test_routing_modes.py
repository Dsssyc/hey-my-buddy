"""Single Router mode and durable routing facts; no native model calls."""
from admission import admit_execution
import uuid
import os
from unittest.mock import patch

from hey_my_buddy.blackboard.routing import router
from hey_my_buddy.protocol import router_selection
from hey_my_buddy.buddy.roles.router import render_selection_prompt
from blackboard.routing.fixtures.selection import assert_frozen_dispatch, validate
from hey_my_buddy.protocol.requests import parse_request
from hey_my_buddy.errors import BoardError
from blackboard.routing.fixtures.router_tool_receipt import claim_tool_receipt
from support import BoardTestCase, FakeClock
from blackboard.routing.test_decision import DecisionTestCase, BUDDY_ID, SECOND_BUDDY_ID


class RoutingModesTests(BoardTestCase):
    seed = DecisionTestCase.seed

    def setUp(self):
        super().setUp()
        self.catalog_fixture()
        from protocol.fixtures import mock_readonly
        mock_readonly.install(self)
        self.enterContext(patch.dict('hey_my_buddy.protocol.capabilities.PERMISSION_LEVELS', {'dsh': {'none': 'enforced', 'read': 'enforced', 'write': 'enforced', 'full': 'enforced'}}))

    def configure(self, board, **settings):
        return board.console_call('user_policy_publish', {
            'commandId': f"publish-{uuid.uuid4()}", 'configuration': settings})

    def configuration(self, board):
        with board.store.db.read() as connection:
            return router.configuration(connection)

    def test_fresh_board_defaults_fast_and_patch_preserves_omitted_settings(self):
        board = self.board()
        fresh = self.configuration(board)
        self.assertEqual(fresh['defaultRoutingMode'], 'fast')
        self.assertEqual(fresh['routerBuddyIds'], [])
        self.seed(board)
        self.configure(board, routerBuddyIds=[SECOND_BUDDY_ID], defaultRoutingMode='fast')
        self.configure(board, modelResponseWaitSeconds=30)
        settings = self.configuration(board)
        self.assertEqual(settings['routerBuddyIds'], [SECOND_BUDDY_ID])
        self.assertEqual(settings['defaultRoutingMode'], 'fast')
        self.assertEqual(settings['modelResponseWaitSeconds'], 30)
        from hey_my_buddy.blackboard.store.db import SCHEMA_VERSION
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], str(SCHEMA_VERSION))



    def test_fast_input_is_repo_free_and_fixed_at_sixty_seconds(self):
        board = self.board()
        self.seed(board)
        # The mode comes from the Router setting; the submission no longer carries it.
        self.configure(board, routerBuddyIds=[BUDDY_ID], defaultRoutingMode='fast')
        result = board.store.decisions.request_select({'requestId': 'fast', 'task': 'choose a tiny edit',
                                                       'expectedSeconds': 1800})
        view = board.call('selection_get', {'decisionId': result['decisionId'], 'includeAudit': True})['decision']
        self.assertEqual(view['routingMode'], 'fast')
        self.assertEqual(view['modelResponseWaitSeconds'], 60)
        self.assertNotIn('executionWorkspace', view['input'])
        self.assertNotIn('evidence', view['input'])
        self.assertNotIn('file', router_selection.answer_schema("fast")['properties']['evidence']['items']['properties']['kind']['enum'])

    def test_review_unconfigured_stops_host_without_using_available_fast_buddy(self):
        board = self.board()
        self.seed(board)
        self.configure(board, routerBuddyIds=[], defaultRoutingMode='review')
        result = board.store.decisions.request_select({'requestId': 'no-fallback', 'task': 'choose',
                                                       'expectedSeconds': 1800})
        self.assertEqual(result['status'], 'needs-host')
        self.assertIsNone(result['runId'])
        self.assertEqual(result['decision']['routingMode'], 'review')
        self.assertEqual(result['decision']['routerProblem']['code'], 'router-not-configured')
        self.assertNotIn('requestedRoutingMode', result['decision'])
        self.assertNotIn('fallback', result['decision'])
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM attempts').fetchone()[0], 0)

    def test_current_router_has_no_internal_mode_fallback(self):
        board = self.board()
        self.seed(board)
        self.configure(board, routerBuddyIds=[])
        with board.store.db.read() as connection:
            resolution = router.current_router(connection)
            with self.assertRaises(TypeError):
                router.current_router(connection, 'review', False)
        self.assertIsNone(resolution.buddy)
        self.assertEqual(resolution.facts['routingMode'], 'review')
        self.assertNotIn('fallback', resolution.facts)
        self.assertEqual(resolution.problem['code'], 'router-not-configured')
        self.assertEqual(resolution.problem, {'code': 'router-not-configured', 'params': {}})

    def test_claim_rechecks_review_without_charging_another_model_service(self):
        board = self.board()
        self.seed(board)
        result = board.store.decisions.request_select({'requestId': 'later-ineligible', 'task': 'choose',
                                                       'expectedSeconds': 1800})
        pass  # Admission is owned by the service.
        with patch.dict('hey_my_buddy.protocol.capabilities.PERMISSION_LEVELS', {'dsh': {'none': 'enforced', 'write': 'enforced', 'full': 'enforced'}}):
            claim = admit_execution(board.client(), 'nonce-abcdefghijklmnop', task_id=result['runId'])['claim']
        self.assertIsNone(claim)
        decision = board.call('selection_get', {'decisionId': result['decisionId'], 'includeAudit': True})['decision']
        self.assertEqual(decision['status'], 'needs-host')
        self.assertEqual(decision['output']['code'], 'router-list-exhausted')
        self.assertEqual(decision['routingMode'], 'review')
        with board.store.db.read() as connection:
            import json
            fact = json.loads(connection.execute("SELECT payload_json FROM events WHERE kind='router.no_answer'").fetchone()[0])
            self.assertEqual(fact['code'], 'router-review-unsupported')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM attempts').fetchone()[0], 0)

    def test_replay_does_not_reresolve_default_or_budget(self):
        board = self.board()
        self.seed(board)
        params = {'requestId': 'frozen-mode', 'task': 'choose', 'expectedSeconds': 1800}
        original = board.store.decisions.request_select(params)
        self.configure(board, defaultRoutingMode='fast', routerBuddyIds=[BUDDY_ID])
        replay = board.store.decisions.request_select(params)
        self.assertTrue(replay['duplicate'])
        self.assertEqual(original['decisionId'], replay['decisionId'])
        self.assertEqual(replay['decision']['routingMode'], 'review')

    def test_preflight_policy_failure_stops_host_after_stop_without_second_attempt(self):
        board = self.board()
        self.seed(board)
        result = board.store.decisions.request_select({'requestId': 'preflight', 'task': 'choose',
                                                       'expectedSeconds': 1800})
        pass  # Admission is owned by the service.
        nonce = 'nonce-abcdefghijklmnop'
        first = admit_execution(board.client(), nonce, task_id=result['runId'])['claim']
        response = board.call('execution_result', {'attemptId': first['attempt']['attemptId'], 'generation': first['attempt']['generation'], 'nonce': nonce, 'status': 'failed', 'shutdownConfirmed': True, 'result': {'status': 'error', 'code': 'router-review-unavailable', 'modelResponded': False}})
        self.assertEqual(response['taskState'], 'failed')
        self.assertIsNone(admit_execution(board.client(), nonce, task_id=result['runId'])['claim'])
        decision = board.call('selection_get', {'decisionId': result['decisionId'], 'includeAudit': True})['decision']
        self.assertEqual(decision['status'], 'needs-host')
        self.assertEqual(decision['routingMode'], 'review')
        assert_frozen_dispatch(self, board, first['decisionInput'], decision['input'])
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM attempts').fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM events WHERE kind='decision.fallback'").fetchone()[0], 0)

    def test_fast_receipt_requires_zero_tool_evidence_at_publication(self):
        clock = FakeClock()
        board = self.board(clock=clock)
        self.seed(board)
        self.configure(board, routerBuddyIds=[BUDDY_ID], defaultRoutingMode='fast')
        nonce = 'nonce-abcdefghijklmnop'
        for index, (proof, count, expected, code) in enumerate((
                (True, 0, 'completed', None),
                (None, 0, 'needs-host', 'router-tool-evidence-unverified'),
                (True, 1, 'needs-host', 'router-tools-forbidden'),
                (True, False, 'needs-host', 'router-tool-evidence-unverified'))):
            clock.advance(601)
            result = board.store.decisions.request_select({'requestId': f'proof-{index}', 'task': 'choose',
                                                           'expectedSeconds': 1800})
            worker = f'router-{index}'
            pass  # Admission is owned by the service.
            claim = admit_execution(board.client(), nonce, task_id=result['runId'])['claim']
            facts = claim_tool_receipt(claim, count if type(count) is int else 0, state_dir=board.directory)
            if proof is None:
                facts.pop('toolEvidence')
            board.call('execution_result', {'attemptId': claim['attempt']['attemptId'], 'generation': claim['attempt']['generation'], 'nonce': nonce, 'status': 'ok', 'shutdownConfirmed': True, 'result': {**facts, 'status': 'ok', 'operation': 'select', 'stopEvidence': {'shutdownConfirmed': True, 'native': {'shutdownConfirmed': True}}, 'usage': {'elapsedMs': 100, 'toolCalls': count + 1 if type(count) is int else count}, 'decision': {"domainNodeId": None, "taskType": "change", 'buddyId': BUDDY_ID, 'note': 'candidate match', 'evidence': []}}})
            decision = board.call('selection_get', {'decisionId': result['decisionId']})['decision']
            self.assertEqual(decision['status'], expected)
            if expected == 'needs-host':
                self.assertEqual(decision['reason']['code'], code)


    def test_file_evidence_is_rejected_even_if_schema_was_bypassed(self):
        with self.assertRaises(BoardError) as caught:
            validate({"domainNodeId": None, "taskType": "change", 'buddyId': 'legal', 'note': 'x', 'evidence': [{'kind': 'file', 'ref': 'src/a.py'}]}, ['legal'], 'fast')
        self.assertEqual(caught.exception.code, 'router-evidence-out-of-bounds')

    def test_fast_prompt_drops_repository_and_history_payloads(self):
        prompt = render_selection_prompt({'routingMode': 'fast', 'task': 'choose', 'evidence': ['secret-evidence'],
                                       'executionWorkspace': {'inputTree': 'secret-tree'}, 'buddies': []})
        self.assertNotIn('secret-evidence', prompt)
        self.assertNotIn('secret-tree', prompt)

    def test_mode_and_fallback_are_retired_submission_input(self):
        valid = {"cwd": os.path.abspath(os.curdir), "macroTaskId": "standalone", "title": "test",
                 "task": "x", "buddy": "route", "checkout": "existing", "access": "read",
                 "inputs": [], "expectedSeconds": 60}
        for payload in ({"routingMode": "quick"}, {"routingMode": "fast"}, {"routingMode": None},
                        {"allowRoutingFallback": "false"}, {"allowRoutingFallback": True}):
            with self.subTest(payload=payload), self.assertRaises(BoardError) as raised:
                parse_request("submit", {**valid, **payload}, audience="service")
            self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
            self.assertEqual(raised.exception.details["field"], next(iter(payload)))
