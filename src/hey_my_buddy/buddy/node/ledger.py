"""Durable dispatch admission and stop facts owned by an execution node."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from ...errors import BoardError
from ...json_codec import canonical_json
from ...paths import native_path


_KEYS = ("boardId", "nodeId", "taskId", "attemptId", "generation")
_COLUMNS = "board_id, node_id, task_id, attempt_id, generation"
_KEY = "(board_id, node_id, task_id, attempt_id, generation) = (?, ?, ?, ?, ?)"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_identity (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    node_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wakeup (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    seq INTEGER NOT NULL CHECK(seq BETWEEN 0 AND 4294967295)
);
INSERT OR IGNORE INTO wakeup VALUES (1, 0);
CREATE TABLE IF NOT EXISTS dispatches (
    board_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    request_sha256 TEXT,
    launch TEXT,
    token TEXT UNIQUE,
    status TEXT NOT NULL,
    stopped INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT,
    exit_code INTEGER,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancel_reason TEXT,
    force INTEGER NOT NULL DEFAULT 0,
    stop_initiator TEXT,
    stop_purpose TEXT,
    force_at REAL,
    progress TEXT NOT NULL DEFAULT '{}',
    probe_unknown INTEGER NOT NULL DEFAULT 0,
    result_sha256 TEXT,
    receipt_sha256 TEXT,
    archive_sha256 TEXT,
    archive_bytes INTEGER,
    PRIMARY KEY (board_id, node_id, task_id, attempt_id, generation)
);
CREATE INDEX IF NOT EXISTS dispatch_unstopped ON dispatches (stopped) WHERE stopped = 0;
"""


@dataclass(frozen=True)
class Attempt:
    board_id: str
    node_id: str
    task_id: str
    attempt_id: str
    generation: int

    @classmethod
    def from_fact(cls, fact):
        return cls(*(fact[key] for key in _KEYS))

    @classmethod
    def from_row(cls, row):
        return cls(*(row[key] for key in _COLUMNS.split(", ")))

    @property
    def values(self):
        return self.board_id, self.node_id, self.task_id, self.attempt_id, self.generation

    def fact(self):
        return dict(zip(_KEYS, self.values, strict=True))

    def directory(self, root: Path) -> Path:
        return root / "attempts" / self.board_id / self.node_id / self.task_id / self.attempt_id / str(self.generation)


class Ledger:
    def __init__(self, path: Path, node_id: str, capacity: int):
        self.path = path
        self.capacity = capacity
        self._lock = threading.RLock()
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5, check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            db.execute("INSERT OR IGNORE INTO node_identity VALUES (1, ?)", (node_id,))
            if db.execute("SELECT node_id FROM node_identity").fetchone()[0] != node_id:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Dispatch ledger belongs to a different execution node")
        except BaseException:
            db.close()
            raise
        self._connection = db

    def close(self):
        with self._lock:
            db = self._connection
            if db is None:
                return
            try:
                wal = self.path.with_name(self.path.name + "-wal")
                if native_path(wal.absolute()).exists():
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.close()
                self._connection = None

    @contextmanager
    def connection(self):
        with self._lock:
            if self._connection is None:
                raise sqlite3.ProgrammingError("Execution Node ledger is closed")
            yield self._connection

    @contextmanager
    def write(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def sequence(self):
        with self.connection() as db:
            return db.execute("SELECT seq FROM wakeup").fetchone()[0]

    @staticmethod
    def changed(db):
        db.execute("UPDATE wakeup SET seq = min(seq + 1, 4294967295)")

    @staticmethod
    def _row(db, key: Attempt):
        return db.execute(f"SELECT * FROM dispatches WHERE {_KEY}", key.values).fetchone()

    def get(self, key: Attempt):
        with self.connection() as db:
            return self._row(db, key)

    def execution_key(self, token: str):
        with self.connection() as db:
            row = db.execute(f"SELECT {_COLUMNS} FROM dispatches WHERE token = ?", (token,)).fetchone()
            return None if row is None else Attempt.from_row(row)

    def unsettled(self):
        with self.connection() as db:
            return db.execute(f"""SELECT {_COLUMNS}, status, stopped, cancel_requested,
                                          force_at, force, stop_initiator, stop_purpose, archive_sha256 FROM dispatches
                                   WHERE stopped = 0 OR status = 'cleaning'""").fetchall()

    @staticmethod
    def _count(db, board_id=None):
        if board_id is None:
            return db.execute("SELECT count(*) FROM dispatches WHERE stopped = 0").fetchone()[0]
        return db.execute("SELECT count(*) FROM dispatches WHERE stopped = 0 AND board_id = ?",
                          (board_id,)).fetchone()[0]

    def active_count(self, board_id):
        with self.connection() as db:
            return self._count(db, board_id)

    def dispatch(self, key: Attempt, fact: dict, *, draining):
        digest = fact["requestSha256"]
        with self.write() as db:
            row = self._row(db, key)
            if row is not None:
                if row["request_sha256"] not in (None, digest):
                    return {**key.fact(), "requestSha256": digest, "status": "conflict",
                            "errorCode": "NODE_REQUEST_CONFLICT"}
                result = {**key.fact(), "requestSha256": digest, **stop_view(row)}
                result.update(archive_view(row))
                if row["status"] == "tombstoned":
                    result["errorCode"] = "NODE_CANCEL_TOMBSTONE"
                return result
            if draining.is_set() or self._count(db) >= self.capacity:
                return {**key.fact(), "requestSha256": digest, "status": "busy",
                        "errorCode": "NODE_CAPACITY_BUSY", "retryAfterMs": 250}
            db.execute(f"""INSERT INTO dispatches ({_COLUMNS}, request_sha256, launch, token, status)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'accepted')""",
                       (*key.values, digest, canonical_json(fact), secrets.token_hex(32)))
            self.changed(db)
        return {**key.fact(), "requestSha256": digest, "status": "accepted", "stopped": False}

    def cancel(self, key: Attempt, fact: dict, *, default_grace=5.0):
        force = fact.get("force", False)
        grace = 0.0 if force else fact.get("graceSeconds", default_grace)
        deadline = time.monotonic() + grace
        with self.write() as db:
            row = self._row(db, key)
            if row is None:
                db.execute(f"""INSERT INTO dispatches ({_COLUMNS}, status, stopped, stop_reason, cancel_requested)
                               VALUES (?, ?, ?, ?, ?, 'tombstoned', 1, 'tombstoned', 1)""", key.values)
                self.changed(db)
                return {"accepted": True, "status": "tombstoned", "stopped": True,
                        "stopReason": "tombstoned", "tombstoned": True}
            if not row["stopped"] and (not row["cancel_requested"] or force and not row["force"]):
                first = not row["cancel_requested"]
                db.execute(f"""UPDATE dispatches SET cancel_requested = 1, force = ?, force_at = ?,
                               cancel_reason = ?, stop_initiator = ?, stop_purpose = ?
                               WHERE {_KEY}""",
                           (int(force), deadline,
                            fact.get("reason") if first else row["cancel_reason"],
                            fact.get("stopInitiator") if first else row["stop_initiator"],
                            fact.get("stopPurpose") if first else row["stop_purpose"], *key.values))
                self.changed(db)
            return {"accepted": True, **stop_view(row), "tombstoned": row["status"] == "tombstoned"}

    def mark_running(self, key: Attempt):
        with self.write() as db:
            if db.execute(f"UPDATE dispatches SET status = 'running' WHERE {_KEY} AND status = 'accepted'",
                          key.values).rowcount:
                self.changed(db)

    def record_force(self, key: Attempt):
        with self.write() as db:
            if db.execute(f"UPDATE dispatches SET force=1 WHERE {_KEY} AND stopped=0 AND force=0",
                          key.values).rowcount:
                self.changed(db)

    def set_probe(self, key: Attempt, unknown: bool):
        with self.write() as db:
            if db.execute(f"""UPDATE dispatches SET probe_unknown = ? WHERE {_KEY}
                              AND stopped = 0 AND probe_unknown != ?""",
                          (int(unknown), *key.values, int(unknown))).rowcount:
                self.changed(db)

    def progress(self, key: Attempt, values: dict):
        with self.write() as db:
            row = self._row(db, key)
            if row["stopped"]:
                raise BoardError("ATTEMPT_STOPPED", "Execution already stopped")
            previous = json.loads(row["progress"])
            if previous.get("identityConfirmed") and values.get("identityConfirmed") is False:
                raise BoardError("IDENTITY_CONFLICT", "Identity confirmation cannot be withdrawn")
            merged = previous | values
            if merged != previous:
                db.execute(f"UPDATE dispatches SET progress = ? WHERE {_KEY}", (canonical_json(merged), *key.values))
                self.changed(db)

    def record_archive(self, key: Attempt, ready: dict):
        with self.write() as db:
            row = self._row(db, key)
            if row["archive_sha256"] is not None:
                if row["result_sha256"] != ready["resultSha256"] or archive_view(row) != {
                        field: ready[field] for field in ("receiptSha256", "archiveSha256", "archiveBytes")}:
                    raise BoardError("NODE_RESULT_CONFLICT", "Ready marker disagrees with the immutable archive")
                return
            if row["stopped"]:
                raise BoardError("ATTEMPT_STOPPED", "Execution already stopped without an archive")
            db.execute(f"""UPDATE dispatches SET status = 'archived', result_sha256 = ?,
                           receipt_sha256 = ?, archive_sha256 = ?, archive_bytes = ? WHERE {_KEY}""",
                       (ready["resultSha256"], ready["receiptSha256"], ready["archiveSha256"],
                        ready["archiveBytes"], *key.values))
            self.changed(db)

    def record_stop(self, key: Attempt, reason: str, exit_code: int | None):
        with self.write() as db:
            row = self._row(db, key)
            if row["stopped"]:
                return
            status = "archived" if row["archive_sha256"] else ("cancelled" if row["cancel_requested"] else "interrupted")
            db.execute(f"""UPDATE dispatches SET status = ?, stopped = 1, stop_reason = ?,
                           probe_unknown = 0, exit_code = ? WHERE {_KEY}""",
                       (status, reason, exit_code, *key.values))
            self.changed(db)

    def begin_cleanup(self, key: Attempt, sha256: str) -> bool:
        with self.write() as db:
            row = self._row(db, key)
            require_archive(row, sha256)
            if not row["stopped"]:
                raise BoardError("archived_alive", "Archive cleanup requires confirmed execution stop")
            if row["status"] == "cleaned":
                return False
            if row["status"] == "archived":
                db.execute(f"UPDATE dispatches SET status = 'cleaning' WHERE {_KEY}", key.values)
                self.changed(db)
            return True

    def finish_cleanup(self, key: Attempt):
        with self.write() as db:
            db.execute(f"UPDATE dispatches SET status = 'cleaned' WHERE {_KEY} AND status = 'cleaning'", key.values)
            self.changed(db)


def stop_view(row):
    result = {"status": row["status"], "stopped": bool(row["stopped"])}
    if row["stop_reason"] is not None:
        result["stopReason"] = row["stop_reason"]
    return result


def archive_view(row):
    if row["archive_sha256"] is None:
        return {}
    return {"receiptSha256": row["receipt_sha256"], "archiveSha256": row["archive_sha256"],
            "archiveBytes": row["archive_bytes"]}


def require_archive(row, sha256):
    if row is None or row["archive_sha256"] is None:
        raise BoardError("NODE_ARCHIVE_NOT_FOUND", "No archive for this attempt")
    if sha256 != row["archive_sha256"]:
        raise BoardError("NODE_ARCHIVE_MISMATCH", "Archive digest does not match this attempt")
