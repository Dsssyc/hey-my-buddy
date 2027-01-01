"""Schema 51 keeps native-silence facts and preserves reminder identity."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from blackboard.store.upgrade_fixture import load_fixture
from hey_my_buddy.blackboard.store.db import Database, SCHEMA_VERSION
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state


SCHEMA = 'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'
REMINDER_FIELDS = ('reminder_id,attempt_id,silence_started_at,last_native_event_at,'
                   'tool_in_progress,created_at,delivery_id')


class Schema51Tests(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(scratch)
        self.state = self.root / 'upgrade'
        load_fixture(self.state)
        self.db = self.enterContext(closing(sqlite3.connect(self.state / 'board.sqlite3')))
        self.db.row_factory = sqlite3.Row
        with self.db:
            for version in range(30, 50):
                STEPS[version](self.db)
            self.db.execute(
                "UPDATE attempt_reminders SET delivered_at=created_at,delivery_id='claimed-silence'"
                " WHERE kind='native-silence'"
            )
            self.highest = self.db.execute(
                "INSERT INTO attempt_reminders(task_id,attempt_id,kind,expected_multiple,tool_in_progress,created_at)"
                " SELECT task_id,attempt_id,'expected-duration',2,0,created_at FROM attempt_reminders"
                " WHERE kind='native-silence'"
            ).lastrowid

    def rows(self, query):
        return [tuple(row) for row in self.db.execute(query)]

    def test_rebuild_keeps_silence_receipts_and_history_and_skips_retired_ids(self):
        retained = self.rows(f"SELECT {REMINDER_FIELDS} FROM attempt_reminders WHERE kind='native-silence'")
        events = self.rows('SELECT * FROM events ORDER BY seq')
        sealed = self.rows('SELECT * FROM workflow_turns ORDER BY rowid')
        self.assertEqual([row[-1] for row in retained], ['claimed-silence'])
        self.assertGreater(self.highest, retained[0][0])

        self.assertEqual(upgrade_state(self.state), {'sourceSchema': 50, 'targetSchema': SCHEMA_VERSION})
        self.assertEqual(self.rows('SELECT * FROM attempt_reminders'), retained)
        self.assertEqual(self.rows('SELECT * FROM events ORDER BY seq'), events)
        self.assertEqual(self.rows('SELECT * FROM workflow_turns ORDER BY rowid'), sealed)
        self.assertEqual(self.rows("SELECT seq FROM sqlite_sequence WHERE name='attempt_reminders'"),
                         [(self.highest,)])
        self.assertEqual(self.rows('PRAGMA foreign_key_check'), [])
        with closing(Database(self.root / 'fresh')) as fresh:
            fresh.initialize()
            with fresh.read() as current:
                self.assertEqual(self.rows(SCHEMA), [tuple(row) for row in current.execute(SCHEMA)])
        self.assert_next_id(self.highest + 1)

    def test_sequence_ahead_of_remaining_rows_survives_an_empty_rebuild(self):
        with self.db:
            self.db.execute("DELETE FROM attempt_reminders")
        upgrade_state(self.state)
        self.assertEqual(self.rows('SELECT * FROM attempt_reminders'), [])
        self.assert_next_id(self.highest + 1)

    def assert_next_id(self, expected):
        with self.db:
            inserted = self.db.execute(
                "INSERT INTO attempt_reminders(attempt_id,silence_started_at,tool_in_progress,created_at)"
                " SELECT attempt_id,'2026-12-24T00:00:00Z',0,'2026-12-24T00:15:00Z'"
                " FROM attempts ORDER BY attempt_id LIMIT 1"
            )
        self.assertEqual(inserted.lastrowid, expected)

    def test_failure_after_the_rebuild_rolls_back_rows_schema_and_sequence(self):
        with self.db:
            self.db.execute(
                "CREATE TRIGGER refuse_schema_51 BEFORE UPDATE OF value ON meta"
                " WHEN NEW.key='schema_version' AND NEW.value='51'"
                " BEGIN SELECT RAISE(ABORT,'schema marker unavailable'); END"
            )
        before = list(self.db.iterdump())
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'schema marker unavailable'):
            upgrade_state(self.state)
        self.assertEqual(list(self.db.iterdump()), before)
