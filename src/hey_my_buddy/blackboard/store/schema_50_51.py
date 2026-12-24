"""Schema 51 retires elapsed-duration reminders and keeps native silence."""
from __future__ import annotations

import sqlite3


def upgrade(connection: sqlite3.Connection) -> None:
    """Rebuild reminders in the installer's transaction, preserving their IDs."""
    high_water = connection.execute(
        "SELECT MAX(COALESCE((SELECT MAX(reminder_id) FROM attempt_reminders), 0),"
        " COALESCE((SELECT seq FROM sqlite_sequence WHERE name='attempt_reminders'), 0))"
    ).fetchone()[0]
    connection.execute("ALTER TABLE attempt_reminders RENAME TO attempt_reminders_v50")
    connection.execute("""
CREATE TABLE IF NOT EXISTS attempt_reminders (
    reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    silence_started_at TEXT NOT NULL,
    last_native_event_at TEXT,
    tool_in_progress INTEGER NOT NULL CHECK (tool_in_progress IN (0, 1)),
    created_at TEXT NOT NULL,
    delivery_id TEXT UNIQUE
);
""")
    connection.execute(
        "INSERT INTO attempt_reminders(reminder_id, attempt_id, silence_started_at, last_native_event_at,"
        " tool_in_progress, created_at, delivery_id)"
        " SELECT reminder_id, attempt_id, silence_started_at, last_native_event_at,"
        " tool_in_progress, created_at, delivery_id FROM attempt_reminders_v50 WHERE kind='native-silence'"
    )
    connection.execute("DROP TABLE attempt_reminders_v50")
    connection.execute("""
CREATE UNIQUE INDEX IF NOT EXISTS attempt_reminders_silence_idx
    ON attempt_reminders(attempt_id, silence_started_at);
""")
    connection.execute("DELETE FROM sqlite_sequence WHERE name='attempt_reminders'")
    if high_water:
        connection.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('attempt_reminders',?)", (high_water,))
    connection.execute("UPDATE meta SET value='51' WHERE key='schema_version'")
