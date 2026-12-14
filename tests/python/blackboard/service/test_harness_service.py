"""Host reads use cached health; explicit selection owns the bounded refresh."""
from hey_my_buddy.blackboard.service.live_registry import LiveRegistry
import json
from unittest.mock import Mock, patch

from hey_my_buddy.blackboard.service.service import BoardService
from hey_my_buddy.errors import BoardError
from hey_my_buddy.blackboard.store.store import BoardStore
from support import BoardTestCase, enable_fixture_buddy


class HarnessServiceTests(BoardTestCase):
    def test_unknown_preflight_wait_reason_is_visible_in_get_and_clears_when_ready(self):
        task = self.board.task_submit({'requestId': 'preflight-wait', 'task': 'fixture',
                                      'cwd': str(self.directory), 'adapter': 'command', 'argv': ['/bin/true'],
                                       'expectedSeconds': 1800})['task']
        claim = self.board.admit_execution('n' * 32)['claim']
        attempt = claim['attempt']
        with self.board.db.write() as db:
            db.execute("UPDATE attempts SET model_harness='codex' WHERE attempt_id=?", (attempt['attemptId'],))
        params = {'attemptId': attempt['attemptId'],
                  'generation': attempt['generation'], 'nonce': 'n' * 32}
        router_wait = {'code': 'router-input-unknown', 'params': {}}
        unknown = {'harness': 'codex', 'status': 'unknown',
                   'reason': {'code': 'harness.timeout', 'params': {'operation': 'probe'}},
                   'lastProbe': {'status': 'unknown', 'reason': {'code': 'harness.timeout', 'params': {'operation': 'probe'}}}}
        ready = {'harness': 'codex', 'status': 'ready',
                 'reason': None, 'lastProbe': {'status': 'complete'}}
        with patch.object(self.service.harnesses, 'refresh', side_effect=[unknown, ready]):
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='unknown-read'))
            view = self.board.task_get({'runId': task['runId']})['task']
            self.assertEqual(view['queueReason'], 'harness-probe-unknown')
            self.assertEqual(view['state'], 'running')
            probe_head = self.board.head()
            probe_revision = self.board.task_get({'runId': task['runId']})['task']['selectedAttempt']['revision']
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 1}))
            after_null = self.board.task_get({'runId': task['runId']})['task']
            self.assertEqual(after_null['queueReason'], 'harness-probe-unknown')
            self.assertEqual(after_null['selectedAttempt']['revision'], probe_revision + 1)
            self.assertEqual(self.board.head(), probe_head)
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 2}))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'], 'router-input-unknown')
            head = self.board.head()
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 3}))
            self.assertEqual(self.board.head(), head)
            waiting = [event for event in self.board.events_read({'after': 0, 'runId': task['runId']})['events']
                       if event['kind'] == 'attempt.waiting']
            self.assertEqual(waiting[-1]['payload']['reason'], router_wait)
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 4}))
            self.assertEqual(self.board.head(), head + 1)
            self.assertEqual(self.call('execution_progress', **params,
                             data={'waitingReason': 'router-input-unknown',
                                   'waitingReasonSeq': 5})['error']['code'], 'INVALID_ARGUMENT')
            for invalid in ({'code': 'unregistered-wait', 'params': {}},
                            {'code': 'router-input-unknown', 'params': {'unexpected': 'fact'}}):
                self.assertEqual(self.call('execution_progress', **params,
                                          data={'waitingReason': invalid,
                                                'waitingReasonSeq': 5})['error']['code'], 'INVALID_ARGUMENT')
            head = self.board.head()
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 5}))
            self.assertEqual(self.board.head(), head)
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='ready-read'))
            self.assertIsNone(self.board.task_get({'runId': task['runId']})['task']['queueReason'])

        with patch.object(self.service.harnesses, 'refresh', side_effect=[unknown, ready]):
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 6}))
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='unknown-after-router'))
            # The recorded Router wait stays the visible reason: an unknown probe
            # is the attempt row's own secondary fact, not a shadow of the wait.
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'router-input-unknown')
            before_clear = self.board.head()
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 7}))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'harness-probe-unknown')
            self.assertEqual(self.board.head(), before_clear + 1)
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 8}))
            self.assertEqual(self.board.head(), before_clear + 1)
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='ready-after-clear'))
            self.assertIsNone(self.board.task_get({'runId': task['runId']})['task']['queueReason'])
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=False))
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=True))
            self.assertIsNone(self.board.task_get({'runId': task['runId']})['task']['queueReason'])

        def waiting_count():
            return sum(1 for event in self.board.events_read(
                {'after': 0, 'runId': task['runId']})['events'] if event['kind'] == 'attempt.waiting')

        # 1. A Router wait recorded before an unknown probe stays the visible
        # reason; replaying it must not duplicate attempt.waiting or bump revision.
        with patch.object(self.service.harnesses, 'refresh',
                          side_effect=[unknown, ready, unknown, ready, unknown, ready]):
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 9}))
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-after-router'))
            before_replay_count = waiting_count()
            before_replay_rev = self.board.task_get({'runId': task['runId']})['task']['selectedAttempt']['revision']
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 9}))
            after_replay = self.board.task_get({'runId': task['runId']})['task']
            self.assertEqual(after_replay['queueReason'], 'router-input-unknown')
            self.assertEqual(waiting_count(), before_replay_count)
            self.assertEqual(after_replay['selectedAttempt']['revision'], before_replay_rev)

            # 2. Probe ready uncovers the still-active router wait; clearing it
            # records attempt.waiting(None), and a later probe + disconnect/reconnect
            # never resurrects router-input-unknown.
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-ready-uncovers-router'))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'router-input-unknown')
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': None, 'waitingReasonSeq': 10}))
            self.assertIsNone(self.board.task_get({'runId': task['runId']})['task']['queueReason'])
            self.assertEqual(waiting_count(), before_replay_count + 1)
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-after-clear'))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'harness-probe-unknown')
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=False))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'execution-connection-unknown')
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=True))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'harness-probe-unknown')
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-ready-after-reconnect'))
            self.assertIsNone(self.board.task_get({'runId': task['runId']})['task']['queueReason'])

            # 3. Probes running while the attempt is uncertain neither overwrite the
            # connection reason nor discard the frozen router-input-unknown wait.
            self.assertNotIn('error', self.call('execution_progress', **params,
                                               data={'waitingReason': router_wait, 'waitingReasonSeq': 11}))
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=False))
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-unknown-while-uncertain'))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'execution-connection-unknown')
            self.assertNotIn('error', self.call('harness_prepare', **params, commandId='probe-ready-while-uncertain'))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'execution-connection-unknown')
            self.assertTrue(self.board.execution_connection(attempt['attemptId'], connected=True))
            self.assertEqual(self.board.task_get({'runId': task['runId']})['task']['queueReason'],
                             'router-input-unknown')

    def setUp(self):
        super().setUp()
        self.board = BoardStore(self.directory / 'state')
        self.addCleanup(self.board.db.close)
        self.board.initialize()
        self.live_registry = LiveRegistry()
        self.addCleanup(self.live_registry.close)
        self.service = BoardService(self.board, live_registry=self.live_registry, token='host', control={}, on_stop=lambda p: {}, on_restart=lambda p: {}, automatic_discovery=True)
        self.enterContext(patch('hey_my_buddy.buddy.harnesses.codex.account_probe.read', return_value=None))
        self.service.harnesses.kick = Mock()
        self.service.harnesses.catalog_refresh = Mock()
        self.addCleanup(self.service.harnesses.close)

    def call(self, method, **params):
        if method == 'execution_progress':
            from hey_my_buddy.errors import BoardError

            try:
                return self.board.execution_progress(params)
            except BoardError as error:
                return {'error': error.payload()}
        return json.loads(getattr(self.service, method)(json.dumps({'token': 'host', **params})))

    def test_capabilities_reports_unknown_without_calling_a_native_cli(self):
        with patch('hey_my_buddy.blackboard.service.harness_health._discover') as native:
            result = self.call('capabilities')
        self.assertNotIn('error', result)
        self.assertFalse(result['adapters']['codex']['available'])
        self.assertEqual(result['adapters']['codex']['harness']['status'], 'unknown')
        self.assertNotIn('available', result['adapters']['codex']['harness'])
        native.assert_not_called()
        self.service.harnesses.kick.assert_called_once()

    def test_service_start_does_not_mutate_the_migration_snapshot(self):
        with self.board.db.read() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM harness_health').fetchone()[0], 0)

    def test_upgrade_fence_allows_cached_diagnostics_but_refuses_refresh(self):
        (self.board.directory / 'upgrade.json').write_text('{}', encoding="utf-8", newline="\n")
        self.assertNotIn('error', self.call('capabilities'))
        self.service.harnesses.kick.assert_not_called()
        result = self.call('capabilities', refresh=True, harness='codex')
        self.assertEqual(result['error']['code'], 'UPGRADE_IN_PROGRESS')

    def test_explicit_refresh_returns_selected_version_and_path(self):
        ready = {'harness': 'codex', 'status': 'ready', 'version': '1.2.3', 'command': ['/native/codex'],
                 'executable': '/native/codex', 'reason': None}
        with patch('hey_my_buddy.blackboard.service.harness_health._snapshot', return_value={'harness': 'codex', 'managerRecords': [], 'candidates': []}), patch('hey_my_buddy.blackboard.service.harness_health._discover', return_value=ready) as native:
            result = self.call('capabilities', refresh=True, harness='codex')
        self.assertNotIn('error', result)
        self.assertTrue(result['adapters']['codex']['available'])
        self.assertEqual(result['adapters']['codex']['harness']['version'], '1.2.3')
        self.assertNotIn('available', result['adapters']['codex']['harness'])
        native.assert_called_once()

    def test_manual_refresh_ignores_the_bounded_reread_window(self):
        # An open catalog-scan window bounds rule 3's explicit-miss re-read; the
        # operator's own harness refresh:true forces its native read regardless.
        from datetime import datetime, timedelta, timezone
        until = (datetime.now(timezone.utc) + timedelta(seconds=180)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        with self.board.db.write() as db:
            db.execute("INSERT INTO harness_health(node_id,harness,scan_after,record_json) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'codex',?,?)"
                       " ON CONFLICT(node_id,harness) DO UPDATE SET scan_after=excluded.scan_after",
                       (until, json.dumps({'reason': {'code': 'harness.not-checked', 'params': {'operation': 'probe'}}})))
        ready = {'harness': 'codex', 'status': 'ready', 'version': '1.2.3', 'command': ['/native/codex'],
                 'executable': '/native/codex', 'reason': None}
        with patch('hey_my_buddy.blackboard.service.harness_health._snapshot', return_value={'harness': 'codex', 'managerRecords': [], 'candidates': []}), patch('hey_my_buddy.blackboard.service.harness_health._discover', return_value=ready) as native:
            result = self.call('capabilities', refresh=True, harness='codex')
        self.assertNotIn('error', result)
        self.assertTrue(result['adapters']['codex']['available'])
        native.assert_called_once()
        with self.board.db.read() as db:
            window = db.execute("SELECT scan_after FROM harness_health WHERE harness='codex'").fetchone()[0]
        self.assertGreaterEqual(window, until, 'The forced refresh owns the next window, and was never blocked by one')


    def test_submit_only_rescans_an_explicit_unavailable_harness(self):
        buddy={'harness':'codex','provider':'openai','model':'fixture','effort':'high'}
        enable_fixture_buddy(self.board,buddy)
        base={'title':'discovery-submit','macroTaskId':'standalone','task':'fixture','cwd':str(self.directory),
              'buddy':'route','checkout':'existing','access':'read','inputs':[],'expectedSeconds':60}
        def submit(_normalized, *, prepare_buddy):
            prepare_buddy(buddy if _normalized["buddy"] != "route" else None)
            return {'admitted': True}

        with patch.object(self.board.workflow,'submit_normalized',side_effect=submit), patch.object(self.service.harnesses,'refresh') as refresh:
            self.assertTrue(self.call('workflow_submit',**base)['admitted'])
            refresh.assert_not_called()
            self.assertTrue(self.call('workflow_submit',**{**base,'buddy':'local / ' + ' / '.join(buddy.values())})['admitted'])
            refresh.assert_called_once_with('codex',force=True)

    def test_manual_path_write_uses_latest_value(self):
        missing = {'harness': 'codex', 'status': 'missing',
                   'reason': {'code': 'harness.not-found', 'params': {'operation': 'probe'}}}
        with patch('hey_my_buddy.blackboard.service.harness_health._snapshot', return_value={'harness': 'codex', 'managerRecords': [], 'candidates': []}), patch('hey_my_buddy.blackboard.service.harness_health._discover', return_value=missing):
            saved = self.call('harness_set', harness='codex', path=str(self.directory / 'custom/codex'))
            latest = self.call('harness_set', harness='codex', path=str(self.directory / 'other/codex'))
        self.assertEqual(saved['harness']['manualPath'], str(self.directory / 'custom/codex'))
        self.assertEqual(latest['harness']['manualPath'], str(self.directory / 'other/codex'))
        self.assertEqual(self.call('harness_set', harness='codex', path=str(self.directory / 'third/codex'), expectedRevision=0)['error']['code'], 'INVALID_ARGUMENT')

    def test_router_catalog_eligibility_does_not_require_a_version_certificate(self):
        self.service.harnesses.catalog_refresh = self.service._refresh_harness_catalog
        payload = {'source': 'fixture', 'providers': [{'harness': 'codex', 'provider': 'openai',
            'models': [{'id': 'gpt-6-sol', 'name': 'Sol', 'efforts': ['high']}]}],
            'discoveries': [{'harness': 'codex', 'status': 'complete', 'accountStatus': 'confirmed'}]}
        with patch('hey_my_buddy.buddy.harnesses.codex.adapter.CodexAdapter.discover_models', return_value=payload), \
             patch('hey_my_buddy.blackboard.service.harness_health._snapshot', return_value={'harness': 'codex', 'managerRecords': [], 'candidates': []}):
            for version in ('0.157.0', '0.158.0'):
                with self.subTest(version=version), patch('hey_my_buddy.blackboard.service.harness_health._discover', return_value={
                        'harness': 'codex', 'status': 'ready', 'version': version,
                        'command': ['/fixture/codex'], 'executable': '/fixture/codex', 'reason': None}):
                    result = self.call('capabilities', refresh=True, harness='codex')
                    self.assertNotIn('error', result)
                    with self.board.db.read() as db:
                        from hey_my_buddy.blackboard.catalog import buddy_state
                        buddy_id = db.execute(
                            "SELECT buddy_id FROM buddies WHERE harness='codex' AND model='gpt-6-sol'").fetchone()[0]
                        row = buddy_state.get(db, buddy_id)
                    self.assertIsNotNone(row)
                    self.assertNotIn('decision', json.loads(row['capabilities_json']))
                    buddy = next(item for item in self.board.evaluation.console_core()['buddies'] if item['buddyId'] == buddy_id)
                    self.assertIn('decision', buddy['capabilities'])

    def test_explicit_continuation_refreshes_unavailable_harness(self):
        enable_fixture_buddy(self.board, {
            'harness': 'codex', 'provider': 'fixture', 'model': 'fixture', 'effort': 'high',
        })

        def continue_run(params, *, console_authority, prepare_buddy):
            prepare_buddy({"harness": "codex", "provider": "fixture", "model": "fixture", "effort": "high"})
            return {}

        with patch.object(self.board.workflow, 'continue_run', side_effect=continue_run), \
                patch.object(self.service.harnesses, 'refresh') as refresh:
            self.call('workflow_continue', runId='run', requestId='boundary', input='Continue',
                      buddy='local / codex / fixture / fixture / high', note='Choose this installed route')
        refresh.assert_called_once_with('codex', force=True)

    def test_accounts_reports_cached_native_login_without_source_management(self):
        ready = {'harness': 'codex', 'status': 'ready', 'version': '1.2.3', 'command': ['/native/codex'],
                 'reason': None}
        with patch('hey_my_buddy.blackboard.service.harness_health._snapshot', return_value={'harness': 'codex', 'managerRecords': [], 'candidates': []}), patch('hey_my_buddy.blackboard.service.harness_health._discover', return_value=ready):
            self.call('capabilities', refresh=True, harness='codex')
        with patch('hey_my_buddy.blackboard.service.harness_health._discover') as native:
            result = self.call('accounts')
        codex = next(item for item in result['accounts'] if item['harness'] == 'codex')
        self.assertEqual(codex['status'], 'ready')
        self.assertNotIn('source', codex)
        self.assertNotIn('capabilities', codex)
        native.assert_not_called()


    def test_catalog_native_read_is_fenced_by_health_generation(self):
        self.service.harnesses.catalog_refresh = self.service._refresh_harness_catalog
        old = self.service.harnesses.get('codex')
        with self.board.db.write() as db:
            db.execute("INSERT INTO harness_health(node_id,harness,status,record_json,revision) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'codex','unknown',?,1)",
                       (json.dumps({'reason': {'code': 'harness.not-checked', 'params': {'operation': 'probe'}}}),))
        with patch('hey_my_buddy.buddy.harnesses.registry.adapter') as native:
            self.service._refresh_harness_catalog('codex', old)
        native.return_value.discover_models.assert_not_called()

    def test_retired_account_operations_are_absent_from_the_service(self):
        for name in ('set', 'login', 'status', 'cancel', 'logout', 'remove'):
            self.assertFalse(hasattr(self.service, 'account_' + name))

    def test_catalog_read_without_its_harness_observation_invalidates_health(self):
        self.service.harnesses.catalog_refresh = self.service._refresh_harness_catalog
        ready = {"harness": "codex", "status": "ready", "command": ["/fixture/codex"],
                 "executable": "/fixture/codex", "reason": None}
        for payload in ({"source": "fixture", "providers": [], "discoveries": []},
                        {"source": "fixture", "providers": [{"harness": "codex", "provider": "openai",
                         "models": [{"id": "fixture", "efforts": ["high"]}]}]}):
            with self.subTest(payload=payload), \
                 patch("hey_my_buddy.buddy.harnesses.codex.adapter.CodexAdapter.discover_models", return_value=payload), \
                 patch("hey_my_buddy.blackboard.service.harness_health._snapshot", return_value={"harness": "codex", "managerRecords": [], "candidates": []}), \
                 patch("hey_my_buddy.blackboard.service.harness_health._discover", return_value=ready):
                result = self.call("capabilities", refresh=True, harness="codex")
            health = next(item for item in result["harnesses"] if item["harness"] == "codex")
            self.assertEqual(health["status"], "unhealthy")
            self.assertEqual(health["reason"], {"code": "catalog.discovery-failed", "params": {"harness": "codex", "errorCode": "CATALOG_INVALID"}})
            with self.board.db.read() as db:
                reading = db.execute("SELECT status,read_at FROM catalog_current WHERE harness='codex'").fetchone()
                self.assertEqual(tuple(reading), ('unread', None))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM model_services WHERE harness='codex'").fetchone()[0], 0)

    def test_probe_failure_retains_exception_detail_in_service_issues(self):
        with patch("hey_my_buddy.blackboard.service.harness_health._snapshot", return_value={"harness": "codex", "managerRecords": [], "candidates": []}), \
             patch("hey_my_buddy.blackboard.service.harness_health._discover", side_effect=RuntimeError("fixture probe defect")):
            result = self.call("capabilities", refresh=True, harness="codex")
        health = next(item for item in result["harnesses"] if item["harness"] == "codex")
        self.assertEqual(health["status"], "unhealthy")
        issue = self.board.service_issues()[0]
        self.assertEqual((issue["stage"], issue["code"], issue["message"]),
                         ("harness-discovery:codex", "RuntimeError", "fixture probe defect"))
        self.board.record_service_issue("harness-discovery:dsh", RuntimeError("other harness still failed"))
        ready = {"harness": "codex", "status": "ready", "command": ["/fixture/codex"], "reason": None}
        with patch("hey_my_buddy.blackboard.service.harness_health._snapshot", return_value={"harness": "codex", "managerRecords": [], "candidates": []}), \
             patch("hey_my_buddy.blackboard.service.harness_health._discover", return_value=ready):
            self.call("capabilities", refresh=True, harness="codex")
        self.assertEqual([item["stage"] for item in self.board.service_issues()], ["harness-discovery:dsh"])

    def test_background_scan_failure_is_visible_and_scan_continues(self):
        from hey_my_buddy.blackboard.service.harness_health import HarnessHealth
        def scan(name):
            if name == 'dsh':
                raise BoardError("HARNESS_UNAVAILABLE", "fixture scan refused")
            return {}
        with patch.object(self.service.harnesses, "refresh", side_effect=scan) as refresh:
            HarnessHealth.kick(self.service.harnesses)
            self.service.harnesses._thread.join()
        self.assertEqual(refresh.call_count, 5)
        issue = self.board.service_issues()[0]
        self.assertEqual((issue["stage"], issue["code"]), ("harness-scan:dsh", "HARNESS_UNAVAILABLE"))
        with patch.object(self.service.harnesses, "refresh", return_value={}):
            HarnessHealth.kick(self.service.harnesses)
            self.service.harnesses._thread.join()
        self.assertEqual(self.board.service_issues(), [])
