"""Schema 50 converts workflow state and bindings without editing historical evidence."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from blackboard.store.upgrade_fixture import add_schema49_stop_stock, load_fixture
from hey_my_buddy.blackboard.store.db import Database, SCHEMA_VERSION
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state


class Schema50Tests(unittest.TestCase):
    def test_conversion_preserves_rows_bindings_and_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / 'upgrade'
            fixture = load_fixture(state)
            with closing(sqlite3.connect(state / 'board.sqlite3')) as db:
                db.row_factory = sqlite3.Row
                for version in range(30, 49):
                    STEPS[version](db)
                interrupted, passive, non_workflow = add_schema49_stop_stock(db, fixture)
                db.commit()

                def records(table):
                    return [dict(row) for row in db.execute(f'SELECT rowid AS stock_rowid,* FROM {table} ORDER BY rowid')]

                runs = records('workflow_runs')
                tasks = records('tasks')
                cancellations = records('workflow_host_conclusions')
                artifacts = records('workflow_artifacts')
                nodes = records('execution_nodes')
                events = records('events')
                sealed_turns = records('workflow_turns')
                attempts = records('attempts')
                self.assertEqual({row['response_kind'] for row in artifacts if row['response_kind']},
                                 {'conclude', 'accept', 'continue'})
                self.assertTrue({'failed', 'cancelled'} <= {row['execution_status'] for row in cancellations})
                self.assertEqual(upgrade_state(state), {'sourceSchema': 49, 'targetSchema': SCHEMA_VERSION})
                prior_run_states = {row['run_id']: row['state'] for row in runs}
                for row in runs:
                    row['state'] = {'concluded': 'cancelled', 'cancelled': 'interrupted'}.get(row['state'], row['state'])
                for row in tasks:
                    if row['state'] == 'concluded':
                        row['state'] = 'cancelled'
                    elif row['state'] == 'cancelled' and prior_run_states.get(row['task_id']) in ('cancelled', 'awaiting-host'):
                        row['state'] = 'interrupted'
                for row in cancellations:
                    row['cancellation_id'] = row.pop('conclusion_id')
                    if row['execution_status'] == 'cancelled':
                        row['execution_status'] = 'interrupted'
                for row in artifacts:
                    if row['response_kind'] == 'conclude':
                        row['response_kind'] = 'cancel'
                for row in nodes:
                    row['bridge_id'] = None

                self.assertEqual(records('workflow_runs'), runs)
                self.assertEqual(records('tasks'), tasks)
                self.assertEqual(records('workflow_cancellations'), cancellations)
                self.assertEqual(records('workflow_artifacts'), artifacts)
                self.assertEqual(records('execution_nodes'), nodes)
                self.assertEqual(records('events'), events)
                self.assertEqual(records('workflow_turns'), sealed_turns)
                self.assertEqual(records('attempts'), attempts)
                statuses = dict(db.execute('SELECT task_id,state FROM tasks'))
                self.assertEqual([statuses[run_id] for run_id in (interrupted, passive, non_workflow)],
                                 ['interrupted', 'interrupted', 'cancelled'])
                self.assertEqual(list(db.execute('PRAGMA foreign_key_check')), [])
                self.assertEqual([row[0] for row in db.execute('PRAGMA integrity_check')], ['ok'])
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE execution_nodes SET bridge_id='bridge-fixture' WHERE is_local=1")

                with closing(Database(root / 'fresh')) as fresh:
                    fresh.initialize()
                    with fresh.read() as current:
                        query = 'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'
                        self.assertEqual([tuple(row) for row in db.execute(query)],
                                         [tuple(row) for row in current.execute(query)])
