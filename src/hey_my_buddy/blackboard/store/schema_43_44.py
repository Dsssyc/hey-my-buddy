"""Schema 43 → 44: validate harness names at the boundary instead of in storage."""
import sqlite3


def upgrade(connection: sqlite3.Connection) -> None:
    connection.execute('ALTER TABLE harness_health RENAME TO harness_health_43')
    connection.execute("""CREATE TABLE harness_health (
    harness TEXT PRIMARY KEY,
    manual_path TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('unknown','ready','missing','login-required','unhealthy')),
    record_json TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT,
    expires_at TEXT,
    scan_after TEXT
)""")
    columns = 'rowid, harness, manual_path, revision, status, record_json, checked_at, expires_at, scan_after'
    connection.execute(f'INSERT INTO harness_health ({columns}) SELECT {columns} FROM harness_health_43')
    connection.execute('DROP TABLE harness_health_43')
    connection.execute("UPDATE meta SET value='44' WHERE key='schema_version'")
