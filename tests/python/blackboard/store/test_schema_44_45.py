"""The node migration preserves schema 44 stock and sealed evidence."""
from hashlib import sha256
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile
import unittest
from uuid import UUID

from blackboard.store.upgrade_fixture import load_fixture
from hey_my_buddy.blackboard.store import schema_44_45
from hey_my_buddy.blackboard.store.upgrade import STEPS
from hey_my_buddy.json_codec import canonical_json


NOW = '2026-12-01T00:00:00.000Z'
NODE_TABLES = (
    'harness_health', 'harness_account_reads', 'catalog_current', 'model_services',
    'buddies', 'model_correspondences', 'buddy_infrastructure_failures',
    'attempts', 'workflow_runs', 'router_dispatches',
)
SEALED_TABLES = ('workflow_turns', 'decision_requests', 'router_requests')


class Schema44To45Tests(unittest.TestCase):
    def schema44(self):
        directory = tempfile.TemporaryDirectory(prefix='schema-45-')
        self.addCleanup(directory.cleanup)
        fixture = load_fixture(Path(directory.name) / 'state')
        connection = sqlite3.connect(fixture['state'] / 'board.sqlite3')
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        self.assertEqual(dict(connection.execute('SELECT key,value FROM meta'))['schema_version'], '30')
        connection.execute('BEGIN IMMEDIATE')
        with connection:
            for version in range(30, 44):
                STEPS[version](connection)
        self.assertEqual(dict(connection.execute('SELECT key,value FROM meta'))['schema_version'], '44')
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    def upgrade(self, connection):
        connection.execute('PRAGMA foreign_keys=OFF')
        connection.execute('BEGIN IMMEDIATE')
        with connection:
            schema_44_45.upgrade(connection)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual([row[0] for row in connection.execute('PRAGMA integrity_check')], ['ok'])
        connection.execute('PRAGMA foreign_keys=ON')
        return connection.execute('SELECT node_id FROM execution_nodes WHERE is_local=1').fetchone()[0]

    def test_preparing_dispatch_requires_both_frozen_fields_to_be_absent(self):
        connection = self.schema44()
        self.upgrade(connection)
        attempt_id = connection.execute("SELECT attempt_id FROM attempts LIMIT 1").fetchone()[0]
        insert = ("INSERT INTO attempt_dispatches(attempt_id,dispatch_state,request_sha256,input_ref_json,"
                  "created_at,updated_at) VALUES(?,?,?,?,?,?)")
        connection.execute(insert, (attempt_id, "preparing-input", None, None, NOW, NOW))
        for state, digest, reference in (("preparing-input", "a" * 64, "{}"),
                                         ("pending-unstarted", None, None),
                                         ("pending-unstarted", "a" * 64, None),
                                         ("pending-unstarted", None, "{}")):
            with self.subTest(state=state, digest=digest, reference=reference), self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE attempt_dispatches SET dispatch_state=?,request_sha256=?,input_ref_json=?"
                                   " WHERE attempt_id=?", (state, digest, reference, attempt_id))
        connection.execute("UPDATE attempt_dispatches SET dispatch_state='pending-unstarted',request_sha256=?,"
                           "input_ref_json='{}' WHERE attempt_id=?", ("a" * 64, attempt_id))

    def snapshot(self, connection):
        return {table: [dict(row) for row in connection.execute(f'SELECT rowid,* FROM {table} ORDER BY rowid')]
                for table in (*NODE_TABLES, *SEALED_TABLES, "provider_cooling")}

    def schema_objects(self, connection):
        return set(map(tuple, connection.execute(
            "SELECT type,name FROM sqlite_master WHERE sql IS NOT NULL AND type IN ('index','trigger')")))

    def assert_preserved(self, connection, before, node_id):
        cooling = {(row['harness'], row['provider']): row for row in before['provider_cooling']}
        self.assertFalse(connection.execute("PRAGMA table_info(provider_cooling)").fetchall())
        [(groups, services)] = connection.execute(
            "SELECT (SELECT COUNT(*) FROM quota_groups), (SELECT COUNT(*) FROM model_services)"
        )
        self.assertEqual(groups, services)
        for table, rows in before.items():
            if table == 'provider_cooling':
                continue
            with self.subTest(table=table):
                actual = [dict(row) for row in connection.execute(f'SELECT rowid,* FROM {table} ORDER BY rowid')]
                if table in NODE_TABLES:
                    node_column = 'target_node_id' if table == 'workflow_runs' else 'node_id'
                    self.assertEqual([row.pop(node_column) for row in actual], [node_id] * len(rows))
                    if table == 'model_services':
                        for row in actual:
                            group = connection.execute('SELECT * FROM quota_groups WHERE group_id=?',
                                                       (row.pop('quota_group_id'),)).fetchone()
                            identity = (row['harness'], row['provider'], row['model'])
                            self.assertEqual(group['default_key'], canonical_json(identity))
                            row['concurrency_limit'] = group['concurrency_limit']
                            rejection = cooling.get(identity[:2])
                            expected = (0, None, None) if rejection is None else tuple(
                                rejection[key] for key in ('consecutive_rejections', 'cooling_until', 'last_rejected_at'))
                            self.assertEqual(tuple(group[key] for key in
                                                   ('consecutive_rejections', 'cooling_until', 'last_rejected_at')),
                                             expected)
                    if table == 'buddy_infrastructure_failures':
                        for row in actual:
                            del row['buddy_id']
                self.assertEqual(actual, rows)

    def test_upgrade_floor_stock_and_dependencies_survive(self):
        connection = self.schema44()
        before = self.snapshot(connection)
        objects = self.schema_objects(connection)
        secret = dict(connection.execute('SELECT key,value FROM meta'))['capability_secret']

        node_id = self.upgrade(connection)

        self.assert_preserved(connection, before, node_id)
        self.assertEqual(dict(connection.execute('SELECT key,value FROM meta')),
                         {'schema_version': '45', 'capability_secret': secret})
        [(row_id, board_id, created_at)] = connection.execute('SELECT * FROM board_identity')
        [(stored_node, alias, local, operating_system, machine, enrolled_at, updated_at)] = connection.execute(
            'SELECT node_id,alias,is_local,platform,arch,created_at,updated_at FROM execution_nodes')
        self.assertEqual(row_id, 1)
        self.assertEqual(UUID(board_id).version, 4)
        self.assertEqual(UUID(node_id).version, 4)
        self.assertNotEqual(board_id, node_id)
        self.assertEqual((stored_node, alias, local, operating_system, machine, enrolled_at, updated_at),
                         (node_id, 'local', 1, sys.platform, platform.machine() or 'unknown', created_at, created_at))
        self.assertRegex(created_at, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertEqual(self.schema_objects(connection) - objects,
                         {('index', 'execution_nodes_local_unique'), ('index', 'attempt_dispatches_state_idx'),
                          ('index', 'execution_nodes_relay_route_unique'), ('index', 'model_services_quota_group_idx')})
        self.assertEqual(objects - self.schema_objects(connection), set())
        for table, parent in (('evaluation_preferences', 'buddies'), ('router_settings', 'buddies'),
                              ('router_claims', 'router_dispatches'), ('router_claims', 'attempts'),
                              ('workflow_turns', 'workflow_runs'), ('router_outcomes', 'attempts')):
            self.assertIn(parent, {row['table'] for row in connection.execute(f'PRAGMA foreign_key_list({table})')})
        for index, columns in (
            ('buddies_harness_idx', ['node_id', 'harness', 'buddy_id']),
            ('model_correspondences_service_idx', ['node_id', 'harness', 'provider', 'model']),
            ('attempts_model_service_idx', ['node_id', 'model_harness', 'model_provider', 'model_model']),
        ):
            self.assertEqual([row['name'] for row in connection.execute('SELECT * FROM pragma_index_info(?)', (index,))],
                             columns)
        self.assertEqual(connection.execute('SELECT * FROM attempt_dispatches').fetchall(), [])

    def rich_stock(self, connection):
        connection.executescript(f"""
            INSERT INTO model_services(rowid,harness,provider,model,description,concurrency_limit)
                VALUES(900,'codex','migration','worker','retained description',5);
            INSERT INTO buddies(rowid,buddy_id,harness,provider,model,effort,alias,enabled)
                VALUES(900,'retained-buddy','codex','migration','worker','high','Migration fixture',0);
            INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES('retained-buddy','pin','fixture');
            INSERT INTO models(model_id,display_name) VALUES('migration-model','Worker'),('migration-remap','Remap');
            INSERT INTO model_correspondences(rowid,correspondence_id,harness,provider,model,model_id,created_at,source)
                VALUES(900,'migration-first','codex','migration','worker','migration-model','{NOW}','same-name'),
                      (920,'migration-latest','codex','migration','worker','migration-remap','{NOW}','user');
            INSERT INTO provider_cooling(rowid,harness,provider,consecutive_rejections,cooling_until,last_rejected_at)
                VALUES(902,'codex','migration',3,'2026-12-01T00:10:00.000Z','{NOW}'),
                      (903,'codex','unreferenced',1,NULL,'{NOW}');
            INSERT INTO model_services(harness,provider,model) VALUES('codex','migration','another');
            INSERT INTO harness_health(rowid,harness,manual_path,revision,status,record_json,checked_at)
                VALUES(903,'fixture-harness','fixture-path',5,'ready','{{"fixture":true}}','{NOW}');
            INSERT INTO harness_account_reads(rowid,harness,checked_at) VALUES(904,'fixture-harness','{NOW}');
            INSERT INTO catalog_current(rowid,harness,sequence,status,updated_at,account_status)
                VALUES(905,'fixture-harness',18,'ready','{NOW}','unknown');
            INSERT INTO buddy_infrastructure_failures(rowid,harness,provider,model,effort,count,last_at)
                VALUES(906,'codex','migration','worker','high',7,'{NOW}'),
                      (910,'codex','migration','deleted','low',2,'{NOW}'),
                      (914,'codex','migration','删除','low',3,'{NOW}'),
                      (916,'codex','migration','{'a' * 130}','low',4,'{NOW}');

            INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,
                              revision,created_at,updated_at)
                VALUES('migration-command','command-request','{{"expectedSeconds":60}}','fingerprint',1,
                       'command','fixture','completed',1,'{NOW}','{NOW}'),
                      ('migration-decision','decision-request','{{}}','fingerprint',1,
                       'decision','fixture','completed',1,'{NOW}','{NOW}'),
                      ('migration-run','run-request','{{"expectedSeconds":60}}','fingerprint',1,
                       'codex','fixture','completed',1,'{NOW}','{NOW}'),
                      ('migration-macro-run','macro-run-request','{{"expectedSeconds":60}}','fingerprint',1,
                       'codex','fixture','completed',1,'{NOW}','{NOW}');
            INSERT INTO attempts(rowid,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,
                                 model_harness,model_provider,model_model,model_id,result_json,result_form,
                                 shutdown_confirmed,created_at,updated_at)
                VALUES(901,'migration-command-attempt','migration-command',1,'nonce','finished','command',
                       NULL,NULL,NULL,NULL,'{{ "sealed": "command" }}','current-report-v2',1,'{NOW}','{NOW}'),
                      (911,'migration-decision-attempt','migration-decision',1,'nonce','finished','decision',
                       'codex','migration','worker','migration-model','{{ "sealed": "decision" }}',
                       'archived-report-v1',1,'{NOW}','{NOW}');
            INSERT INTO projects(project_id,kind,path) VALUES('migration-project','folder','fixture');
            INSERT INTO macro_tasks(macro_task_id,title,project_id,project_kind,project_cwd,created_at,activity_at)
                VALUES('migration-macro','Fixture macro task','migration-project','folder','fixture','{NOW}','{NOW}');
            INSERT INTO workflow_runs(rowid,run_id,macro_task_id,standalone_project_id,project_kind,checkout,
                                      execution_workspace_json,state,created_at,updated_at)
                VALUES(906,'migration-run',NULL,'migration-project','folder','none','{{}}','accepted','{NOW}','{NOW}'),
                      (926,'migration-macro-run','migration-macro',NULL,'folder','none','{{}}','accepted','{NOW}','{NOW}');
            INSERT INTO workflow_turns(turn_id,run_id,turn_index,resume_mode,input_json,
                                       access,expected_seconds,state,created_at,updated_at)
                VALUES('migration-turn','migration-run',1,'initial',
                       '{{ "version": 5, "executionWorkspace": {{ "kind": "none" }} }}',
                       'read',60,'returned','{NOW}','{NOW}');
            INSERT INTO workflow_continuations(rowid,continuation_id,run_id,kind,buddy_selection_json,
                                               input_text,workspace_facts_role,state,created_at)
                VALUES(913,'migration-none','migration-run','manual',NULL,'input','none','consumed','{NOW}'),
                      (921,'migration-route','migration-run','manual','"route"','input','none','consumed','{NOW}'),
                      (923,'migration-buddy','migration-macro-run','manual','"codex / migration / 测试 / high"',
                       'input','none','consumed','{NOW}');
            INSERT INTO evaluation_decisions(decision_id,status,created_at) VALUES('migration-routing','resolved','{NOW}');
            INSERT INTO decision_requests(decision_id,request_id,input_fingerprint,selected_json,updated_at)
                VALUES('migration-routing','routing-request','fingerprint','{{ "sealed": "selection" }}','{NOW}');
            INSERT INTO router_requests(decision_id,round,snapshot_json,frozen_at)
                VALUES('migration-routing',1,'{{ "sealed": "snapshot" }}','{NOW}');
            INSERT INTO router_dispatches(rowid,task_id,decision_id,round,router_index,buddy_id,harness,provider,model,
                                          effort,created_at)
                VALUES(929,'migration-decision','migration-routing',1,0,'deleted-router','codex','migration','worker',
                       'high','{NOW}');
            INSERT INTO router_claims(attempt_id,task_id,generation)
                VALUES('migration-decision-attempt','migration-decision',1);
        """)

    def test_schema44_stock_is_converted_without_rewriting_history(self):
        connection = self.schema44()
        self.rich_stock(connection)
        before = self.snapshot(connection)
        self.assertTrue(all(before[table] for table in NODE_TABLES))

        node_id = self.upgrade(connection)

        self.assert_preserved(connection, before, node_id)
        self.assertEqual(connection.execute('SELECT * FROM attempt_dispatches').fetchall(), [])
        self.assertEqual(dict(connection.execute(
            "SELECT model,buddy_id FROM buddy_infrastructure_failures WHERE provider='migration'")), {
                'worker': 'retained-buddy',
                'deleted': 'codex:migration:deleted:low',
                '删除': 'codex:migration:--:low:' + sha256('codex:migration:删除:low'.encode()).hexdigest()[:32],
                'a' * 130: 'codex:migration:' + 'a' * 79 + ':' +
                           sha256(('codex:migration:' + 'a' * 130 + ':low').encode()).hexdigest()[:32],
            })
        self.assertEqual(dict(connection.execute(
            "SELECT rowid,buddy_selection_json FROM workflow_continuations WHERE rowid IN (913,921,923)")), {
                913: None,
                921: '{"kind":"route"}',
                923: canonical_json({'kind': 'buddy', 'nodeId': node_id, 'harness': 'codex',
                                     'provider': 'migration', 'model': '测试', 'effort': 'high'}),
            })
        [(harness, provider, model, model_id)] = connection.execute(
            "SELECT model_harness,model_provider,model_model,model_id FROM attempts "
            "WHERE attempt_id='migration-command-attempt'")
        self.assertEqual((harness, provider, model, model_id), (None, None, None, None))

    def test_new_constraints_and_node_scoped_correspondence_undo(self):
        connection = self.schema44()
        self.rich_stock(connection)
        node_id = self.upgrade(connection)
        insert_node = ('INSERT INTO execution_nodes(node_id,alias,is_local,platform,arch,created_at,updated_at) '
                       "VALUES('remote','Remote',?,'win32','AMD64',?,?)")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute(insert_node, (1, NOW, NOW))
        connection.execute(insert_node, (0, NOW, NOW))
        connection.execute(
            "INSERT INTO model_correspondences(rowid,correspondence_id,node_id,harness,provider,model,"
            "model_id,created_at,source) "
            "VALUES(930,'migration-remote','remote','codex','migration','worker','migration-model',?,'same-name')",
            (NOW,),
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'cannot be updated'):
            connection.execute("UPDATE model_correspondences SET model_id='migration-remap' WHERE rowid=900")
        for rowid in (900, 930):
            with self.subTest(rowid=rowid), self.assertRaisesRegex(sqlite3.IntegrityError, 'only delete the latest'):
                connection.execute('DELETE FROM model_correspondences WHERE rowid=?', (rowid,))
        connection.execute('DELETE FROM model_correspondences WHERE rowid=920')
        self.assertEqual(list(map(tuple, connection.execute(
            "SELECT rowid,node_id FROM model_correspondences WHERE provider='migration' ORDER BY rowid"))),
            [(900, node_id), (930, 'remote')])

        insert_dispatch = (
            'INSERT INTO attempt_dispatches(attempt_id,request_sha256,input_ref_json,dispatch_state,'
            "retry_after,created_at,updated_at) VALUES('migration-command-attempt',?,?,?,?,?,?)"
        )
        for state, retry_after, ref in (('busy-backoff', None, '{}'), ('accepted', NOW, '{}'),
                                        ('accepted', None, '[]'), ('unknown', None, '{}')):
            with self.subTest(state=state, retry_after=retry_after, ref=ref), self.assertRaises(sqlite3.IntegrityError):
                connection.execute(insert_dispatch, ('a' * 64, ref, state, retry_after, NOW, NOW))
        connection.execute(insert_dispatch, ('a' * 64, '{}', 'busy-backoff', NOW, NOW, NOW))
        connection.execute("UPDATE attempt_dispatches SET dispatch_state='accepted',retry_after=NULL")

        connection.execute("DELETE FROM evaluation_preferences WHERE buddy_id='retained-buddy'")
        connection.execute("DELETE FROM buddies WHERE buddy_id='retained-buddy'")
        [(count,)] = connection.execute(
            "SELECT count FROM buddy_infrastructure_failures WHERE buddy_id='retained-buddy'")
        self.assertEqual(count, 7)
        self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])


if __name__ == '__main__':
    unittest.main()
