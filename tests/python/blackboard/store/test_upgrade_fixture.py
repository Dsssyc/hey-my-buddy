"""The installed schema-30 stock upgrades explicitly without changing its evidence."""
from __future__ import annotations
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from blackboard.store.upgrade_fixture import FIXTURE, add_schema45_node_stock, load_fixture, load_issue_stock, load_delivered_stock, complete_fixture_cleanup, _git, _sha, _json
from blackboard.store.upgrade_fixture import (
    load_helper_offline_stock, load_helper_reject_case, load_helper_retirement_stock,
    upgrade_fixture_board_to_41,
)
from hey_my_buddy.private_dirs import session_record_path
from hey_my_buddy.protocol.session_content import SessionFormat, SessionNotification
from hey_my_buddy.protocol.turn_output import TURN_OUTPUT_VERSION, legacy_request_needed
from hey_my_buddy.protocol.workspace_manifest import artifact_manifest, record_reference, turn_manifest
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.blackboard.routing import router_sequence
from hey_my_buddy.blackboard.store.db import Corruption, Database, SCHEMA_VERSION
from hey_my_buddy.blackboard.store import upgrade as schema_upgrade
from hey_my_buddy.blackboard.store.upgrade import STEPS, UPGRADE_FLOOR_SCHEMA, upgrade_state
from hey_my_buddy import workspace
from hey_my_buddy.blackboard.tasks.workflow import WorkflowCoordinator
from hey_my_buddy.errors import BoardError
from hey_my_buddy.install import upgrade
from hey_my_buddy.paths import native_path

from support import write_runtime_entries

FROZEN_GENERATOR_SHA256 = 'e6eec5e82d9b8f82aa7ff93c76940a43280973de1ed35e35d3aa23c639a99fd9'
SCHEMA_39_GENERATOR_SHA256 = '51f1b6efb15c0008cacd2f4920b203f150515fe637f33f9825716c8cbefcd051'
SCHEMA_41_GENERATOR_SHA256 = '6b24d8c167560b0c9d0424397ef3e7708f683729f0f7ddc93f41dff103be7e2d'


class UpgradeFixtureTests(unittest.TestCase):
    def test_schema45_local_node_config_round_trips_when_installation_rolls_back(self):
        from hey_my_buddy.protocol.c4_relay import read_private_json, write_private_json

        state = self.root / 'local-config'
        path = (state / "local-node") / 'node-config.json'
        original = {'nodeId': 'node', 'nodeAlias': 'Workshop', 'capacity': 4, 'boards': {'board': 'test-token'}}
        write_private_json(path, original)
        upgrade._rename_local_node_config_field(state, 'nodeAlias', 'nodeName')
        expected = {key: value for key, value in original.items() if key != 'nodeAlias'} | {'nodeName': 'Workshop'}
        self.assertEqual(read_private_json(path), expected)
        upgrade._restore_node_state(state, 45)
        self.assertEqual(read_private_json(path), original)

    def test_issue_stock_pins_openings_and_delivers_the_latest_observation_after_upgrade(self):
        fixture = load_fixture(self.root / 'issue-stock')
        load_issue_stock(fixture)
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            originals = {table: list(connection.execute(f'SELECT * FROM {table}'))
                         for table in ('execution_issues', 'service_issues')}
            self.assertTrue(all(originals.values()))
            stale = [row for row in originals['execution_issues'] if row[1] == 'connection']
            self.assertEqual(len(stale), 1)
            originals['execution_issues'] = [row for row in originals['execution_issues'] if row[1] != 'connection']
            report = connection.execute(
                "SELECT MAX(seq) FROM events WHERE attempt_id=? AND kind='execution.issue'"
                " AND json_extract(payload_json,'$.stage')='connection'", (stale[0][0],)).fetchone()[0]
            cleared = connection.execute(
                "SELECT MAX(seq) FROM events WHERE attempt_id=? AND kind='execution.shutdown_confirmed'",
                (stale[0][0],)).fetchone()[0]
            self.assertGreater(cleared, report)
            openings = dict(connection.execute("SELECT kind,seq FROM events WHERE json_extract(payload_json,'$.stage')='upgrade-stock'"
                                               " AND json_extract(payload_json,'$.message')='current occurrence'"))
            self.assertEqual(set(openings), {'execution.issue', 'service.issue'})
        upgrade_state(fixture['state'])
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            for table, kind in (('execution_issues', 'execution.issue'), ('service_issues', 'service.issue')):
                rows = list(connection.execute(f'SELECT * FROM {table}'))
                self.assertEqual([row[:-1] for row in rows], originals[table])
                self.assertEqual([row[-1] for row in rows], [openings[kind]])
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM issue_deliveries').fetchone()[0], 0)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            fresh = Database(self.root / 'fresh-issue-stock')
            try:
                fresh.initialize()
                with sqlite3.connect(fresh.path) as created:
                    query = 'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'
                    self.assertEqual(list(connection.execute(query)), list(created.execute(query)))
            finally:
                fresh.close()
        store = BoardStore(fixture['state'])
        self.addCleanup(store.db.close)
        run_id = fixture['stableIds']['failed']
        replies = [store.task_observe({'runId': run_id,
                                       'reminderWaitId': f'floor-issue-{index}'}) for index in range(2)]
        self.assertEqual({reply['issue']['kind'] for reply in replies}, {'execution', 'service'})
        self.assertTrue(all(reply['issue']['detail']['message'] == 'current occurrence updated' for reply in replies))
        store.record_service_issue('upgrade-stock', RuntimeError('updated after upgrade'))
        with store.db.read() as connection:
            self.assertEqual(connection.execute("SELECT occurrence_seq FROM service_issues WHERE stage='upgrade-stock'").fetchone()[0],
                             openings['service.issue'])

    def test_schema52_remote_none_stock_names_its_floor_derivation(self):
        stock = Path(__file__).with_name("schema-52-remote-none-stock.sql").read_text(encoding="utf-8")
        floor_digest = hashlib.sha256((FIXTURE / "board.sql").read_bytes()).hexdigest()
        self.assertIn(f"schema-52 upgrade of floor board.sql ({floor_digest})", stock.splitlines()[0])

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='uf-'))


    def test_schema48_upgrade_matches_fresh_structure_and_purges_revoked_stock(self):
        state = self.root / 'schema-49-parity'
        load_fixture(state)
        with closing(sqlite3.connect(state / 'board.sqlite3')) as connection:
            connection.row_factory = sqlite3.Row
            for version in range(30, 44):
                STEPS[version](connection)
            STEPS[44](connection)
            _local, remote = add_schema45_node_stock(connection)
            for version in (45, 46, 47):
                STEPS[version](connection)
            connection.commit()
        self.assertEqual(upgrade_state(state), {'sourceSchema': 48, 'targetSchema': SCHEMA_VERSION})
        with closing(sqlite3.connect(state / 'board.sqlite3')) as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM execution_nodes WHERE node_id=?", (remote,)).fetchone())
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        fresh = Database(self.root / 'schema-49-fresh')
        self.addCleanup(fresh.close)
        fresh.initialize()
        with closing(sqlite3.connect(state / 'board.sqlite3')) as upgraded, fresh.read() as base:
            query = 'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'
            self.assertEqual([tuple(row) for row in upgraded.execute(query)],
                             [tuple(row) for row in base.execute(query)])

    def restored(self, name='state', *, migrate=True):
        fixture = load_fixture(self.root / name)
        if migrate:
            upgrade_state(fixture['state'])
        connection = sqlite3.connect(fixture['state'] / 'board.sqlite3')
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        return fixture, connection


    def sample(self, fixture, connection):
        run_id = fixture['stableIds']['delivered']
        row = connection.execute('SELECT * FROM workflow_runs WHERE run_id=?', (run_id,)).fetchone()
        manifest = json.loads(connection.execute("SELECT manifest_json FROM workflow_artifacts WHERE run_id=? AND kind='input' ORDER BY rowid LIMIT 1", (run_id,)).fetchone()[0])
        attempt = connection.execute('SELECT selected_attempt_id FROM tasks WHERE task_id=?', (run_id,)).fetchone()[0]
        return run_id, manifest, attempt

    def test_floor_created_descriptions_become_goals_with_original_event_times(self):
        fixture = load_fixture(self.root / 'goal-stock')
        load_delivered_stock(fixture)
        # The released writer normalized the submitted whitespace before it
        # stored the event; the migration preserves that stored value.
        expected_body = 'Goal from the 0.54.1 writer. Preserve this line.'
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            connection.row_factory = sqlite3.Row
            source_events = list(connection.execute(
                "SELECT payload_json,created_at FROM events WHERE kind='workflow.macro_task_created' ORDER BY seq"))
            delivered_macro = connection.execute(
                'SELECT macro_task_id FROM workflow_runs WHERE run_id=?',
                (fixture['deliveredStockRunId'],)).fetchone()[0]
            # Distinguish the retained event time from the independent display
            # row's time; the floor writer's event and sealed inputs stay intact.
            connection.execute('UPDATE macro_tasks SET created_at=? WHERE macro_task_id=?',
                               ('2026-01-05T00:00:01.000Z', delivered_macro))
            source_macros = [tuple(row) for row in connection.execute(
                'SELECT macro_task_id,title,project_id,created_at,activity_seq,activity_at '
                'FROM macro_tasks ORDER BY rowid')]
            paths = list(connection.execute(
                "SELECT m.project_path,(SELECT json_extract(t.spec_json,'$.cwd')"
                " FROM workflow_runs r JOIN tasks t ON t.task_id=r.run_id"
                " WHERE r.macro_task_id=m.macro_task_id ORDER BY r.created_at,r.rowid LIMIT 1) AS source_cwd"
                " FROM macro_tasks m"))
            self.assertEqual(len(paths), 3)
            for row in paths:
                self.assertEqual(row['project_path'], row['source_cwd'])
        self.assertEqual(len(source_events), 3)
        descriptions = {json.loads(row['payload_json'])['macroTaskId']:
                        (json.loads(row['payload_json'])['description'], row['created_at'])
                        for row in source_events}
        self.assertEqual(descriptions[delivered_macro], (expected_body, '2026-01-05T00:00:00.000Z'))
        self.assertEqual([body for macro_id, (body, _at) in descriptions.items()
                          if macro_id != delivered_macro], [None, None])

        upgrade_state(fixture['state'])
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM events WHERE kind='workflow.macro_task_created'").fetchone()[0], 0)
            self.assertEqual(list(connection.execute(
                'SELECT macro_task_id,revision,body,created_at FROM macro_task_goals')),
                [(delivered_macro, 1, expected_body, '2026-01-05T00:00:00.000Z')])
            self.assertEqual([tuple(row) for row in connection.execute(
                'SELECT macro_task_id,title,project_id,created_at,activity_seq,activity_at '
                'FROM macro_tasks ORDER BY rowid')], source_macros)
            self.assertEqual([row[0] for row in connection.execute(
                'SELECT project_cwd FROM macro_tasks ORDER BY rowid')], [row['source_cwd'] for row in paths])
            self.assertTrue(all(row[0] for row in connection.execute(
                'SELECT repository_path FROM macro_tasks')))
            self.assertNotIn('source_host_id', {row[1] for row in connection.execute('PRAGMA table_info(macro_tasks)')})

    def test_delivered_v3_stock_continues_and_is_accepted_after_upgrade(self):
        from admission import admit_board
        from support import FakeClock, InProcessBoard

        fixture = load_fixture(self.root / 'delivered-v3')
        load_delivered_stock(fixture)
        run_id = fixture['deliveredStockRunId']
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            raw, state = connection.execute('SELECT workspace_manifest_json,state FROM workflow_runs WHERE run_id=?',
                                            (run_id,)).fetchone()
            self.assertEqual(state, 'delivered')
            self.assertEqual(json.loads(raw)['version'], 3)
            archived = [tuple(row) for row in connection.execute(
                'SELECT artifact_id,manifest_json FROM workflow_artifacts WHERE run_id=? ORDER BY rowid', (run_id,))]
            archived_turns = [tuple(row) for row in connection.execute(
                'SELECT turn_id,input_json FROM workflow_turns WHERE run_id=? ORDER BY turn_index', (run_id,))]
        upgrade_state(fixture['state'])
        with sqlite3.connect(fixture['state'] / 'board.sqlite3') as connection:
            connection.row_factory = sqlite3.Row
            self.assertEqual([tuple(row) for row in connection.execute(
                "SELECT artifact_id,manifest_json FROM workflow_artifacts WHERE run_id=? AND content_form='sealed-inline-v1' ORDER BY rowid",
                (run_id,))], archived)
            self.assertEqual([tuple(row) for row in connection.execute(
                'SELECT turn_id,input_json FROM workflow_turns WHERE run_id=? ORDER BY turn_index', (run_id,))],
                archived_turns)
            for row in connection.execute('SELECT * FROM workflow_artifacts WHERE run_id=? ORDER BY rowid',
                                          (run_id,)):
                self.assertEqual(row['content_form'], 'sealed-inline-v1')
                self.assertEqual(artifact_manifest(fixture['state'], row), json.loads(row['manifest_json']))
            self.assertEqual({row[0] for row in connection.execute(
                'SELECT DISTINCT result_form FROM attempts WHERE task_id=? AND result_json IS NOT NULL', (run_id,))},
                {'archived-report-v1'})
        board = InProcessBoard(fixture['state'], clock=FakeClock('2026-01-05T00:10:00.000Z'))
        self.addCleanup(board.close)
        view = board.call('workflow_get', {'runId': run_id})
        self.assertEqual(view['state'], 'delivered')
        old_manifest = json.loads(raw)
        self.assertTrue(workspace.verify(old_manifest, state_dir=fixture['state'])['valid'])
        board.call('workflow_continue', {
            'runId': run_id, 'artifactId': view['finalArtifactId'],
            'input': 'Finish the read-only review',
        })
        board.store.workflow.prepare_continuation_workspace({'runId': run_id})
        nonce = 'schema33-fixture-nonce'
        claim = admit_board(board, {'nonce': nonce, 'runId': run_id})['claim']
        self.assertIsNotNone(claim)
        attempt, turn = claim['attempt'], claim['turn']
        manifest = turn_manifest(fixture['state'], turn['input'])
        seal = workspace.seal(fixture['state'], manifest, run_id, attempt['attemptId'])
        session_id = (turn['input']['previousSessionId'] if turn['resumeMode'] == 'native-session'
                      else 'fixture-schema33-continued')
        record = {
            'version': TURN_OUTPUT_VERSION, 'taskId': run_id, 'attemptId': attempt['attemptId'],
            'generation': attempt['generation'], 'turnId': turn['turnId'],
            'resumeMode': turn['resumeMode'],
            'previousSessionId': turn['input']['previousSessionId'],
            'sessionId': session_id, 'promptSha256': 'a' * 64,
            'inputSha256': turn['inputSha256'],
            'outcome': {'disposition': 'completed', 'summary': 'Review completed', 'needed': None},
            'provenance': {'harness': 'codex', 'turnEnd': 'completed',
                           'outputSchemaValidated': True, 'finalMessageCompleted': True,
                           'nativeTurnStarted': True, 'nativeTurnCompleted': True,
                           'nativeThreadId': session_id,
                           'nativeTurnId': 'fixture-schema33-native-turn',
                           'finalItemId': 'fixture-item', 'eventSeq': 2},
        }
        board.call('execution_result', {
            'attemptId': attempt['attemptId'], 'generation': attempt['generation'], 'nonce': nonce,
            'status': 'ok', 'exitCode': 0, 'shutdownConfirmed': True,
            'result': {'status': 'ok', 'turn': record,
                       'workspaceSeal': record_reference(fixture['state'], seal), 'processState': {'shutdownConfirmed': True}, 'fixture': True},
        })
        delivered = board.call('workflow_get', {'runId': run_id})
        self.assertEqual(delivered['state'], 'delivered')
        with board.store.db.read() as connection:
            new_turn = connection.execute('SELECT * FROM workflow_turns WHERE turn_id=?',
                                          (turn['turnId'],)).fetchone()
            self.assertEqual(json.loads(new_turn['input_json'])['version'], 4)
            self.assertEqual((new_turn['workspace_id'], new_turn['workspace_manifest_sha256']),
                             (manifest['workspaceId'], manifest['manifestSha256']))
            self.assertEqual(connection.execute('SELECT result_form FROM attempts WHERE attempt_id=?',
                                                (attempt['attemptId'],)).fetchone()[0], 'current-report-v2')
            continuation = connection.execute(
                'SELECT * FROM workflow_continuations WHERE turn_id=?', (turn['turnId'],)).fetchone()
            self.assertEqual((continuation['workspace_id'], continuation['workspace_manifest_sha256']),
                             (manifest['workspaceId'], manifest['manifestSha256']))
            self.assertIn(continuation['workspace_facts_role'], ('owner', 'reference'))
            new_output = connection.execute(
                "SELECT * FROM workflow_artifacts WHERE attempt_id=? AND kind='output'",
                (attempt['attemptId'],)).fetchone()
            self.assertEqual(new_output['content_form'], 'record-reference')
            self.assertIsNone(new_output['manifest_json'])
            self.assertEqual(artifact_manifest(fixture['state'], new_output)['snapshotSha256'],
                             seal['snapshotSha256'])
        target_repository = fixture['fixtureRoot'] / 'repository'
        _git(target_repository, 'checkout', '-b', 'fixture-schema33-integration')
        target = {'path': str(target_repository), 'ref': 'refs/heads/fixture-schema33-integration'}
        verified = workspace.integration_verify(
            seal, original_input=old_manifest, final_input=manifest, before_commit=old_manifest['inputCommit'], **target)
        self.assertTrue(verified['verified'])
        accepted = board.call('workflow_accept', {
            'runId': run_id, 'artifactId': delivered['finalArtifactId'],
            'target': target,
            'beforeCommit': old_manifest['inputCommit'],
            'note': 'Accepted after the v3 continuation',
        })
        self.assertEqual(accepted['state'], 'accepted')
        self.assertTrue(accepted['integrationId'])
        with board.store.db.read() as connection:
            integration = connection.execute('SELECT artifact_id FROM workflow_integrations WHERE integration_id=?',
                                             (accepted['integrationId'],)).fetchone()
            self.assertEqual(integration['artifact_id'], delivered['finalArtifactId'])
            binding = connection.execute('SELECT response_kind,response_id FROM workflow_artifacts WHERE artifact_id=?',
                                         (delivered['finalArtifactId'],)).fetchone()
            self.assertEqual(tuple(binding), ('accept', accepted['integrationId']))


    def insert_retained_native_selections(self, fixture, connection):
        selected = {}
        for key, adapter in (('delivered', 'command'), ('accepted', 'external')):
            run_id = fixture['stableIds'][key]
            original = json.loads(connection.execute(
                'SELECT spec_json FROM tasks WHERE task_id=?', (run_id,)
            ).fetchone()[0])
            for field in ('harness', 'provider', 'model', 'effort'):
                original.pop(field, None)
            original['adapter'] = adapter
            original_raw = _json(original)
            payload = _json({'source': 'original-explicit', 'adapter': adapter})
            connection.execute('UPDATE tasks SET adapter=? WHERE task_id=?', (adapter, run_id))
            connection.execute('UPDATE attempts SET adapter=? WHERE task_id=?', (adapter, run_id))
            connection.execute('UPDATE tasks SET spec_json=?,input_fingerprint=? WHERE task_id=?',
                               (original_raw, hashlib.sha256(original_raw.encode()).hexdigest(), run_id))
            connection.execute('UPDATE workflow_runs SET buddy_json=NULL WHERE run_id=?', (run_id,))
            connection.execute("UPDATE events SET kind='workflow.execution_selected',payload_json=?"
                               " WHERE task_id=? AND kind='workflow.buddy_selected'", (payload, run_id))
            event = connection.execute(
                "SELECT seq FROM events WHERE task_id=? AND kind='workflow.execution_selected'", (run_id,)
            ).fetchone()
            self.assertIsNotNone(event)
            selected[run_id] = (adapter, event[0])
        connection.commit()
        return selected


    def test_retained_execution_rows_remain_readable_with_no_buddy(self):
        fixture, connection = self.restored('read-old-executions')
        selections = self.insert_retained_native_selections(fixture, connection)
        turns = {}
        for run_id, (adapter, _seq) in selections.items():
            for row in connection.execute('SELECT turn_id,input_json FROM workflow_turns WHERE run_id=?', (run_id,)).fetchall():
                payload = json.loads(row['input_json'])
                payload['context']['buddy'] = {'adapter': adapter}
                raw = json.dumps(payload)
                turns[row['turn_id']] = raw
                connection.execute('UPDATE workflow_turns SET input_json=? WHERE turn_id=?',
                                   (raw, row['turn_id']))
                connection.execute("UPDATE attempts SET result_json=json_set(result_json,'$.result.turn.inputSha256',?)"
                                   " WHERE attempt_id=(SELECT attempt_id FROM workflow_turns WHERE turn_id=?)",
                                   (hashlib.sha256(raw.encode()).hexdigest(), row['turn_id']))
        self.assertTrue(turns)
        connection.commit()
        store = BoardStore(fixture['state'])
        store.initialize()
        self.addCleanup(store.db.close)
        listed = store.task_list({})
        listed_rows = {row['runId']: row for row in listed['runs']}
        for run_id, (adapter, _seq) in selections.items():
            with self.subTest(adapter=adapter):
                workflow = store.workflow.get({'runId': run_id, 'includeAudit': True})
                task = store.task_get({'runId': run_id})['task']
                self.assertIsNone(workflow['buddy'])
                for view in (task, listed_rows[run_id]):
                    self.assertIsNone(view['lineage']['buddy'])
                self.assertNotIn('adapter', workflow)
                self.assertEqual(listed_rows[run_id]['adapter'], adapter)
                self.assertIsNone(task['lineage']['buddy'])
                self.assertEqual(task['adapter'], adapter)
                self.assertIsNone(workflow['currentTurn']['buddy'])
                for turn in [*workflow['turns'], *workflow['audit']['turns']]:
                    self.assertIsNone(turn['buddy'])
        self.assertEqual(dict(connection.execute('SELECT turn_id,input_json FROM workflow_turns WHERE turn_id IN ('
                                                + ','.join('?' for _ in turns) + ')', list(turns))), turns)


    def test_public_operation_stock_retains_source_schema_and_history_hashes(self):
        fixture, connection = self.restored(migrate=False)
        self.assertEqual(fixture['sourceCommit'], '4de1dd9478980e924a4a86b2c50aaca33e33b79d')
        self.assertEqual(fixture['sourceVersion'], '0.54.1')
        self.assertEqual(fixture['schemaVersion'], UPGRADE_FLOOR_SCHEMA)
        self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],
                         str(UPGRADE_FLOOR_SCHEMA))
        self.assertEqual({row[0] for row in connection.execute('SELECT key FROM meta')},
                         {'schema_version', 'capability_secret'})
        self.assertEqual(tuple(connection.execute(
            "SELECT author_role,author_id FROM messages ORDER BY rowid LIMIT 1").fetchone()),
            ('console', 'f' * 24))
        self.assertEqual({row[0] for row in connection.execute('SELECT author_role FROM messages')},
                         {None, 'console', 'lead'})
        schema = [list(row) for row in connection.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]
        encoded = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        self.assertEqual(hashlib.sha256(encoded).hexdigest(), fixture['schemaSha256'])
        for row in connection.execute("SELECT w.input_json,a.result_json FROM workflow_turns w"
                                      " JOIN attempts a ON a.attempt_id=w.attempt_id WHERE w.state='returned'"):
            self.assertEqual(_sha(row[0].encode()), json.loads(row[1])['result']['turn']['inputSha256'])
        sealed_manifests = []
        for _, run_id in fixture['stableIds'].items():
            row = connection.execute('SELECT workspace_manifest_json FROM workflow_runs WHERE run_id=?', (run_id,)).fetchone()
            manifest = json.loads(row[0])
            sealed_manifests.append(manifest)
            for artifact in connection.execute('SELECT * FROM workflow_artifacts WHERE run_id=?', (run_id,)):
                if artifact['kind'] == 'output':
                    output = json.loads(artifact['manifest_json'])
                    self.assertTrue(output['ref'].startswith('refs/hey-my-buddy/workspaces/'))
                    self.assertEqual(_git(Path(manifest['snapshot']['repositoryPath']), 'rev-parse', output['ref']), output['commit'])
                    self.assertEqual(_git(Path(manifest['snapshot']['repositoryPath']), 'rev-parse', output['commit'] + '^{tree}'), output['tree'])
                    self.assertEqual(_sha(native_path(Path(output['diffPath'])).read_bytes()), output['diffSha256'])
                    self.assertEqual(_sha(_json(output['snapshot']).encode()), output['snapshotSha256'])
                elif artifact['kind'] == 'shared-refs':
                    record = json.loads(artifact['manifest_json'])
                    self.assertEqual(record['manifestSha256'], WorkflowCoordinator.shared_refs_record_digest(record))
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM workflow_host_conclusions').fetchone()[0], 4)
        self.assertEqual({row[0] for row in connection.execute('SELECT enabled FROM buddies')}, {0, 1})
        self.assertEqual({row[0] for row in connection.execute(
            'SELECT mode FROM evaluation_preferences')}, {'pin', 'exclude'})
        self.assertEqual(dict(connection.execute('SELECT run_id,state FROM workflow_runs')),
                         {**{fixture['stableIds'][key]: value for key, value in
                          (('delivered', 'concluded'), ('accepted', 'accepted'),
                           ('failed', 'concluded'), ('cancelled', 'cancelled'))},
                          **{fixture['stockIds'][key]: 'accepted' for key in ('adopted', 'verified', 'helper', 'lead')},
                          fixture['fixStock']['target']: 'accepted',
                          **{fixture['fixStock'][key]: 'cancelled' for key in ('first', 'second')},
                          fixture['stockIds']['helperParent']: 'concluded',
                          fixture['stockIds']['leadOwned']: 'concluded',
                          **{fixture['stockIds'][key]: 'cancelled' for key in ('scopeParent', 'scopeHelper')},
                          **{entry['runId']: 'failed' for entry in fixture['edgeStock'].values()}})
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('queued','running')").fetchone()[0], 0)
        self.assertEqual({row[0] for row in connection.execute(
            "SELECT json_extract(execution_workspace_json,'$.kind') FROM workflow_runs")}, {'existing', 'worktree'})
        self.assertEqual([row[0] for row in connection.execute('SELECT buddy_id FROM router_buddies ORDER BY position')], fixture['routerBuddyIds'])
        self.assertEqual(tuple(connection.execute(
            'SELECT default_mode,budget_preset,retry_interval_seconds FROM router_settings').fetchone()),
            ('review', 'deep', 47))
        for table in ('buddies', 'evaluation_preferences', 'model_service_notes',
                      'model_service_concurrency', 'harness_health'):
            self.assertGreater(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0, table)
        upgrade_state(fixture['state'])
        for manifest in sealed_manifests:
            workspace.verify(manifest, state_dir=fixture['state'])


    def test_host_seal_replays_without_overwriting_worker_stock(self):
        fixture, connection = self.restored()
        run_id, manifest, attempt = self.sample(fixture, connection)
        output = json.loads(connection.execute("SELECT manifest_json FROM workflow_artifacts WHERE run_id=? AND kind='output'", (run_id,)).fetchone()[0])
        worker_file = Path(output['diffPath']).with_name('output.json')
        before = native_path(worker_file).read_bytes()
        sealed = workspace.host_seal(fixture['state'], manifest, run_id, attempt)
        self.assertEqual(sealed['kind'], 'host-output')
        self.assertNotEqual(Path(sealed['diffPath']).parent, worker_file.parent)
        self.assertEqual(workspace.host_seal(fixture['state'], manifest, run_id, attempt), sealed)
        self.assertEqual(native_path(worker_file).read_bytes(), before)


    def test_portable_roots_rebind_stable_identities_without_changing_native_history(self):
        first, c1 = self.restored('first')
        # Git for Windows limits the UTF-8 gitdir pointer even with longpaths;
        # leave room for the check runner's private root and keep non-ASCII.
        second, c2 = self.restored('私 库')
        _, m1, _ = self.sample(first, c1)
        _, m2, _ = self.sample(second, c2)
        self.assertNotEqual(m1['workspaceId'], m2['workspaceId'])
        self.assertNotEqual(m1['repositoryId'], m2['repositoryId'])
        self.assertNotEqual(m1['checkoutId'], m2['checkoutId'])
        self.assertNotEqual(m1['manifestSha256'], m2['manifestSha256'])
        workspace.verify(m1, state_dir=first['state'])
        workspace.verify(m2, state_dir=second['state'])
        for field in ('outcome', 'provenance', 'promptSha256'):
            query = f"SELECT json_extract(result_json,'$.result.turn.{field}') FROM attempts ORDER BY attempt_id"
            self.assertEqual([tuple(row) for row in c1.execute(query)], [tuple(row) for row in c2.execute(query)])
        with self.assertRaises(ValueError):
            load_fixture(first['state'])


    def test_floor_requires_explicit_upgrade_and_matches_fresh_structure(self):
        fixture, connection = self.restored(migrate=False)
        state = fixture['state']
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(state)
        old_rows = {name: [tuple(row) for row in connection.execute(f'SELECT rowid,* FROM "{name}" ORDER BY rowid')]
                    for name in before['tables']}
        old_columns = {name: ['rowid', *(row[1] for row in connection.execute(f'PRAGMA table_info(\"{name}\")'))] for name in before['tables']}
        macro_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(macro_tasks)')]]
        task_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(tasks)')]]
        identity_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(attempt_process_identities)')]]
        cleanup_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(workspace_cleanup_plans)')]]
        reservation_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(workspace_reservations)')]]
        integration_columns = ['rowid', *[row[1] for row in connection.execute('PRAGMA table_info(workflow_integrations)')]]
        sealed_roots = {}
        for (raw,) in connection.execute('SELECT workspace_manifest_json FROM workflow_runs'):
            manifest = json.loads(raw)
            sealed_roots[manifest['workspaceId'], manifest['manifestSha256']] = manifest['checkoutRoot']
        for (raw,) in connection.execute("SELECT manifest_json FROM workflow_artifacts WHERE kind IN ('input','turn-input')"):
            manifest = json.loads(raw)
            sealed_roots[manifest['workspaceId'], manifest['manifestSha256']] = manifest['checkoutRoot']
        releases = dict(connection.execute(
            "SELECT w.reservation_id,h.created_at FROM workspace_reservations w"
            " JOIN workflow_host_conclusions h ON h.run_id=w.holder_task_id"
            " JOIN workflow_runs r ON r.run_id=h.run_id WHERE w.state='held' AND r.state='concluded'"))
        self.assertTrue(releases)
        deleted_plans = {row['plan_id'] for row in connection.execute(
            "SELECT * FROM workspace_cleanup_plans WHERE state IN ('planned','blocked')")}
        retained_commands = {row['command_id'] for row in connection.execute(
            "SELECT command_id FROM commands WHERE kind NOT GLOB 'workflow.*'")}
        retained_events = {row['seq'] for row in connection.execute('SELECT * FROM events')
                           if row['kind'] != 'workflow.macro_task_created'
                           and json.loads(row['payload_json']).get('planId') not in deleted_plans}
        old_project_id = json.loads(connection.execute(
            'SELECT workspace_manifest_json FROM workflow_runs LIMIT 1').fetchone()[0])['repositoryId']
        marker_blob = hashlib.sha1(b'blob ' + str(len(old_project_id)).encode() + b'\0'
                                   + old_project_id.encode()).hexdigest()
        git_root = fixture['fixtureRoot'].relative_to(state) / 'repository/.git'
        project_files = {git_root / 'refs/hey-my-buddy/project',
                         git_root / 'objects' / marker_blob[:2] / marker_blob[2:]}

        def state_files():
            return {p.relative_to(native_path(state)): p.read_bytes() for p in native_path(state).rglob('*')
                    if p.is_file() and not p.name.startswith('board.sqlite3')
                    and p.relative_to(native_path(state)) not in project_files}

        files = state_files()
        self.assertEqual(before['schema'], UPGRADE_FLOOR_SCHEMA)
        with self.assertRaises(Corruption):
            Database(state).initialize()
        self.assertEqual(upgrade.preflight(state, contract_changed=True)['schema'], UPGRADE_FLOOR_SCHEMA)
        with self.assertRaises(BoardError) as caught:
            upgrade.preflight(state, contract_changed=False)
        self.assertEqual(caught.exception.code, 'UNSUPPORTED_SCHEMA')
        self.assertEqual(upgrade_state(state), {'sourceSchema': UPGRADE_FLOOR_SCHEMA, 'targetSchema': SCHEMA_VERSION})
        self.assertEqual(upgrade.idle_snapshot(state)['schema'], SCHEMA_VERSION)
        for changed in (False, True):
            self.assertEqual(upgrade.preflight(state, contract_changed=changed)['schema'], SCHEMA_VERSION)
        current = Database(state)
        self.addCleanup(current.close)
        current.initialize()
        current.initialize()
        fresh = Database(self.root / 'fresh')
        self.addCleanup(fresh.close)
        fresh.initialize()
        with fresh.read() as baseline:
            query = 'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'
            self.assertEqual([tuple(row) for row in connection.execute(query)],
                             [tuple(row) for row in baseline.execute(query)])
        after = upgrade.idle_snapshot(state)
        for name, original in old_rows.items():
            if name == 'sqlite_sequence':
                continue
            if name in ('model_service_concurrency', 'evaluation_catalog', 'catalog_current',
                        'catalog_pending', 'catalog_observations', 'provider_cooling'):
                if name != 'catalog_current':
                    self.assertNotIn(name, after['tables'])
                continue
            if name == 'model_service_notes':
                self.assertGreater(len(original), 0)
                self.assertIsNone(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='model_notes'").fetchone())
                continue
            if name == 'workflow_children':
                self.assertTrue(original)
                self.assertNotIn(name, after['tables'])
                continue
            table = 'workflow_cancellations' if name == 'workflow_host_conclusions' else name
            actual = [tuple(row) for row in connection.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid')]
            if name == 'meta':
                self.assertEqual([(row[1], row[2]) for row in actual if row[1] != 'schema_version'],
                                 [(row[1], row[2]) for row in original if row[1] != 'schema_version'])
            elif name in ('attempts', 'workflow_runs', 'workflow_continuations', 'workflow_turns', 'workflow_artifacts'):
                changed = {'workspace_manifest_json', 'manifest_sha256'}
                if name == 'workflow_runs':
                    changed.update(('execution_workspace_json', 'active_request_id'))
                if name == 'workflow_continuations':
                    changed.update(('kind', 'request_id'))
                actual_columns = ['rowid', *(row[1] for row in connection.execute(f'PRAGMA table_info("{name}")'))]
                keep = [column for column in old_columns[name] if column in actual_columns and column not in changed]
                expected = [{column: row[old_columns[name].index(column)] for column in keep} for row in original]
                if name == 'workflow_runs':
                    reopened_runs = {
                        row[0] for row in connection.execute(
                            "SELECT DISTINCT run_id FROM workflow_workspace_conflicts WHERE state='open'"
                        )
                    }
                    self.assertEqual(reopened_runs, {'00000000-0000-0000-0000-00000000011b'})
                    for row in expected:
                        if row['run_id'] in reopened_runs and row['state'] == 'cancelled':
                            row['state'] = 'awaiting-host'
                        else:
                            row['state'] = {'concluded': 'cancelled', 'cancelled': 'interrupted'}.get(row['state'], row['state'])
                if name == 'workflow_artifacts':
                    for row in expected:
                        if row.get('response_kind') == 'conclude':
                            row['response_kind'] = 'cancel'
                self.assertEqual([{column: row[actual_columns.index(column)] for column in keep} for row in actual], expected, name)
            elif name == 'workflow_host_conclusions':
                columns = ['rowid', *(row[1] for row in connection.execute('PRAGMA table_info(workflow_cancellations)'))]
                expected = []
                for row in original:
                    values = dict(zip(old_columns[name], row))
                    values['cancellation_id'] = values['conclusion_id']
                    if values['execution_status'] == 'cancelled':
                        values['execution_status'] = 'interrupted'
                    expected.append(tuple(values[column] for column in columns))
                self.assertEqual(actual, expected)
            elif name == 'macro_tasks':
                actual_columns = ['rowid', *(row[1] for row in connection.execute('PRAGMA table_info(macro_tasks)'))]
                keep = [column for column in macro_columns if column in actual_columns]
                self.assertEqual([tuple(row[actual_columns.index(column)] for column in keep) for row in actual],
                                 [tuple(row[macro_columns.index(column)] for column in keep) for row in original])
            elif name == 'tasks':
                removed = {'required_capabilities', 'exclusive_resources', 'expected_seconds', 'queue_reason',
                           'router_budget_seconds', 'owner', 'spec_json', 'input_fingerprint'}
                keep = [i for i, column in enumerate(task_columns) if column not in removed]
                actual_columns = ['rowid', *(row[1] for row in connection.execute('PRAGMA table_info(tasks)'))]
                names = [task_columns[i] for i in keep]
                current_runs = dict(connection.execute('SELECT run_id,state FROM workflow_runs'))
                expected = []
                for row in original:
                    values = dict(zip(task_columns, row))
                    if values['state'] == 'concluded':
                        values['state'] = 'cancelled'
                    elif values['state'] == 'cancelled' and current_runs.get(values['task_id']) in ('interrupted', 'awaiting-host'):
                        values['state'] = 'interrupted'
                    expected.append(tuple(values[column] for column in names))
                self.assertEqual([tuple(row[actual_columns.index(column)] for column in names) for row in actual],
                                 expected)
            elif name == 'attempt_reminders':
                retained = ('rowid', 'reminder_id', 'attempt_id', 'silence_started_at',
                            'last_native_event_at', 'tool_in_progress', 'created_at', 'delivery_id')
                expected = [dict(zip(old_columns[name], row)) for row in original]
                self.assertEqual(actual, [tuple(row[column] for column in retained)
                                          for row in expected if row['kind'] == 'native-silence'])
            elif name == 'attempt_process_identities':
                keep = [i for i, column in enumerate(identity_columns) if column != 'process_group_id']
                self.assertEqual(actual, [tuple(row[i] for i in keep) for row in original])
            elif name == 'workspace_cleanup_plans':
                expected = []
                for row in original:
                    value = dict(zip(cleanup_columns, row))
                    if value['plan_id'] in deleted_plans:
                        continue
                    evidence = json.loads(value['evidence_json'])
                    workspace = evidence['workspace']
                    allocation = workspace['allocation']
                    self.assertEqual(set(evidence), {'acceptance', 'attemptId', 'finalArtifactId',
                                                     'hostConclusion', 'integrationId', 'ownerGeneration',
                                                     'shutdown', 'workspace'})
                    self.assertEqual(set(workspace), {'allocation', 'attachedBranch', 'checkoutId',
                                                      'eligible', 'kind', 'locked', 'manifestWorkspaceId',
                                                      'reasons', 'repositoryId', 'sealedObservation',
                                                      'unsealedPaths', 'workspaceId', 'worktree'})
                    self.assertEqual(set(allocation), {'checkoutId', 'kind', 'manifestSha256',
                                                       'manifestWorkspaceId', 'path', 'repositoryId', 'workspaceId'})
                    self.assertEqual(set(json.loads(value['result_json'])), {'alreadyRemoved'})
                    value['evidence_json'] = {
                        **{key: evidence[key] for key in ('acceptance', 'attemptId', 'finalArtifactId',
                                                          'hostConclusion', 'integrationId',
                                                          'shutdown')},
                        'workspace': {
                            **{key: workspace[key] for key in ('attachedBranch', 'eligible', 'kind', 'locked',
                                                                'manifestWorkspaceId', 'reasons',
                                                                'sealedObservation', 'unsealedPaths',
                                                                'workspaceId', 'worktree')},
                            'projectId': workspace['repositoryId'],
                            'allocation': {
                                **{key: allocation[key] for key in ('kind', 'manifestSha256',
                                                                     'manifestWorkspaceId', 'path', 'workspaceId')},
                                'projectId': allocation['repositoryId'],
                            },
                        },
                    }
                    for removed in ('checkout_id', 'repository_id', 'expires_at', 'command_id'):
                        value.pop(removed)
                    expected.append(value)
                after_columns = ['rowid', *[column[1] for column in connection.execute('PRAGMA table_info(workspace_cleanup_plans)')]]
                for row, value in zip(actual, expected, strict=True):
                    observed = dict(zip(after_columns, row))
                    observed['evidence_json'] = json.loads(observed['evidence_json'])
                    self.assertEqual(observed, value)
            elif name == 'workspace_reservations':
                expected = []
                for row in original:
                    value = dict(zip(reservation_columns, row))
                    if value['reservation_id'] in releases:
                        value.update(state='released', released_at=releases[value['reservation_id']])
                    value['checkout_root'] = sealed_roots[value['workspace_id'], value['manifest_sha256']]
                    for removed in ('checkout_id', 'repository_id', 'path', 'holder_kind', 'parent_run_id'):
                        value.pop(removed)
                    expected.append(value)
                after_columns = ['rowid', *[column[1] for column in connection.execute('PRAGMA table_info(workspace_reservations)')]]
                self.assertEqual([dict(zip(after_columns, row)) for row in actual], expected)
            elif name == 'workflow_integrations':
                expected = []
                for row in original:
                    value = dict(zip(integration_columns, row))
                    value.pop('target_repository_id')
                    value['target_project_id'] = None
                    value.pop('target_checkout_id')
                    value.pop('command_id')
                    expected.append(value)
                after_columns = ['rowid', *[column[1] for column in connection.execute('PRAGMA table_info(workflow_integrations)')]]
                self.assertEqual([dict(zip(after_columns, row)) for row in actual], expected)
            elif name == 'workflow_requests':
                columns = old_columns[name]
                for row in original:
                    request = dict(zip(columns, row))
                    current = connection.execute('SELECT rowid,* FROM workflow_requests WHERE request_id=?',
                                                 (request['request_id'],)).fetchone()
                    if request['kind'] in ('helper-report', 'helper-attention'):
                        self.assertIsNone(current)
                        continue
                    self.assertEqual((current['rowid'], current['run_id']), (request['rowid'], request['run_id']))
                    payload = json.loads(request['payload_json'])
                    payload.pop('suggestedBuddyId', None)
                    if request['summary'] is not None:
                        self.assertEqual(current['summary'], legacy_request_needed(request['summary'], payload))
                        for field in ('summary', 'attempted', 'neededWork', 'expectedArtifacts', 'acceptance'):
                            payload.pop(field, None)
                    self.assertEqual(json.loads(current['payload_json']), payload)
                    decision = json.loads(request['decision_json']) if request['decision_json'] else None
                    if decision and 'resolution' in decision:
                        self.assertEqual(current['state'], 'resolved')
                        self.assertEqual(json.loads(current['resolution_json']), {**decision, 'legacy': True})
                    elif decision and 'decision' in decision:
                        self.assertEqual(current['state'], 'superseded')
                        self.assertIsNone(current['resolution_json'])
                    else:
                        self.assertEqual(current['state'], request['state'])
                    self.assertIsNone(current['response_kind'])
                    self.assertIsNone(current['response_id'])
                original_ids = {dict(zip(columns, row))['request_id'] for row in original}
                added = [
                    row for row in connection.execute('SELECT * FROM workflow_requests ORDER BY rowid')
                    if row['request_id'] not in original_ids
                ]
                self.assertEqual(len(added), 1)
                self.assertEqual(
                    (added[0]['run_id'], added[0]['state'], added[0]['reason_code'],
                     json.loads(added[0]['reason_params_json'])),
                    ('00000000-0000-0000-0000-00000000011b', 'open', 'workspace-scope-violation',
                     {'conflictIds': ['wsc-00000000-0000-0000-0000-000000000124']}),
                )
                self.assertEqual(
                    connection.execute(
                        'SELECT active_request_id FROM workflow_runs WHERE run_id=?',
                        ('00000000-0000-0000-0000-00000000011b',),
                    ).fetchone()[0],
                    added[0]['request_id'],
                )
            elif name in ('workflow_routes', 'workflow_scope_versions',
                          'workflow_workspace_conflicts', 'workflow_host_conclusions'):
                current_columns = ['rowid', *(row[1] for row in connection.execute(f'PRAGMA table_info("{name}")'))]
                keep = [column for column in old_columns[name] if column in current_columns]
                self.assertEqual([tuple(row[current_columns.index(column)] for column in keep) for row in actual],
                                 [tuple(row[old_columns[name].index(column)] for column in keep) for row in original])
            elif name == 'commands':
                self.assertEqual(actual, [row for row in original if row[1] in retained_commands])
            elif name == 'events':
                self.assertEqual(actual, [row for row in original if row[1] in retained_events])
            elif name == 'router_settings':
                current_columns = ['rowid', *(row[1] for row in connection.execute('PRAGMA table_info(router_settings)'))]
                keep = [column for column in old_columns[name] if column in current_columns]
                self.assertEqual([tuple(row[current_columns.index(column)] for column in keep) for row in actual],
                                 [tuple(row[old_columns[name].index(column)] for column in keep) for row in original])
                self.assertEqual(actual[0][current_columns.index('model_response_wait_seconds')], 60)
                self.assertEqual(actual[0][current_columns.index('maintenance_interval_seconds')], 3600)
                self.assertEqual(actual[0][current_columns.index('exploration_every')], 5)
            elif name == 'buddies':
                # The floor's three catalog models all had empty native descriptions.
                self.assertEqual({dict(zip(old_columns[name], row))['model'] for row in original},
                                 {'fixture-alpha', 'fixture-beta', 'fixture-gamma'})
                expected = []
                for row in original:
                    value = dict(zip(old_columns[name], row))
                    for removed in ('label', 'available', 'capabilities_json', 'context_window',
                                    'description', 'source', 'unavailable_code',
                                    'unavailable_params_json', 'unavailable_content'):
                        value.pop(removed)
                    value.update(alias=None, effort_rank=0, retired=0, node_id=connection.execute(
                        'SELECT node_id FROM execution_nodes WHERE is_local=1').fetchone()[0])
                    expected.append(value)
                columns = ['rowid', *[column[1] for column in connection.execute('PRAGMA table_info(buddies)')]]
                self.assertEqual([dict(zip(columns, row)) for row in actual], expected)
            elif name in ('harness_health', 'harness_account_reads', 'router_dispatches'):
                columns = ['rowid', *(row[1] for row in connection.execute(f'PRAGMA table_info("{name}")'))]
                common = [column for column in old_columns[name] if column in columns]
                self.assertEqual([tuple(row[columns.index(column)] for column in common) for row in actual],
                                 [tuple(row[old_columns[name].index(column)] for column in common) for row in original])
            elif name in ('decision_requests', 'router_requests'):
                columns = ['rowid', *(row[1] for row in connection.execute(f'PRAGMA table_info("{name}")'))]
                self.assertEqual([tuple(row[columns.index(column)] for column in old_columns[name])
                                  for row in actual], original, name)
                form = 'request_form' if name == 'decision_requests' else 'snapshot_form'
                self.assertTrue(all(row[columns.index(form)] == 'archived-inline-v1' for row in actual))
            else:
                self.assertEqual(actual, original, name)
                self.assertEqual(after['fingerprints'][name], before['fingerprints'][name], name)
        for name in ('maintenance_runs', 'domain_nodes', 'micro_task_classifications',
                     'kind_summaries', 'kind_summary_evidence', 'routing_judgments'):
            self.assertEqual(after['tables'][name], 0, name)
        self.assertNotIn('kind_summary_citations', after['tables'])
        with self.assertRaises(BoardError) as caught:
            upgrade_state(state)
        self.assertEqual(caught.exception.code, 'UNSUPPORTED_SCHEMA')
        self.assertEqual(upgrade.idle_snapshot(state), after)
        self.assertEqual(state_files(), files)

    def test_retained_catalog_becomes_bounded_model_service_stock(self):
        fixture, connection = self.restored('retained-catalog', migrate=False)
        old = {row['model']: dict(row) for row in connection.execute('SELECT * FROM buddies')}
        current = dict(connection.execute('SELECT harness,observation_id FROM catalog_current'))
        pending = {(row['harness'], row['provider'], row['model']): row['since']
                   for row in connection.execute('SELECT * FROM catalog_pending')}
        upgrade_state(fixture['state'])
        services = {row['model']: dict(row) for row in connection.execute('SELECT m.*,q.concurrency_limit FROM model_services m JOIN concurrency_groups q ON q.group_id=m.concurrency_group_id')}
        self.assertEqual(set(services), set(old))
        self.assertEqual(services['fixture-alpha']['description'], '')
        self.assertEqual(services['fixture-alpha']['concurrency_limit'], 3)
        self.assertEqual(services['fixture-alpha']['source_sequence'], current['codex'])
        self.assertEqual(json.loads(services['fixture-alpha']['input_modalities_json']), ['text'])
        self.assertEqual({(row['harness'], row['provider'], row['model']): row['pending_since']
                          for row in services.values() if row['pending_since']}, pending)
        self.assertEqual(connection.execute("SELECT sequence FROM catalog_current WHERE harness='codex'").fetchone()[0],
                         current['codex'])
        for table in ('evaluation_catalog', 'catalog_observations', 'catalog_pending',
                      'model_service_concurrency'):
            self.assertIsNone(connection.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone())

    def test_legacy_budget_stays_frozen_while_current_views_project_response_wait(self):
        from support import FakeClock, InProcessBoard

        fixture, connection = self.restored('budget-projections', migrate=False)
        run_id = fixture['stockIds']['helperParent']
        decision_id = connection.execute('SELECT current_routing_id FROM workflow_runs WHERE run_id=?',
                                         (run_id,)).fetchone()[0]
        frozen = [tuple(row) for row in connection.execute(
            'SELECT rowid,decision_id,round,snapshot_json,frozen_at FROM router_requests ORDER BY rowid')]
        legacy_budget = json.loads(connection.execute('SELECT snapshot_json FROM router_requests WHERE decision_id=?',
                                                       (decision_id,)).fetchone()[0])['facts']['budget']
        self.assertEqual(legacy_budget, {'preset': 'deep', 'timeoutSeconds': 600, 'toolCalls': 64, 'bytesRead': 2097152})
        upgrade_state(fixture['state'])
        board = InProcessBoard(fixture['state'], clock=FakeClock('2026-01-01T00:03:00.000Z'))
        self.addCleanup(board.close)
        old = board.call('workflow_get', {'runId': run_id, 'routingHistory': {}})
        # The floor pins alpha, which would select it without calling a Router.
        with board.store.db.write() as db:
            db.execute("DELETE FROM evaluation_preferences WHERE mode='pin'")
        submission = {'macroTaskId': 'standalone', 'title': 'Wait after upgrade',
                      'task': 'Compare current routing wait views', 'buddy': 'route',
                      'cwd': str(fixture['fixtureRoot'] / 'repository'), 'checkout': 'worktree',
                      'access': 'write', 'writeScope': ['.'], 'inputs': [], 'expectedSeconds': 1800}
        new = board.call('workflow_submit', {**submission})
        new = board.call('workflow_get', {'runId': new['runId'], 'routingHistory': {}})
        for view, expected_wait in ((old, None), (new, 60)):
            self.assertEqual(view['routing']['modelResponseWaitSeconds'], expected_wait, view['routing'])
            self.assertEqual(view['routingHistory']['entries'][0]['modelResponseWaitSeconds'], expected_wait)
            decision = board.call('selection_get', {'decisionId': view['routing']['decisionId']})['decision']
            self.assertEqual(decision['modelResponseWaitSeconds'], expected_wait)
            self.assertNotIn('budget', view['routing'])
            self.assertNotIn('budget', decision)
        timeline = board.call('macro_task_timeline', {'macroTaskId': old['macroTaskId']})
        spans = [span for span in timeline['spans'] if span['kind'] == 'routing' and span['decisionId'] == decision_id]
        self.assertTrue(spans)
        self.assertTrue(all(span['routing']['modelResponseWaitSeconds'] is None for span in spans))
        self.assertEqual([tuple(row) for row in connection.execute(
            'SELECT rowid,decision_id,round,snapshot_json,frozen_at FROM router_requests ORDER BY rowid')
                          if row['decision_id'] != new['routing']['decisionId']], frozen)
        self.assertTrue(all(row[0] == 'archived-inline-v1' for row in connection.execute(
            'SELECT snapshot_form FROM router_requests WHERE decision_id!=?',
            (new['routing']['decisionId'],))))
        archived_request = connection.execute(
            'SELECT request_form,requested_json FROM decision_requests WHERE decision_id=?',
            (decision_id,)).fetchone()
        self.assertEqual(archived_request['request_form'], 'archived-inline-v1')
        self.assertIn('inputTree', archived_request['requested_json'])
        historical_dispatch = connection.execute(
            'SELECT task_id FROM router_dispatches WHERE decision_id=? ORDER BY rowid DESC LIMIT 1',
            (decision_id,)).fetchone()
        if historical_dispatch is not None:
            document = router_sequence.dispatch(connection, historical_dispatch['task_id'])['document']
            self.assertEqual(document.get('executionWorkspaceForm'), 'archived-inline-v1')
            self.assertIn('inputTree', document['executionWorkspace'])

    def test_retry_of_upgraded_router_request_freezes_only_a_manifest_reference(self):
        from support import FakeClock, InProcessBoard

        fixture, connection = self.restored('archived-routing-retry', migrate=False)
        run_id = fixture['stockIds']['helperParent']
        decision_id = connection.execute('SELECT current_routing_id FROM workflow_runs WHERE run_id=?',
                                         (run_id,)).fetchone()[0]
        original = [tuple(row) for row in connection.execute(
            'SELECT round,snapshot_json,frozen_at FROM router_requests WHERE decision_id=? ORDER BY round',
            (decision_id,))]
        upgrade_state(fixture['state'])
        board = InProcessBoard(fixture['state'], clock=FakeClock('2026-01-01T00:03:00.000Z'))
        self.addCleanup(board.close)
        with board.store.db.write() as db:
            db.execute("DELETE FROM evaluation_preferences WHERE mode='pin'")
            row = board.store.decisions._row(db, decision_id)
            original_request = json.loads(row['requested_json'])
            self.assertNotIn('expectedSeconds', original_request)
            archived = original_request['executionWorkspace']
            self.assertIn('inputTree', archived)
            board.store.decisions._retry_selection(db, row,
                reason={'code': 'router-out-of-bounds', 'params': {}}, now=board.store.now())
            snapshots = db.execute(
                'SELECT round,snapshot_json,snapshot_form,frozen_at FROM router_requests'
                ' WHERE decision_id=? ORDER BY round', (decision_id,)).fetchall()
            self.assertEqual([(r['round'], r['snapshot_json'], r['frozen_at'])
                              for r in snapshots[:-1]], original)
            latest = snapshots[-1]
            expected = {key: archived[key] for key in ('workspaceId', 'manifestSha256')}
            self.assertEqual(latest['snapshot_form'], 'manifest-reference-v2')
            base_input = json.loads(latest['snapshot_json'])['baseInput']
            self.assertEqual(base_input['executionWorkspace'], expected)
            [stored_duration] = db.execute(
                "SELECT json_extract(spec_json, '$.expectedSeconds') FROM tasks WHERE task_id=?",
                (run_id,),
            ).fetchone()
            self.assertEqual(stored_duration, 1800)
            self.assertEqual(base_input['expectedSeconds'], stored_duration)
            task_id = db.execute(
                'SELECT task_id FROM router_dispatches WHERE decision_id=? AND round=?',
                (decision_id, latest['round'])).fetchone()[0]
            dispatch = router_sequence.dispatch(db, task_id)['document']
            self.assertEqual(dispatch['executionWorkspace'], expected)
            self.assertEqual(dispatch['executionWorkspaceForm'], 'manifest-reference-v2')
            self.assertEqual(dispatch['expectedSeconds'], stored_duration)
            retained = db.execute('SELECT requested_json,request_form FROM decision_requests WHERE decision_id=?',
                                  (decision_id,)).fetchone()
            self.assertEqual(retained['request_form'], 'archived-inline-v1')
            retained_request = json.loads(retained['requested_json'])
            retry_fields = {'selectionRetry', 'routingBasis', 'routerProblem'}
            self.assertEqual({key: value for key, value in retained_request.items() if key not in retry_fields},
                             {key: value for key, value in original_request.items() if key not in retry_fields})

    def test_failed_second_column_addition_rolls_back_the_whole_upgrade(self):
        fixture, connection = self.restored('failed-upgrade', migrate=False)
        state = fixture['state']
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(state)
        schema = [tuple(row) for row in connection.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]
        real_connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            additions = 0

            def execute(self, sql, parameters=(), /):
                if sql.startswith('ALTER TABLE router_settings ADD COLUMN'):
                    self.additions += 1
                    if self.additions == 2:
                        raise sqlite3.OperationalError('injected second column failure')
                return super().execute(sql, parameters)

        with mock.patch.object(schema_upgrade.sqlite3, 'connect',
                               side_effect=lambda *args, **kwargs: real_connect(*args, **kwargs, factory=FailingConnection)):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'injected second column failure'):
                upgrade_state(state)
        self.assertEqual(upgrade.idle_snapshot(state), before)
        self.assertEqual([tuple(row) for row in connection.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')], schema)
        self.assertEqual(connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],
                         str(UPGRADE_FLOOR_SCHEMA))
        self.assertEqual(upgrade_state(state)['targetSchema'], SCHEMA_VERSION)

    def test_started_verification_checks_retained_workflow_columns(self):
        fixture, connection = self.restored('projected-columns')
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(fixture['state'])
        target = self.root / 'runtimes' / ('b' * 32)
        write_runtime_entries(target, legacy=True)
        health = {'runtimeContentId': target.name, 'runtimeStable': True, 'schemaVersion': SCHEMA_VERSION}
        self.assertTrue(upgrade.verify_started(fixture['state'], target, health, before)['retainedDataFingerprints'])
        for table, column in (('workflow_runs', 'title'), ('workflow_requests', 'payload_json'),
                              ('workflow_turns', 'input_json')):
            with self.subTest(table=table):
                original = [tuple(row) for row in connection.execute(f'SELECT rowid,{column} FROM {table}')]
                if table == 'workflow_turns':
                    connection.execute("UPDATE workflow_turns SET input_json=json_set(input_json,'$.auditProbe','changed')")
                else:
                    connection.execute(f"UPDATE {table} SET {column}='changed'")
                connection.commit()
                with self.assertRaises(BoardError) as caught:
                    upgrade.verify_started(fixture['state'], target, health, before)
                self.assertEqual(caught.exception.details['tables'], [table])
                connection.executemany(f'UPDATE {table} SET {column}=? WHERE rowid=?',
                                       [(value, rowid) for rowid, value in original])
                connection.commit()


    def test_inquiry_stock_covers_the_current_message_forms(self):
        fixture, connection = self.restored('inquiry-stock')
        stock = fixture['inquiryStock']
        self.assertEqual(set(stock), {'journalAnsweredEarlier', 'journalAnsweredQueued',
            'journalAnsweredDelivered', 'journalAnsweredClaimed', 'journalDeliveredOnly',
            'journalNoEntry', 'dbDeliveredNoEntry', 'journalBindingMismatch',
            'missingJournal', 'unavailableOtherReason', 'existingUnavailable', 'leadAuthored'})
        rows = {row['inquiry_id']: dict(row) for row in connection.execute('SELECT * FROM messages')}
        self.assertEqual(set(rows), {item['inquiryId'] for item in stock.values()})

        def row_of(case):
            return rows[stock[case]['inquiryId']]

        answered = ('journalAnsweredEarlier', 'journalAnsweredQueued', 'journalAnsweredDelivered',
                    'journalAnsweredClaimed', 'unavailableOtherReason')
        for case in answered:
            row = row_of(case)
            with self.subTest(case=case):
                self.assertEqual(row['state'], 'answered')
                self.assertIsNone(row['reason_code'])
                answer = json.loads(row['answer_json'])
                self.assertEqual(answer['source'], 'bridge-journal')
                self.assertEqual(answer['via'], 'tool:hey_my_buddy_answer_inquiry')
                self.assertEqual(json.loads(row['delivery_json'])['via'], 'native:in-turn')
        for case, reason in (('journalDeliveredOnly', 'inquiry-delivered-at-attempt-end'),
                             ('dbDeliveredNoEntry', 'inquiry-delivered-at-attempt-end'),
                             ('missingJournal', 'inquiry-delivered-at-attempt-end'),
                             ('journalNoEntry', 'inquiry-queued-at-attempt-end'),
                             ('journalBindingMismatch', 'inquiry-queued-at-attempt-end')):
            row = row_of(case)
            with self.subTest(case=case):
                self.assertEqual(row['state'], 'unavailable')
                self.assertEqual(row['reason_code'], reason)
                self.assertIsNone(row['answer_json'])
        original = row_of('existingUnavailable')
        self.assertEqual((original['state'], original['reason_code'], original['author_role']),
                         ('unavailable', 'inquiry-root-turn-ended', 'console'))
        lead = row_of('leadAuthored')
        self.assertEqual((lead['state'], lead['reason_code'], lead['author_role']),
                         ('unavailable', 'inquiry-queued-at-attempt-end', 'lead'))
        self.assertEqual(lead['author_id'], 'cred-' + stock['leadAuthored']['attemptId'])
        resources = json.loads((FIXTURE / 'workspace-resources.json').read_text(encoding='utf-8'))['files']
        for case, item in stock.items():
            if case in ('existingUnavailable', 'leadAuthored'):
                continue
            with self.subTest(case=case):
                if case == 'missingJournal':
                    self.assertFalse(native_path(fixture['state'] / item['journal']).exists())
                    self.assertNotIn(item['journal'], resources)
                else:
                    self.assertTrue(native_path(fixture['state'] / item['journal']).is_file())
                    self.assertIn(item['journal'], resources)

    def test_in_progress_deletion_removes_its_commands_events_and_fence(self):
        from hey_my_buddy import checkout_processes
        from hey_my_buddy.blackboard.tasks import macro_task_deletion

        fixture, connection = self.restored()
        store = BoardStore(fixture['state'])
        store.initialize()
        self.addCleanup(store.db.close)
        deletion = connection.execute('SELECT target_id FROM macro_task_deletions').fetchone()
        self.assertIsNotNone(deletion)
        target = deletion['target_id']
        with store.db.read() as db:
            scope = macro_task_deletion._collect(db, target, fixture['state'])
        identifiers = {target, *scope.runs, *scope.tasks, *scope.attempts, *scope.decisions}
        self.assertTrue(scope.runs)
        self.assertGreater(connection.execute('SELECT COUNT(*) FROM commands').fetchone()[0], 0)
        with mock.patch.object(macro_task_deletion, '_delete_sessions', return_value=[]), \
             mock.patch.object(checkout_processes, '_processes', return_value=([], True)):
            result = macro_task_deletion.delete(store, target, len(scope.runs))
        self.assertEqual(result['state'], 'deleted', result.get('failures'))
        self.assertTrue(result['duplicate'])
        self.assertEqual(result['microTaskCount'], len(scope.runs))
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM macro_task_deletions').fetchone()[0], 0)
        for table in ('commands', 'events'):
            for row in connection.execute(f'SELECT * FROM {table}'):
                text = json.dumps(tuple(row))
                self.assertFalse(any(identifier in text for identifier in identifiers), (table, tuple(row)))
        for operation in (macro_task_deletion.preview, lambda store, target: macro_task_deletion.delete(store, target, 0)):
            with self.assertRaises(BoardError) as caught:
                operation(store, target)
            self.assertEqual(caught.exception.code, 'NOT_FOUND')


    def test_credentials_require_a_real_attempt(self):
        _fixture, connection = self.restored()
        connection.execute('PRAGMA foreign_keys=ON')
        credential = connection.execute('SELECT credential_id FROM agent_credentials LIMIT 1').fetchone()[0]
        for attempt in (None, 'missing-attempt'):
            with self.subTest(attempt=attempt), self.assertRaises(sqlite3.IntegrityError):
                connection.execute('UPDATE agent_credentials SET attempt_id=? WHERE credential_id=?',
                                   (attempt, credential))
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])


    def test_unknown_shutdown_stays_unknown_and_blocks_installation(self):
        fixture, connection = self.restored()
        attempt = connection.execute('SELECT selected_attempt_id FROM tasks WHERE task_id=?',
                                     (fixture['stableIds']['accepted'],)).fetchone()[0]
        connection.execute("UPDATE attempts SET execution_state='uncertain',shutdown_confirmed=0 WHERE attempt_id=?", (attempt,))
        connection.commit()
        self.assertEqual(tuple(connection.execute('SELECT execution_state,shutdown_confirmed FROM attempts WHERE attempt_id=?', (attempt,)).fetchone()), ('uncertain', 0))
        with self.assertRaises(BoardError) as caught:
            upgrade.preflight(fixture['state'], contract_changed=True)
        self.assertEqual(caught.exception.code, 'UPGRADE_NOT_IDLE')

    def test_base_contains_current_stored_forms_and_in_progress_deletion(self):
        fixture, connection = self.restored()
        cooling = connection.execute(
            'SELECT m.harness,m.provider,m.model,c.consecutive_rejections,c.cooling_until'
            ' FROM model_services m JOIN model_service_cooling c USING(node_id,harness,provider,model) ORDER BY m.model',
        ).fetchall()
        self.assertEqual([tuple(row) for row in cooling],
                         [('codex', 'openai', model, 1, None)
                          for model in ('fixture-alpha', 'fixture-beta', 'fixture-gamma')])
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM macro_task_deletions').fetchone()[0], 1)
        for table in ('workflow_runs', 'agent_credentials', 'workflow_artifacts',
                      'workflow_suggestions', 'workflow_cancellations', 'attempt_activity',
                      'attempt_reminders', 'workflow_routes', 'workflow_continuations', 'workspace_reservations',
                      'attempt_interruptions', 'attempt_shutdown_evidence', 'attempt_process_identities'):
            self.assertGreater(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0], 0, table)
        self.assertEqual([row[0] for row in connection.execute('SELECT reminder_id FROM attempt_reminders')], [2])
        self.assertEqual({json.loads(row[0])['kind'] for row in connection.execute(
            "SELECT payload_json FROM events WHERE kind='attempt.reminder'")},
                         {'expected-duration', 'native-silence'})
        self.assertEqual({row[0] is None for row in connection.execute('SELECT attempt_id FROM workflow_suggestions')},
                         {True, False})
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM attempt_interruptions WHERE state='settled'").fetchone()[0], 2)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_continuations WHERE state='consumed'").fetchone()[0], 1)
        self.assertEqual(connection.execute('SELECT COUNT(*) FROM workflow_workspace_conflicts WHERE delivery_json IS NOT NULL').fetchone()[0], 1)
        self.assertEqual({row[0] for row in connection.execute('SELECT strategy FROM workflow_integrations')},
                         {'patch', 'not-required'})
        self.assertEqual({row[0] for row in connection.execute('SELECT state FROM workspace_cleanup_plans')},
                         {'applied'})
        verification = json.loads(connection.execute(
            "SELECT verification_json FROM workflow_integrations WHERE strategy='patch'").fetchone()[0])
        self.assertEqual([item['path'] for item in verification['differingPaths']], ['README.md'])
        self.assertEqual(verification['hostPaths'], ['fixture-host.txt'])
        delivery = json.loads(connection.execute(
            "SELECT delivery_json FROM workflow_workspace_conflicts WHERE state='adopted'").fetchone()[0])
        self.assertEqual(set(delivery), {'resolvedFingerprint', 'deliveredAt'})
        for row in connection.execute('SELECT retention_json,result_json FROM workspace_cleanup_plans'):
            self.assertNotIn('commandReceipts', json.loads(row[0]))
            if row[1] is not None:
                self.assertEqual(set(json.loads(row[1])), {'alreadyRemoved'})
        route = connection.execute('SELECT run_id,state FROM workflow_routes').fetchone()
        self.assertEqual(tuple(route), (fixture['stockIds']['helperParent'], 'resolved'))
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        inquiry = connection.execute('SELECT reason_code,reason_params_json FROM messages ORDER BY rowid LIMIT 1').fetchone()
        self.assertEqual(tuple(inquiry), ('inquiry-root-turn-ended', '{}'))
        self.assertEqual({row[0] for row in connection.execute('SELECT delegation_authority FROM workflow_runs')},
                         {0, 1})
        self.assertEqual({tuple(row) for row in connection.execute('SELECT mode,note FROM evaluation_preferences')},
                         {('pin', 'fixture pinned buddy'), ('exclude', 'fixture exclusion')})
        fixes = connection.execute('SELECT run_id,fixed_run_id FROM workflow_fixes ORDER BY rowid').fetchall()
        self.assertEqual([row[0] for row in fixes],
                         [fixture['fixStock']['first'], fixture['fixStock']['second']])
        self.assertEqual({row[1] for row in fixes}, {fixture['fixStock']['target']})
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM commands WHERE kind='quota.redetect'").fetchone()[0], 2)
        for row in connection.execute('SELECT activity_json FROM attempt_activity'):
            self.assertEqual(json.loads(row[0])['eventSeq'], 3)
        for row in connection.execute('SELECT record_json FROM harness_health'):
            self.assertFalse({'harness', 'status', 'available'} & json.loads(row[0]).keys())

    def test_router_stock_binds_claims_dispatches_and_current_outcomes(self):
        fixture, connection = self.restored()
        self.assertEqual([row['name'] for row in connection.execute('PRAGMA table_info(router_claims)')],
                         ['attempt_id', 'task_id', 'generation'])
        claims = connection.execute('SELECT * FROM router_claims').fetchall()
        self.assertEqual(len(claims), 7)
        for claim in claims:
            attempt = connection.execute('SELECT task_id,generation FROM attempts WHERE attempt_id=?',
                                         (claim['attempt_id'],)).fetchone()
            self.assertEqual(tuple(attempt), (claim['task_id'], claim['generation']))
            dispatch = connection.execute('SELECT task_id FROM router_dispatches WHERE task_id=?',
                                          (claim['task_id'],)).fetchone()
            document = router_sequence.dispatch(connection, dispatch['task_id'])
            self.assertEqual(document['taskId'], claim['task_id'])
            self.assertEqual(document['document']['routerBuddyId'], document['buddyId'])
        outcomes = connection.execute('SELECT * FROM router_outcomes').fetchall()
        self.assertEqual({row['outcome'] for row in outcomes}, {'answered', 'no_answer'})
        for outcome in outcomes:
            event = connection.execute('SELECT kind,payload_json FROM events WHERE seq=?',
                                       (outcome['event_seq'],)).fetchone()
            payload = json.loads(event['payload_json'])
            self.assertEqual(event['kind'], 'router.' + outcome['outcome'])
            fields = ['routing', outcome['request_id'], payload.get('selectionRetry', False),
                      outcome['router_index'], outcome['phase'], outcome['task_id'],
                      outcome['attempt_id'], outcome['outcome']]
            self.assertEqual(_sha(_json(fields).encode()), outcome['receipt_id'])
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM events WHERE kind='router.claimed'").fetchone()[0], 7)


    def test_task_only_initial_and_retry_rounds_have_frozen_stock(self):
        fixture, connection = self.restored()
        stock = fixture['taskOnlyStock']
        self.assertEqual(set(stock), {'initialZero', 'initialSole', 'retryZero', 'retrySole'})
        for label, decision_id in stock.items():
            with self.subTest(label=label):
                retry = label.startswith('retry')
                request = connection.execute('SELECT requested_json FROM decision_requests WHERE decision_id=?',
                                             (decision_id,)).fetchone()
                requested = json.loads(request['requested_json'])
                self.assertEqual(requested['routingBasis']['candidateCount'], 1 if label.endswith('Sole') else 0)
                self.assertEqual(bool(requested.get('selectionRetry')), retry)
                rounds = connection.execute('SELECT * FROM router_requests WHERE decision_id=? ORDER BY round',
                                            (decision_id,)).fetchall()
                self.assertEqual([row['round'] for row in rounds], [1, 2] if retry else [1])
                snapshot = json.loads(rounds[-1]['snapshot_json'])
                self.assertEqual(snapshot['baseInput'], {'task': requested['task']})
                self.assertEqual(snapshot['inspections'], [])
                self.assertEqual(snapshot['facts'], {'routerBuddyId': None, 'routingMode': None,
                                                    'budget': None, 'routerCalled': False})
                self.assertEqual(connection.execute('SELECT COUNT(*) FROM router_dispatches WHERE decision_id=?',
                                                    (decision_id,)).fetchone()[0], int(retry))
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_current_file_stock_and_stored_evidence_are_not_empty(self):
        from hey_my_buddy.protocol.execution import read_execution_receipt
        from hey_my_buddy.protocol.session_content import SessionFormat, SessionNotification
        fixture, connection = self.restored()
        references = [entry['params']['receipt'] for entry in fixture['operations']
                      if entry['operation'] == 'execution_result']
        self.assertEqual(len(references), 20 + int('target' in fixture['fixStock']))
        for reference in references:
            receipt = read_execution_receipt(Path(reference['path']).parent, sha256=reference['sha256'], form='archived-report-v1')
            self.assertIsNotNone(receipt)
            attempt = connection.execute('SELECT task_id,generation FROM attempts WHERE attempt_id=?',
                                         (receipt['attemptId'],)).fetchone()
            self.assertEqual(tuple(attempt), (receipt['taskId'], receipt['generation']))
        sessions = list(native_path(fixture['state'] / 'sessions').rglob('*.jsonl'))
        self.assertEqual(len(sessions), 14 + int('target' in fixture['fixStock']))
        for path in sessions:
            lines = path.read_text(encoding="utf-8").splitlines()
            format = SessionFormat.model_validate_json(lines[0])
            self.assertEqual((format.protocol_version, format.projection_version), (1, 1))
            notification = SessionNotification.model_validate_json(lines[1])
            self.assertEqual(notification.session_id, path.stem)
        self.assertEqual({row[0] for row in connection.execute(
            "SELECT run_id FROM workflow_artifacts WHERE kind='turn-input'")},
            {fixture['stableIds']['delivered'], fixture['stableIds']['accepted'], fixture['stockIds']['verified'],
             fixture['stockIds']['lead'], fixture['stockIds']['helperParent'], fixture['stockIds']['helper'],
             fixture['stockIds']['scopeParent'], fixture['fixStock']['target'],
             fixture['edgeStock']['partial-failed']['runId']})
        outputs = [json.loads(row[0]) for row in connection.execute(
            "SELECT manifest_json FROM workflow_artifacts WHERE kind='output'")]
        self.assertTrue(outputs)
        self.assertTrue(any(output['snapshot']['changedPaths'] == ['fixture.txt'] for output in outputs))
        for output in outputs:
            self.assertEqual(output['snapshot']['version'], 1)
            self.assertEqual(_sha(_json(output['snapshot']).encode()), output['snapshotSha256'])
        conflict = connection.execute('SELECT * FROM workflow_workspace_conflicts').fetchone()
        self.assertEqual(conflict['state'], 'restored')
        evidence = json.loads(conflict['evidence_json'])
        self.assertEqual(evidence['blockingPaths'], ['outside.txt'])
        self.assertEqual([entry['path'] for entry in evidence['entries']], ['outside.txt'])
        for row in connection.execute('SELECT input_modalities_json FROM model_services'):
            self.assertEqual(json.loads(row[0]), ['text'])
        self.assertEqual({row[0] for row in connection.execute('SELECT effort FROM buddies')}, {'high'})
        health = json.loads(connection.execute("SELECT record_json FROM harness_health WHERE harness='codex'").fetchone()[0])
        self.assertEqual(connection.execute("SELECT status FROM harness_health WHERE harness='codex'").fetchone()[0], 'ready')
        self.assertFalse({'harness', 'status', 'available'} & health.keys())
        self.assertFalse({'reviewVerification', 'systemSandbox', 'readOnlyStructured'} & health.keys())

    def test_every_other_schema_is_refused_without_writes(self):
        fixture, connection = self.restored(migrate=False)
        for version in ('24', '25', '26', '27', '28', '29', '0', '999', '028', '28.0', '029', '29.0', '030', '30.0', 'unrecognized'):
            with self.subTest(schema=version):
                connection.execute("UPDATE meta SET value=? WHERE key='schema_version'", (version,))
                connection.commit()
                before = (fixture['state'] / 'board.sqlite3').read_bytes()
                with self.assertRaises(Corruption):
                    Database(fixture['state']).initialize()
                with self.assertRaises(BoardError) as caught:
                    upgrade.idle_snapshot(fixture['state'])
                self.assertEqual(caught.exception.code, 'UNSUPPORTED_SCHEMA')
                for changed in (False, True):
                    with self.assertRaises(BoardError) as caught:
                        upgrade.preflight(fixture['state'], contract_changed=changed)
                    self.assertEqual(caught.exception.code, 'UNSUPPORTED_SCHEMA')
                self.assertEqual((fixture['state'] / 'board.sqlite3').read_bytes(), before)

    def test_started_verification_rejects_changed_retained_events(self):
        fixture, connection = self.restored()
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(fixture['state'])
        target = self.root / 'runtimes' / ('b' * 32)
        write_runtime_entries(target, legacy=True)
        health = {'runtimeContentId': target.name, 'runtimeStable': True, 'schemaVersion': SCHEMA_VERSION}
        for kind in ('attempt.activity', 'router.claimed', 'workflow.scope_conflict'):
            with self.subTest(kind=kind):
                row = connection.execute('SELECT seq,payload_json FROM events WHERE kind=? LIMIT 1', (kind,)).fetchone()
                connection.execute('UPDATE events SET payload_json=? WHERE seq=?',
                                   (json.dumps({'tampered': True}), row['seq']))
                connection.commit()
                with self.assertRaises(BoardError) as caught:
                    upgrade.verify_started(fixture['state'], target, health, before)
                self.assertEqual(caught.exception.code, 'UPGRADE_VERIFY_FAILED')
                self.assertEqual(caught.exception.details['tables'], ['events'])
                connection.execute('UPDATE events SET payload_json=? WHERE seq=?', (row['payload_json'], row['seq']))
                connection.commit()

    def test_started_verification_checks_retained_json(self):
        fixture, connection = self.restored('checked-json-retention')
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(fixture['state'])
        target = self.root / 'runtimes' / ('b' * 32)
        write_runtime_entries(target, legacy=True)
        health = {'runtimeContentId': target.name, 'runtimeStable': True, 'schemaVersion': SCHEMA_VERSION}
        for table, column, predicate in (
                ('messages', 'delivery_json', 'delivery_json IS NOT NULL'),
                ('workflow_requests', 'reason_params_json', "reason_code='workspace-scope-violation'")):
            with self.subTest(table=table):
                row = connection.execute(f'SELECT rowid,{column} FROM {table} WHERE {predicate} LIMIT 1').fetchone()
                facts = {**json.loads(row[1]), 'changedRetainedFact': True}
                connection.execute(f'UPDATE {table} SET {column}=? WHERE rowid=?', (_json(facts), row[0]))
                connection.commit()
                with self.assertRaises(BoardError) as caught:
                    upgrade.verify_started(fixture['state'], target, health, before)
                self.assertEqual(caught.exception.code, 'UPGRADE_VERIFY_FAILED')
                self.assertEqual(caught.exception.details['tables'], [table])
                connection.execute(f'UPDATE {table} SET {column}=? WHERE rowid=?', (row[1], row[0]))
                connection.commit()

    def test_started_verification_rejects_rewritten_command_receipts(self):
        fixture, connection = self.restored()
        complete_fixture_cleanup(connection)
        before = upgrade.idle_snapshot(fixture['state'])
        target = self.root / 'runtimes' / ('b' * 32)
        write_runtime_entries(target, legacy=True)
        health = {'runtimeContentId': target.name, 'runtimeStable': True, 'schemaVersion': SCHEMA_VERSION}
        with mock.patch.object(upgrade, 'command', return_value={'leaks': []}):
            self.assertTrue(upgrade.verify_started(fixture['state'], target, health, before)['retainedDataFingerprints'])
        secret = connection.execute("SELECT value FROM meta WHERE key='capability_secret'").fetchone()[0]
        connection.execute("UPDATE meta SET value=? WHERE key='capability_secret'", ('00' * 32,))
        connection.commit()
        with mock.patch.object(upgrade, 'command') as command:
            with self.assertRaises(BoardError) as caught:
                upgrade.verify_started(fixture['state'], target, health, before)
            self.assertEqual(caught.exception.code, 'UPGRADE_VERIFY_FAILED')
            self.assertEqual(caught.exception.details['tables'], ['meta'])
            command.assert_not_called()
        connection.execute("UPDATE meta SET value=? WHERE key='capability_secret'", (secret,))
        connection.commit()
        command_id = connection.execute("SELECT command_id FROM commands WHERE response_json!='{}' LIMIT 1").fetchone()[0]
        connection.execute("UPDATE commands SET response_json='{}' WHERE command_id=?", (command_id,))
        connection.commit()
        with mock.patch.object(upgrade, 'command') as command:
            with self.assertRaises(BoardError) as caught:
                upgrade.verify_started(fixture['state'], target, health, before)
            self.assertEqual(caught.exception.code, 'UPGRADE_VERIFY_FAILED')
            self.assertEqual(caught.exception.details['tables'], ['commands'])
            command.assert_not_called()

    def test_cleanup_expiry_is_removed_from_populated_floor_stock(self):
        fixture, connection = self.restored('cleanup-expiry', migrate=False)
        columns = {row[1] for row in connection.execute('PRAGMA table_info(workspace_cleanup_plans)')}
        self.assertIn('expires_at', columns)
        stock = [tuple(row) for row in connection.execute("SELECT plan_id,created_at FROM workspace_cleanup_plans WHERE state IN ('applying','applied') ORDER BY rowid")]
        self.assertTrue(stock)
        self.assertTrue(all(row[0] for row in connection.execute('SELECT expires_at FROM workspace_cleanup_plans')))
        connection.close()
        upgrade_state(fixture['state'])
        upgraded = sqlite3.connect(fixture['state'] / 'board.sqlite3')
        self.addCleanup(upgraded.close)
        upgraded.row_factory = sqlite3.Row
        self.assertNotIn('expires_at', {row[1] for row in upgraded.execute('PRAGMA table_info(workspace_cleanup_plans)')})
        self.assertEqual([tuple(row) for row in upgraded.execute('SELECT plan_id,created_at FROM workspace_cleanup_plans ORDER BY rowid')], stock)
        for row in upgraded.execute('SELECT * FROM workspace_cleanup_plans'):
            self.assertNotIn('expiresAt', WorkflowCoordinator._plan_view(row))

    def helper_stock_board(self, name, load):
        fixture = load_fixture(self.root / name)
        upgrade_fixture_board_to_41(fixture)
        self.assertEqual(upgrade.ensure_idle(fixture['state']), 41)
        load(fixture)
        connection = sqlite3.connect(fixture['state'] / 'board.sqlite3')
        connection.row_factory = sqlite3.Row
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(tuple(connection.execute('PRAGMA integrity_check').fetchone()), ('ok',))
        return fixture, connection

    def test_helper_retirement_stock_keeps_install_idle_and_preserves_old_slots(self):
        fixture, db = self.helper_stock_board('retire-helpers', load_helper_retirement_stock)
        ids = fixture['helperRetirementStock']['scenarios']
        self.assertEqual(upgrade.ensure_idle(fixture['state']), 41)
        self.assertIsNone(db.execute("SELECT 1 FROM workflow_continuations WHERE state IN ('recorded','queued')").fetchone())

        for name, action in (('partialRestore', 'restore'), ('abandonBlocked', 'abandon')):
            with self.subTest(scenario=name):
                case = ids[name]
                request = db.execute(
                    'SELECT rowid,state,response_kind,response_id,decision_json FROM workflow_requests WHERE request_id=?',
                    (case['requestId'],)).fetchone()
                self.assertEqual(request['rowid'], case['requestRowid'])
                self.assertEqual(tuple(request)[1:4], ('approved', 'resolution', case['conflictId']))
                decision = json.loads(request['decision_json'])
                self.assertEqual(set(decision), {'parameters', 'result'})
                self.assertEqual(decision['parameters']['resolution'], action)
                self.assertEqual(decision['result']['state'], 'open')
                self.assertEqual(decision['result']['conflictId'], case['conflictId'])
                self.assertEqual(decision['result']['artifactId'], case.get('artifactId'))
                conflict = db.execute(
                    'SELECT state,action,artifact_id FROM workflow_workspace_conflicts WHERE conflict_id=?',
                    (case['conflictId'],)).fetchone()
                self.assertEqual(tuple(conflict), ('open', action, case.get('artifactId')))
                if name == 'partialRestore':
                    self.assertEqual(decision['parameters']['paths'], ['outside-a.txt'])
                else:
                    self.assertTrue(decision['parameters']['input'])
                    self.assertIsNone(db.execute('SELECT 1 FROM workflow_continuations WHERE request_id=?',
                                                 (case['requestId'],)).fetchone())
                    artifact = db.execute('SELECT * FROM workflow_artifacts WHERE artifact_id=?',
                                          (case['artifactId'],)).fetchone()
                    self.assertEqual(artifact['kind'], 'abandoned-site')
                    self.assertEqual(artifact_manifest(fixture['state'], artifact)['kind'], 'abandoned-site')

        case = ids['proxyFamily']
        continuation = db.execute('SELECT * FROM workflow_continuations WHERE continuation_id=?',
                                  (case['continuationId'],)).fetchone()
        self.assertEqual((continuation['state'], continuation['run_id'], continuation['controlling_run_id'],
                          continuation['request_id']),
                         ('consumed', case['childRunId'], case['parentRunId'], case['proxyRequestId']))
        sharers = {row['request_id']: row for row in db.execute(
            'SELECT rowid,* FROM workflow_requests WHERE response_id=?', (case['continuationId'],))}
        leaf_ids = {case['childRequestId'], case['siblingRequestId']}
        self.assertEqual({key for key, row in sharers.items() if row['run_id'] == case['childRunId']}, leaf_ids)
        self.assertEqual(len({sharers[key]['rowid'] for key in leaf_ids}), 2)
        for key in (case['proxyRequestId'], *leaf_ids):
            row = sharers[key]
            self.assertEqual((row['state'], row['response_kind']), ('superseded', 'continue'))
            self.assertEqual(json.loads(row['decision_json'])['result']['conflictId'], case['conflictId'])
        proxy = json.loads(sharers[case['proxyRequestId']]['payload_json'])
        expected_origin = {'runId': case['childRunId'], 'requestId': case['childRequestId']}
        self.assertEqual(proxy['origin'], expected_origin)
        self.assertEqual(proxy['proxy'], expected_origin)
        self.assertIsNone(db.execute('SELECT macro_task_id FROM workflow_runs WHERE run_id=?',
                                     (case['parentRunId'],)).fetchone()[0])
        attempts = db.execute('SELECT attempt_id,task_id,adapter FROM attempts WHERE task_id IN (?,?,?)',
                              (case['parentRunId'], case['childRunId'], case['routerTaskId'])).fetchall()
        self.assertEqual({row['task_id'] for row in attempts},
                         {case['parentRunId'], case['childRunId'], case['routerTaskId']})
        self.assertEqual([row['attempt_id'] for row in attempts if row['adapter'] == 'decision'],
                         [case['routerAttemptId']])
        for attempt in attempts:
            path = session_record_path(fixture['state'], 'run:' + case['parentRunId'], attempt['attempt_id'])
            header, message = native_path(path).read_text(encoding='utf-8').splitlines()
            self.assertEqual(SessionFormat.model_validate_json(header).protocol, 'acp')
            self.assertEqual(SessionNotification.model_validate_json(message).session_id, attempt['attempt_id'])
            self.assertIn(path.relative_to(fixture['state']).as_posix(), fixture['resourceFiles'])

        for name, kind, policy, state in (
            ('reportedHelper', 'manual', None, 'consumed'),
            ('autoContinued', 'helper', 'keep', 'consumed'),
            ('cancelPolicy', 'manual', 'cancel', 'consumed'),
            ('declined', 'helper', None, 'consumed'),
        ):
            with self.subTest(scenario=name):
                case = ids[name]
                row = db.execute('SELECT * FROM workflow_continuations WHERE continuation_id=?',
                                 (case['continuationId'],)).fetchone()
                self.assertEqual((row['kind'], row['helper_policy'], row['state']), (kind, policy, state))
                self.assertIsNotNone(row['attempt_id'])
                if 'childRunId' in case:
                    self.assertEqual([outcome['taskId'] for outcome in json.loads(row['helper_outcomes_json'])],
                                     [case['childRunId']])
        report = ids['reportedHelper']
        row = db.execute('SELECT kind,state,response_kind,response_id,payload_json FROM workflow_requests WHERE request_id=?',
                         (report['reportRequestId'],)).fetchone()
        self.assertEqual(tuple(row)[:4], ('helper-report', 'superseded', 'continue', report['continuationId']))
        self.assertNotIn('proxy', json.loads(row['payload_json']))
        self.assertEqual(db.execute('SELECT state FROM workflow_continuations WHERE continuation_id=?',
                                    (report['invalidatedContinuationId'],)).fetchone()[0], 'invalidated')
        for case, request, decision in (('proxyFamily', 'assistanceRequestId', 'approve'),
                                        ('declined', 'requestId', 'decline')):
            row = db.execute('SELECT response_kind,decision_json FROM workflow_requests WHERE request_id=?',
                             (ids[case][request],)).fetchone()
            self.assertEqual(row['response_kind'], 'decision')
            saved = json.loads(row['decision_json'])
            self.assertEqual(saved['decision'], decision)
            self.assertNotIn('note', saved)

        self.assert_helper_lead_wakeup(db, ids['leadWakeupAnswered'], answered=True)
        row = db.execute('SELECT kind,state,payload_json FROM workflow_requests WHERE request_id=?',
                         (ids['suggestedAssistance']['requestId'],)).fetchone()
        self.assertEqual(tuple(row)[:2], ('assistance', 'open'))
        self.assertEqual(json.loads(row['payload_json'])['suggestedBuddyId'], 'codex:openai:fixture-beta:high')
        routing = ids['routingRefused']
        row = db.execute(
            'SELECT state,reason_code,reason_params_json,decision_id,payload_json FROM workflow_requests WHERE request_id=?',
            (routing['requestId'],)).fetchone()
        self.assertEqual((row['state'], row['reason_code'], row['decision_id']),
                         ('open', 'dispatch.buddy-rejected', routing['decisionId']))
        self.assertEqual(json.loads(row['reason_params_json']), {'errorCode': 'CATALOG_UNAVAILABLE'})
        self.assertEqual(json.loads(row['payload_json']), {'source': 'routing'})

        evidence = {
            table: [tuple(row) for row in db.execute(query)]
            for table, query in (
                ('workflow_turns', 'SELECT * FROM workflow_turns ORDER BY rowid'),
                ('workflow_artifacts', 'SELECT * FROM workflow_artifacts ORDER BY rowid'),
                ('workflow_host_conclusions', 'SELECT * FROM workflow_host_conclusions ORDER BY rowid'),
                ('attempts', 'SELECT attempt_id,result_json FROM attempts ORDER BY rowid'),
                ('events', 'SELECT * FROM events ORDER BY rowid'),
            )
        }
        files = {path: native_path(fixture['state'] / path).read_bytes() for path in fixture['resourceFiles']}
        expected_bindings = {
            row['continuation_id']: tuple(row)[1:] for row in db.execute(
                'SELECT continuation_id,workspace_id,workspace_manifest_sha256,workspace_facts_role,'
                'workspace_kind,checkout_root,repository_path,input_commit,staged_commit FROM workflow_continuations')
        }
        self.assertEqual(upgrade_state(fixture['state']), {'sourceSchema': 41, 'targetSchema': SCHEMA_VERSION})
        for table, query in (
            ('workflow_turns', 'SELECT * FROM workflow_turns ORDER BY rowid'),
            ('workflow_artifacts', 'SELECT * FROM workflow_artifacts ORDER BY rowid'),
            ('workflow_host_conclusions', 'SELECT * FROM workflow_cancellations ORDER BY rowid'),
            ('attempts', 'SELECT attempt_id,result_json FROM attempts ORDER BY rowid'),
            ('events', 'SELECT * FROM events ORDER BY rowid'),
        ):
            actual = []
            for row in db.execute(query):
                values = list(row)
                if table == 'workflow_artifacts' and row['response_kind'] == 'cancel':
                    values[list(row.keys()).index('response_kind')] = 'conclude'
                if table == 'workflow_host_conclusions' and row['execution_status'] == 'interrupted':
                    values[list(row.keys()).index('execution_status')] = 'cancelled'
                actual.append(tuple(values))
            self.assertEqual(actual, evidence[table], table)
        for path, content in files.items():
            self.assertEqual(native_path(fixture['state'] / path).read_bytes(), content, path)
        self.assertEqual({
            row['continuation_id']: tuple(row)[1:] for row in db.execute(
                'SELECT continuation_id,workspace_id,workspace_manifest_sha256,workspace_facts_role,'
                'workspace_kind,checkout_root,repository_path,input_commit,staged_commit FROM workflow_continuations')
        }, expected_bindings)
        for name, action in (('partialRestore', 'restore'), ('abandonBlocked', 'abandon')):
            with self.subTest(upgraded=name):
                case = ids[name]
                row = db.execute('SELECT rowid,state,response_kind,response_id,resolution_json FROM workflow_requests '
                                 'WHERE request_id=?', (case['requestId'],)).fetchone()
                self.assertEqual(tuple(row)[:4], (case['requestRowid'], 'resolved', 'resolution', case['conflictId']))
                saved = json.loads(row['resolution_json'])
                self.assertEqual(saved['parameters']['resolution'], action)
                self.assertEqual(saved['result']['state'], 'open')
                self.assertEqual(saved['result']['artifactId'], case.get('artifactId'))
                run = db.execute('SELECT state,active_request_id FROM workflow_runs WHERE run_id=?',
                                 (case['runId'],)).fetchone()
                self.assertEqual(run['state'], 'awaiting-host')
                reopened = db.execute(
                    'SELECT state,reason_code,reason_params_json FROM workflow_requests WHERE request_id=?',
                    (run['active_request_id'],),
                ).fetchone()
                self.assertEqual(
                    (reopened['state'], reopened['reason_code'], json.loads(reopened['reason_params_json'])),
                    ('open', 'workspace-scope-violation', {'conflictIds': [case['conflictId']]}),
                )

        case = ids['proxyFamily']
        self.assertEqual(tuple(db.execute('SELECT kind,state,run_id,request_id FROM workflow_continuations '
                                          'WHERE continuation_id=?', (case['continuationId'],)).fetchone()),
                         ('manual', 'consumed', case['childRunId'], case['childRequestId']))
        sharers = {row['request_id']: row for row in db.execute(
            'SELECT request_id,state,response_kind,resolution_json FROM workflow_requests WHERE response_id=?',
            (case['continuationId'],))}
        self.assertEqual(set(sharers), {case['childRequestId'], case['siblingRequestId']})
        owner = sharers[case['childRequestId']]
        self.assertEqual(tuple(owner)[1:3], ('resolved', 'continue'))
        self.assertEqual(json.loads(owner['resolution_json'])['result']['conflictId'], case['conflictId'])
        self.assertEqual(tuple(sharers[case['siblingRequestId']])[1:], ('superseded', 'continue', None))
        for attempt in attempts:
            self.assertEqual(tuple(db.execute('SELECT session_group_id,waiting_hint_seq FROM attempts '
                                              'WHERE attempt_id=?', (attempt['attempt_id'],)).fetchone()),
                             ('run:' + case['parentRunId'], 0))
        self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name IN "
                                     "('workflow_children','workflow_continuations_auto_unique')").fetchone())
        self.assertIsNone(db.execute('SELECT request_id FROM workflow_requests '
                                     "WHERE json_type(payload_json,'$.suggestedBuddyId') IS NOT NULL").fetchone())

        for name in ('autoContinued', 'declined', 'reportedHelper', 'cancelPolicy'):
            with self.subTest(upgraded=name):
                case = ids[name]
                row = db.execute('SELECT kind,state,request_id FROM workflow_continuations WHERE continuation_id=?',
                                 (case['continuationId'],)).fetchone()
                self.assertEqual(tuple(row)[:2], ('manual', 'consumed'))
                if name == 'reportedHelper':
                    self.assertIsNone(row['request_id'])
                    self.assertIsNone(db.execute('SELECT 1 FROM workflow_requests WHERE request_id=?',
                                                 (case['reportRequestId'],)).fetchone())
        self.assert_helper_lead_wakeup(db, ids['leadWakeupAnswered'], answered=True, migrated=True)
        row = db.execute('SELECT state,reason_code,reason_params_json,decision_id,payload_json '
                         'FROM workflow_requests WHERE request_id=?', (routing['requestId'],)).fetchone()
        self.assertEqual(tuple(row), ('open', 'dispatch.buddy-rejected', '{"errorCode":"CATALOG_UNAVAILABLE"}',
                                      routing['decisionId'], '{"source":"routing"}'))
        self.assertIsNone(db.execute("SELECT 1 FROM tasks WHERE queue_reason IN ('helper-attention','awaiting-helpers')").fetchone())

        closed_request = ids['partialRestore']['requestId']
        for invalid in (
            'null', '{}', '{"legacy":true,"resolution":{}}',
            '{"parameters":{"resolution":"restore","observedFingerprint":"f"},'
            f'"result":{{"conflictId":"{ids["partialRestore"]["conflictId"]}",'
            '"state":"open","resolvedFingerprint":"f"}}',
        ):
            with self.subTest(invalid=invalid), self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE workflow_requests SET resolution_json=? WHERE request_id=?', (invalid, closed_request))
        db.rollback()

        # The legacy resolution form admits exactly the actor's own vocabulary.
        legacy_request = ids['abandonBlocked']['requestId']
        legacy, refused = self.legacy_resolution_forms(ids['abandonBlocked']['conflictId'])
        for document in refused:
            with self.subTest(legacy=document), self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE workflow_requests SET state='resolved',response_kind=NULL,response_id=NULL,"
                           'resolution_json=? WHERE request_id=?', (legacy(document), legacy_request))
        db.execute("UPDATE workflow_requests SET state='resolved',response_kind=NULL,response_id=NULL,"
                   "resolution_json=? WHERE request_id=?",
                   (legacy({'action': 'abandon', 'state': 'abandoned'}), legacy_request))
        self.assertEqual(json.loads(db.execute('SELECT resolution_json FROM workflow_requests WHERE request_id=?',
                                               (legacy_request,)).fetchone()[0])['resolution']['action'], 'abandon')
        db.rollback()

    def assert_helper_lead_wakeup(self, db, case, *, answered, migrated=False):
        kind = "NULL" if migrated else 'r.kind'
        row = db.execute(
            f'SELECT w.delegation_authority,{kind},r.state,r.response_kind,r.response_id,'
            'r.reason_code,r.reason_params_json,r.payload_json FROM workflow_requests r '
            'JOIN workflow_runs w ON w.run_id=r.run_id WHERE r.request_id=? AND w.run_id=?',
            (case['requestId'], case['leadRunId'])).fetchone()
        expected_kind = None if migrated else 'helper-report'
        if answered:
            self.assertEqual(tuple(row)[:5], (1, expected_kind, 'superseded', 'continue', case['continuationId']))
        else:
            self.assertEqual(tuple(row)[:5], (1, expected_kind, 'open', None, None))
        self.assertEqual(row['reason_code'], 'SHUTDOWN_UNCONFIRMED')
        self.assertIsInstance(json.loads(row['reason_params_json']), dict)
        self.assertEqual(json.loads(row['payload_json']), {} if migrated else {'helperOutcomes': []})
        wakeup = db.execute('SELECT kind,state,trigger_event_json FROM workflow_continuations WHERE continuation_id=?',
                            (case['wakeupContinuationId'],)).fetchone()
        self.assertEqual(tuple(wakeup)[:2], ('lead-wakeup', 'invalidated' if answered else 'recorded'))
        trigger = json.loads(wakeup['trigger_event_json'])
        event = db.execute('SELECT kind,task_id FROM events WHERE seq=?', (trigger['seq'],)).fetchone()
        if trigger['kind'] == 'service.issue':
            # A global service issue wakes a Lead without naming a task.
            self.assertEqual((trigger['runId'], event['task_id']), (case['ownedRunId'], None))
        else:
            self.assertEqual((trigger['runId'], trigger['kind']), (case['ownedRunId'], 'workflow.turn_returned'))
            self.assertEqual(event['task_id'], trigger['runId'])
        self.assertEqual(event['kind'], trigger['kind'])

    def legacy_resolution_forms(self, conflict):
        """The legacy resolution documents the Schema 42 CHECK must refuse."""
        def legacy(document):
            return _json({'legacy': True, 'resolution': {
                'actor': {'role': 'host'}, 'conflictId': conflict, **document}})
        return legacy, (
            {'action': 'keep', 'state': 'abandoned'},
            {'action': 'abandon', 'state': 'pending'},
            # A missing or JSON null field must never relax the CHECK to NULL.
            {'state': 'abandoned'},
            {'action': 'abandon'},
            {'action': None, 'state': 'abandoned'},
            {'action': 'abandon', 'state': None},
        )

    def test_fresh_board_refuses_incomplete_legacy_resolutions(self):
        """A fresh Schema 42 board rejects the same incomplete legacy forms."""
        fresh = Database(self.root / 'fresh-legacy-resolution')
        try:
            fresh.initialize()
            legacy, refused = self.legacy_resolution_forms('wsc-fresh-legacy')
            timestamp = '2026-02-01T00:00:00.000Z'
            with sqlite3.connect(fresh.path) as created:
                created.execute(
                    "INSERT INTO workflow_requests(request_id,run_id,summary,payload_json,state,resolution_json,"
                    "created_at,updated_at) VALUES('req-fresh-legacy','run-fresh','Fixture legacy resolution',"
                    "'{}','resolved',?,?,?)",
                    (legacy({'action': 'abandon', 'state': 'abandoned'}), timestamp, timestamp))
                for document in refused:
                    with self.subTest(legacy=document), self.assertRaises(sqlite3.IntegrityError):
                        created.execute('UPDATE workflow_requests SET resolution_json=? '
                                        "WHERE request_id='req-fresh-legacy'", (legacy(document),))
        finally:
            fresh.close()

    def test_helper_offline_stock_keeps_note_less_decisions_and_a_recorded_wakeup(self):
        fixture, db = self.helper_stock_board('offline-helpers', load_helper_offline_stock)
        ids = fixture['helperRetirementStock']['scenarios']
        with self.assertRaises(BoardError) as raised:
            upgrade.ensure_idle(fixture['state'])
        self.assertEqual(raised.exception.code, 'UPGRADE_NOT_IDLE')
        self.assertEqual(raised.exception.details['unresolvedAttempts'], [])
        for decision in ('approve', 'decline'):
            with self.subTest(decision=decision):
                case = ids['offline' + decision.title()]
                row = db.execute(
                    'SELECT c.kind,c.state,c.run_id,c.note,c.helper_policy,c.controlling_run_id,c.helper_outcomes_json,'
                    'r.response_kind,r.decision_json FROM workflow_continuations c JOIN workflow_requests r '
                    'ON r.request_id=c.request_id WHERE c.continuation_id=? AND r.request_id=?',
                    (case['continuationId'], case['requestId'])).fetchone()
                self.assertEqual(tuple(row)[:8], ('helper', 'queued', case['runId'], None, None, None, '[]', 'decision'))
                self.assertEqual(json.loads(row['decision_json'])['decision'], decision)
                self.assertNotIn('note', json.loads(row['decision_json']))
                self.assertIsNone(db.execute('SELECT 1 FROM workflow_children WHERE parent_run_id=?',
                                             (case['runId'],)).fetchone())
        self.assert_helper_lead_wakeup(db, ids['leadWakeupOpen'], answered=False)
        self.assertEqual(upgrade_state(fixture['state']), {'sourceSchema': 41, 'targetSchema': SCHEMA_VERSION})
        for decision in ('approve', 'decline'):
            with self.subTest(upgraded=decision):
                case = ids['offline' + decision.title()]
                row = db.execute(
                    'SELECT c.kind,c.state,c.run_id,c.note,c.input_text,r.state,r.response_kind,r.resolution_json '
                    'FROM workflow_continuations c JOIN workflow_requests r ON r.request_id=c.request_id '
                    'WHERE c.continuation_id=? AND r.request_id=?',
                    (case['continuationId'], case['requestId']),
                ).fetchone()
                self.assertEqual(tuple(row)[:4], ('manual', 'queued', case['runId'], None))
                self.assertIn(decision + 'd', row['input_text'])
                self.assertEqual(tuple(row)[5:], ('superseded', None, None))
        self.assert_helper_lead_wakeup(db, ids['leadWakeupOpen'], answered=False, migrated=True)

    def repoint_to_global_service_issue(self, db, case):
        """Rewrite one Lead wakeup's trigger to the task-less issue that woke it."""
        seq = db.execute('SELECT MAX(seq)+1 FROM events').fetchone()[0]
        db.execute("INSERT INTO events(seq,kind,payload_json,created_at)"
                   " VALUES(?,'service.issue',?,'2026-02-01T00:00:00.000Z')",
                   (seq, '{"code":"FIXTURE_ISSUE","message":"global occurrence","stage":"upgrade-stock"}'))
        db.execute("UPDATE workflow_continuations SET trigger_event_json=json_set(trigger_event_json,"
                   "'$.kind','service.issue','$.seq',?) WHERE continuation_id=?",
                   (seq, case['wakeupContinuationId']))
        db.commit()
        return seq

    def test_global_service_issue_lead_wakeup_failure_survives_the_upgrade(self):
        """Schema 41 also wakes a parked Lead with a task-less service issue."""
        fixture, db = self.helper_stock_board('global-issue-wakeup', load_helper_offline_stock)
        case = fixture['helperRetirementStock']['scenarios']['leadWakeupOpen']
        self.repoint_to_global_service_issue(db, case)
        # The open failure request is a Lead wakeup failure, not a pure proxy,
        # so the offline upgrade keeps it instead of refusing the open request.
        self.assertEqual(upgrade_state(fixture['state']), {'sourceSchema': 41, 'targetSchema': SCHEMA_VERSION})
        self.assert_helper_lead_wakeup(db, case, answered=False, migrated=True)

        fixture, db = self.helper_stock_board('global-issue-wakeup-answered', load_helper_retirement_stock)
        case = fixture['helperRetirementStock']['scenarios']['leadWakeupAnswered']
        self.repoint_to_global_service_issue(db, case)
        self.assertEqual(upgrade_state(fixture['state']), {'sourceSchema': 41, 'targetSchema': SCHEMA_VERSION})
        # The answered request survives and keeps its consumed continuation bound to it.
        self.assert_helper_lead_wakeup(db, case, answered=True, migrated=True)
        continuation = db.execute('SELECT kind,state,run_id,request_id FROM workflow_continuations '
                                  'WHERE continuation_id=?', (case['continuationId'],)).fetchone()
        self.assertEqual(tuple(continuation), ('manual', 'consumed', case['leadRunId'], case['requestId']))

    def pure_report_tree_board(self, name):
        """A settled three-layer helper tree ending in a pure helper-report."""
        fixture, db = self.helper_stock_board(name, load_helper_retirement_stock)
        case = fixture['helperRetirementStock']['scenarios']['proxyFamily']
        # Grow the settled tree one layer: the grandchild C is accepted like B.
        grandchild = '00000000-0000-0000-0000-082f79cd9901'
        project = db.execute('SELECT standalone_project_id FROM workflow_runs WHERE run_id=?',
                             (case['parentRunId'],)).fetchone()[0]
        spec = _json({'expectedSeconds': 600, 'task': 'Fixture helper task grandchild-helper'})
        db.execute("INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,"
                   "adapter,cwd,state,revision,created_at,updated_at) VALUES(?,?,?,?,?,'codex',?,"
                   "'completed',1,'2026-02-01T00:00:00.000Z','2026-02-01T00:00:00.000Z')",
                   (grandchild, 'helper-' + 'a3' * 32, spec, 'f' * 64, 2, 'unused'))
        db.execute("INSERT INTO workflow_runs(run_id,standalone_project_id,project_kind,checkout,title,"
                   "buddy_json,buddy_revision,execution_workspace_json,state,created_at,updated_at,"
                   "delegation_authority) VALUES(?,?,'git','existing','Helper retirement helper grandchild-helper',"
                   "?,1,?,'accepted','2026-02-01T00:00:00.000Z','2026-02-01T00:00:00.000Z',0)",
                   (grandchild, project,
                    '{"effort":"high","harness":"codex","model":"fixture-alpha","provider":"openai"}',
                    '{"access":"write","integrator":{"role":"host"},"kind":"existing"}'))
        db.execute("INSERT INTO workflow_children(child_task_id,parent_run_id,request_id,state,created_at,updated_at)"
                   " VALUES(?,?,?,'succeeded','2026-02-01T00:00:00.000Z','2026-02-01T00:00:00.000Z')",
                   (grandchild, case['childRunId'], case['assistanceRequestId']))
        # B's boundary holds the pure report of its failed reschedule after C
        # settled; the ancestor proxy names that report through both references.
        db.execute("UPDATE workflow_requests SET kind='helper-report',reason_code='SHUTDOWN_UNCONFIRMED',"
                   "reason_params_json='{}',decision_json=NULL,payload_json=? WHERE request_id=?",
                   (_json({'helperOutcomes': [{'state': 'accepted', 'taskId': grandchild}]}),
                    case['childRequestId']))
        # With the leaf retired no sharer can own the consumed continuation's
        # resolution any more: the parent held one proxy per child request.
        db.execute("UPDATE workflow_requests SET decision_json=NULL WHERE response_kind='continue'"
                   ' AND response_id=?', (case['continuationId'],))
        db.commit()
        return fixture, db, case

    def test_settled_helper_tree_ending_in_a_pure_helper_report_upgrades(self):
        """A proxy chain may legally end in the retired pure helper-report."""
        fixture, db, case = self.pure_report_tree_board('pure-report-tree')
        self.assertEqual(upgrade_state(fixture['state']), {'sourceSchema': 41, 'targetSchema': SCHEMA_VERSION})
        # The continuation keeps its own run; the retired source is cleared, not
        # mistaken for a proxy/origin disagreement, and the retired rows are gone.
        continuation = db.execute('SELECT kind,state,run_id,request_id FROM workflow_continuations '
                                  'WHERE continuation_id=?', (case['continuationId'],)).fetchone()
        self.assertEqual(tuple(continuation), ('manual', 'consumed', case['childRunId'], None))
        for key in ('proxyRequestId', 'childRequestId'):
            self.assertIsNone(db.execute('SELECT 1 FROM workflow_requests WHERE request_id=?',
                                         (case[key],)).fetchone(), key)
        sibling = db.execute('SELECT state,response_kind,response_id FROM workflow_requests WHERE request_id=?',
                             (case['siblingRequestId'],)).fetchone()
        self.assertEqual(tuple(sibling), ('superseded', 'continue', case['continuationId']))

        # An origin naming any other request still refuses the upgrade.
        fixture, db, case = self.pure_report_tree_board('pure-report-tree-mismatch')
        db.execute("UPDATE workflow_requests SET payload_json=json_set(payload_json,'$.origin.requestId',?) "
                   'WHERE request_id=?', (case['siblingRequestId'], case['proxyRequestId']))
        db.commit()
        board = fixture['state'] / 'board.sqlite3'
        contents = board.read_bytes()
        with self.assertRaisesRegex(ValueError, 'proxy and origin name different requests') as caught:
            upgrade_state(fixture['state'])
        self.assertIn(case['proxyRequestId'], str(caught.exception))
        self.assertEqual(board.read_bytes(), contents)

    def test_every_helper_reject_stock_loads_independently_with_its_guard_facts(self):
        # These queries select the old shape that the next schema must refuse.
        continuation = (
            'SELECT 1 FROM workflow_continuations c WHERE c.continuation_id=:continuationId '
            "AND c.state IN ('recorded','queued') AND "
        )
        guards = {
            'waiting-helpers-children':
                "SELECT 1 FROM workflow_runs p,workflow_children c,workflow_runs d "
                "WHERE p.run_id=:parentRunId AND p.state='waiting-helpers' AND c.parent_run_id=p.run_id "
                "AND c.child_task_id=:activeChildRunId AND c.state='active' "
                "AND d.run_id=:deliveredChildRunId AND d.state='delivered' AND EXISTS "
                "(SELECT 1 FROM workflow_children WHERE parent_run_id=p.run_id AND child_task_id=d.run_id) "
                "AND EXISTS (SELECT 1 FROM workflow_continuations WHERE continuation_id=:continuationId "
                "AND run_id=p.run_id AND kind='helper' AND state='recorded' AND helper_policy='keep')",
            'transferred-reservations':
                "SELECT 1 FROM workspace_reservations p JOIN workspace_reservations c USING(checkout_root) "
                "WHERE p.holder_task_id=:parentRunId AND p.state='transferred' "
                "AND c.holder_task_id=:childRunId AND c.state='held'",
            'unreclaimed-helper-checkout':
                "SELECT 1 FROM workflow_children c JOIN workflow_runs r ON r.run_id=c.child_task_id "
                "JOIN workflow_artifacts a ON a.run_id=r.run_id AND a.kind='input' "
                "WHERE c.parent_run_id=:parentRunId AND c.child_task_id=:childRunId "
                "AND r.state='accepted' AND r.checkout='worktree' AND a.workspace_id=:workspaceId "
                "AND NOT EXISTS (SELECT 1 FROM workspace_cleanup_plans p WHERE p.run_id=r.run_id AND p.state='applied')",
            'lead-tree-child':
                "SELECT 1 FROM workflow_lead_tasks l JOIN workflow_children c ON c.parent_run_id=l.owned_run_id "
                "WHERE l.lead_run_id=:leadRunId AND l.owned_run_id=:ownedRunId "
                "AND c.child_task_id=:childRunId AND c.state='active'",
            'terminal-parent-children':
                "SELECT 1 FROM workflow_runs p JOIN workflow_children f ON f.parent_run_id=p.run_id "
                "JOIN workflow_children c ON c.parent_run_id=p.run_id WHERE p.run_id=:parentRunId "
                "AND p.state='concluded' AND f.child_task_id=:failedChildRunId AND f.state='failed' "
                "AND c.child_task_id=:cancelledChildRunId AND c.state='cancelled'",
            'helper-tree-pause':
                'SELECT 1 FROM work_pauses p JOIN workflow_children c ON c.parent_run_id=p.run_id '
                'WHERE p.run_id=:parentRunId AND c.child_task_id=:childRunId',
            'open-helper-attention':
                "SELECT 1 FROM workflow_requests WHERE request_id=:requestId AND run_id=:parentRunId "
                "AND kind='helper-attention' AND state='open' AND child_task_id=:childRunId",
            'open-helper-report':
                "SELECT 1 FROM workflow_requests WHERE request_id=:requestId AND run_id=:parentRunId "
                "AND kind='helper-report' AND state='open' AND reason_code='helpers-settled'",
            'queued-helper-policy': continuation + "c.run_id=:parentRunId AND c.helper_policy='keep'",
            'queued-cross-run': continuation + 'c.run_id=:childRunId AND c.controlling_run_id=:parentRunId',
            'queued-helper-outcomes': continuation + "json_extract(c.helper_outcomes_json,'$[0].taskId')=:childRunId",
            'queued-proxy-source': continuation +
                "EXISTS (SELECT 1 FROM workflow_requests r WHERE r.request_id=c.request_id AND r.kind='helper-attention')",
            'run-with-children-continuation': continuation +
                'EXISTS (SELECT 1 FROM workflow_children h WHERE h.parent_run_id=c.run_id AND h.child_task_id=:childRunId)',
            'cancelled-replayable-continuation':
                "SELECT 1 FROM workflow_continuations WHERE continuation_id=:continuationId AND run_id=:childRunId "
                "AND controlling_run_id=:parentRunId AND kind='manual' AND state='cancelled' AND attempt_id IS NULL",
            'helper-tree-deletion-mark':
                "SELECT 1 FROM macro_task_deletions d JOIN workflow_children c ON d.target_id='run:' || c.parent_run_id "
                "WHERE d.deletion_id=:deletionId AND d.target_kind='micro-task-tree' "
                "AND c.parent_run_id=:parentRunId AND c.child_task_id=:childRunId",
        }
        metadata = json.loads((FIXTURE / 'metadata.json').read_text(encoding='utf-8'))
        cases = metadata['helperRetirementStock']['scenarios']['rejectCases']
        self.assertEqual(set(cases), set(guards))
        rejections = {
            'waiting-helpers-children': ('waiting-helpers', 'parentRunId'),
            'transferred-reservations': ('held or transferred workspace reservation', 'parentRunId'),
            'unreclaimed-helper-checkout': ('unreclaimed helper checkout', 'workspaceId'),
            'lead-tree-child': ('unsettled helper under Lead or terminal ancestor', 'childRunId'),
            'terminal-parent-children': ('unsettled helper under Lead or terminal ancestor', 'failedChildRunId'),
            'helper-tree-pause': ('helper tree pause', 'parentRunId'),
            'open-helper-attention': ('open helper request', 'requestId'),
            'open-helper-report': ('open helper request', 'requestId'),
            'helper-tree-deletion-mark': ('helper tree deletion', 'deletionId'),
        }
        for name, query in guards.items():
            with self.subTest(case=name):
                fixture, db = self.helper_stock_board(name, lambda fixture: load_helper_reject_case(fixture, name))
                ids = dict(cases[name])
                if 'workspaceId' in ids:
                    row = db.execute("SELECT * FROM workflow_artifacts WHERE run_id=? AND kind='input'",
                                     (ids['childRunId'],)).fetchone()
                    ids['workspaceId'] = fixture['bindings'][ids['workspaceId']]
                    self.assertEqual(row['workspace_id'], ids['workspaceId'])
                    manifest = artifact_manifest(fixture['state'], row)
                    self.assertTrue(Path(manifest['checkoutRoot']).is_dir())
                self.assertIsNotNone(db.execute(query, ids).fetchone())
                board = fixture['state'] / 'board.sqlite3'
                contents = board.read_bytes()
                with self.assertRaisesRegex(ValueError, 'resolve helper stock in the old release') as caught:
                    upgrade_state(fixture['state'])
                reason, key = rejections.get(name, ('unconsumed helper continuation', 'continuationId'))
                self.assertIn(reason, str(caught.exception))
                self.assertIn(ids[key], str(caught.exception))
                self.assertEqual(board.read_bytes(), contents)
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '41')

    def test_invalid_helper_resolution_stock_leaves_schema_and_row_bytes_unchanged(self):
        fixture, db = self.helper_stock_board('ambiguous-helper-resolution', load_helper_retirement_stock)
        case = fixture['helperRetirementStock']['scenarios']['proxyFamily']
        db.execute("UPDATE workflow_requests SET payload_json=json_set(payload_json,'$.origin.requestId',?) "
                   'WHERE request_id=?', (case['siblingRequestId'], case['proxyRequestId']))
        db.commit()
        board = fixture['state'] / 'board.sqlite3'
        contents = board.read_bytes()
        with self.assertRaisesRegex(ValueError, 'proxy and origin name different requests') as caught:
            upgrade_state(fixture['state'])
        self.assertIn(case['proxyRequestId'], str(caught.exception))
        self.assertEqual(board.read_bytes(), contents)

        db.execute("UPDATE workflow_requests SET payload_json=json_set(payload_json,'$.origin.requestId',?) "
                   'WHERE request_id=?', (case['childRequestId'], case['proxyRequestId']))
        standalone = fixture['helperRetirementStock']['scenarios']['partialRestore']['requestId']
        db.execute("UPDATE workflow_requests SET decision_json=json_remove(decision_json,'$.result.artifactId') "
                   'WHERE request_id=?', (standalone,))
        db.commit()
        contents = board.read_bytes()
        with self.assertRaisesRegex(ValueError, standalone):
            upgrade_state(fixture['state'])
        self.assertEqual(board.read_bytes(), contents)

        db.execute("UPDATE workflow_requests SET decision_json=json_set(decision_json,'$.result.artifactId',NULL) "
                   'WHERE request_id=?', (standalone,))
        saved = json.loads(db.execute('SELECT decision_json FROM workflow_requests WHERE request_id=?',
                                      (case['childRequestId'],)).fetchone()[0])
        saved['parameters'] = {'resolution': 'restore', 'observedFingerprint': 'f' * 64,
                               'targetRunId': case['childRunId']}
        db.execute("UPDATE workflow_requests SET state='approved',response_kind='resolution',response_id=?,decision_json=? "
                   'WHERE request_id IN (?,?)', (case['conflictId'], _json(saved), case['childRequestId'], case['proxyRequestId']))
        db.execute("UPDATE workflow_requests SET decision_json=NULL WHERE response_kind='continue' AND response_id=?",
                   (case['continuationId'],))
        db.commit()
        upgrade_state(fixture['state'])
        migrated = db.execute('SELECT state,response_kind,response_id,resolution_json FROM workflow_requests WHERE request_id=?',
                              (case['childRequestId'],)).fetchone()
        self.assertEqual(tuple(migrated)[:3], ('resolved', 'resolution', case['conflictId']))
        del saved['parameters']['targetRunId']
        self.assertEqual(json.loads(migrated['resolution_json']), saved)

    def test_stock_provenance_pins_each_generated_supplement(self):
        metadata = json.loads((FIXTURE / 'metadata.json').read_text(encoding='utf-8'))
        # Each earlier supplement retains the source digest from its actual generation.
        self.assertEqual(metadata['generatorSha256'], FROZEN_GENERATOR_SHA256)
        alias = metadata['aliasStock']
        self.assertEqual(alias['schemaVersion'], 39)
        self.assertEqual(alias['generatorSha256'], SCHEMA_39_GENERATOR_SHA256)
        self.assertEqual(alias['baseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(alias['sha256'], _sha((FIXTURE / 'schema-39-alias-stock.sql').read_bytes()))
        self.assertIn('--alias-stock-for', alias['generationCommand'])
        self.assertEqual(alias['sourceDiscoveryId'], 'cat-89b5b236ee44be1428bb5c86')
        self.assertEqual(set(alias['sourceBuddyIds']), {
            'codex:openai:fixture-alpha:high',
            'codex:openai:fixture-beta:high',
            'codex:openai:fixture-gamma:high',
        })
        catalog = metadata['catalogStock']
        self.assertEqual(catalog['schemaVersion'], 39)
        self.assertEqual(catalog['generatorSha256'], SCHEMA_39_GENERATOR_SHA256)
        self.assertEqual(catalog['baseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(catalog['sha256'], _sha((FIXTURE / 'schema-39-catalog-stock.sql').read_bytes()))
        self.assertEqual(catalog['sourceBuddyId'], 'codex:openai:fixture-alpha:high')
        helper = metadata['helperRetirementStock']
        self.assertEqual(helper['schemaVersion'], 41)
        self.assertEqual(helper['writerCommit'], '64cf3f323918407a67746ea8ccda69c0fdd6a91c')
        self.assertEqual(helper['writerVersion'], '0.69.11')
        self.assertEqual(helper['generatorSha256'], SCHEMA_41_GENERATOR_SHA256)
        self.assertIn('--helper-retirement-stock-for tests/fixtures/upgrade-floor', helper['generationCommand'])
        for key, name in (
            ('baseSha256', 'board.sql'),
            ('schema31StockSha256', 'schema-31-stock.sql'),
            ('sqlSha256', 'schema-41-helper-retirement-stock.sql'),
            ('resourcesSha256', 'schema-41-helper-retirement-resources.json'),
            ('offlineSqlSha256', 'schema-41-helper-offline-stock.sql'),
            ('offlineResourcesSha256', 'schema-41-helper-offline-resources.json'),
            ('rejectStockSha256', 'schema-41-helper-reject-stock.json'),
        ):
            with self.subTest(stock=name):
                self.assertEqual(helper[key], _sha((FIXTURE / name).read_bytes()))
        reject = json.loads((FIXTURE / 'schema-41-helper-reject-stock.json').read_text(encoding='utf-8'))['cases']
        self.assertEqual(helper['rejectCases'], {name: _sha(sql.encode()) for name, sql in reject.items()})
        self.assertEqual(set(helper['scenarios']['rejectCases']), set(reject))
        self.assertEqual(metadata['issueStock']['writerCommit'], metadata['sourceCommit'])
        self.assertEqual(metadata['issueStock']['generatorSha256'], FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['issueStock']['baseGeneratorSha256'], metadata['generatorSha256'])
        self.assertEqual(metadata['issueStock']['baseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(metadata['issueStock']['sha256'], _sha((FIXTURE / 'schema-30-issue-stock.sql').read_bytes()))
        for field in ('cleanupStockGeneratorSha256', 'reservationStockGeneratorSha256',
                      'deliveredStockGeneratorSha256', 'growth30GeneratorSha256', 'growth33GeneratorSha256'):
            with self.subTest(field=field):
                self.assertEqual(metadata[field], FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['legacyStock']['generatorSha256'], FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['modelStock']['generatorSha256'], FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['modelStock']['baseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(metadata['modelStock']['schema31StockSha256'],
                         _sha((FIXTURE / 'schema-31-stock.sql').read_bytes()))
        self.assertEqual(metadata['modelStock']['sha256'],
                         _sha((FIXTURE / 'schema-36-model-stock.sql').read_bytes()))
        self.assertEqual(metadata['modelStock']['writerCommit'],
                         'de833698f8a59e6ff0cba6b01c4a98ee8bd20594')
        self.assertEqual(metadata['modelStock']['floorWriterCommit'], metadata['sourceCommit'])
        self.assertEqual(metadata['modelStock']['floorWriterSources'], {
            'src/hey_my_buddy/blackboard/catalog/catalog_store.py':
                '92268408c4f50b1203a7a21993229add0296a39e818f3f86decb602286273bc9',
            'src/hey_my_buddy/blackboard/evaluation/user_policy.py':
                '9ee6d6c4b223e763a8b3afda919ddd9408f0fe388ee962304c6661fdaac22bcb',
        })
        self.assertEqual(metadata['modelStock']['writerPath'],
                         'src/hey_my_buddy/blackboard/routing/maintenance_data.py')
        self.assertEqual(metadata['modelStock']['writerSha256'],
                         '66421d8d2f79295d57cd05ffd6c21fb7824f7b9e430d30bc8f0a5750f0317b4a')
        self.assertEqual(metadata['modelStock']['statisticsWriterPath'],
                         'src/hey_my_buddy/blackboard/routing/statistics.py')
        self.assertEqual(metadata['modelStock']['statisticsWriterSha256'],
                         'fd5c6e1093b0989dbd682f85a8ba6ed439f6d9abccf42bbbfca5e8e8071e606f')
        self.assertNotIn('baseGeneratorSha256', metadata)
        self.assertEqual(metadata['cleanupStockGeneratorSha256'], FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['cleanupStockBaseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(metadata['cleanupStockSha256'], _sha((FIXTURE / 'schema-31-cleanup-stock.sql').read_bytes()))
        self.assertIn('--cleanup-stock-for', metadata['cleanupStockGenerationCommand'])

    def test_reservation_stock_records_its_floor_writer_and_generator(self):
        metadata = json.loads((FIXTURE / 'metadata.json').read_text(encoding='utf-8'))
        self.assertEqual(metadata['reservationStockGeneratorSha256'],
                         FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['reservationStockBaseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(metadata['reservationStockSha256'], _sha((FIXTURE / 'schema-30-reservation-stock.sql').read_bytes()))
        self.assertIn('--reservation-stock-for', metadata['reservationStockGenerationCommand'])

    def test_delivered_stock_records_its_floor_writer_and_physical_resources(self):
        metadata = json.loads((FIXTURE / 'metadata.json').read_text(encoding='utf-8'))
        self.assertEqual(metadata['deliveredStockGeneratorSha256'],
                         FROZEN_GENERATOR_SHA256)
        self.assertEqual(metadata['deliveredStockBaseSha256'], _sha((FIXTURE / 'board.sql').read_bytes()))
        self.assertEqual(metadata['deliveredStockSqlSha256'],
                         _sha((FIXTURE / 'schema-30-delivered-stock.sql').read_bytes()))
        self.assertEqual(metadata['deliveredStockResourcesSha256'],
                         _sha((FIXTURE / 'schema-30-delivered-resources.json').read_bytes()))
        self.assertIn('--delivered-stock-for', metadata['deliveredStockGenerationCommand'])
