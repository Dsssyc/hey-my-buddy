"""Durable dispatch admission and stop facts owned by an execution node."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sqlite3
import threading
import time
import uuid

from ...errors import BoardError
from ...json_codec import canonical_json
from ...paths import native_path
from ...protocol.node_client import attempt_directory


_KEYS = ("boardId", "nodeId", "taskId", "attemptId", "generation")
_COLUMNS = "board_id, node_id, task_id, attempt_id, generation"
_KEY = "(board_id, node_id, task_id, attempt_id, generation) = (?, ?, ?, ?, ?)"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_identity (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    node_id TEXT NOT NULL,
    ledger_id TEXT NOT NULL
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
    workspace_id TEXT,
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
    harness_probe_unknown INTEGER NOT NULL DEFAULT 0,
    health_revision INTEGER,
    harness_retried INTEGER NOT NULL DEFAULT 0,
    harness_failed INTEGER NOT NULL DEFAULT 0,
    result_sha256 TEXT,
    receipt_sha256 TEXT,
    archive_sha256 TEXT,
    archive_bytes INTEGER,
    archive_kind TEXT CHECK(archive_kind IN ('normal', 'interrupted')),
    accepted_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    display_harness TEXT CHECK(display_harness IS NULL OR length(display_harness) <= 128),
    display_model TEXT CHECK(display_model IS NULL OR length(display_model) <= 256),
    PRIMARY KEY (board_id, node_id, task_id, attempt_id, generation)
);
CREATE INDEX IF NOT EXISTS dispatch_unstopped ON dispatches (stopped)
    WHERE stopped = 0 OR status IN ('sealing', 'cleaning');
CREATE TABLE IF NOT EXISTS board_sessions (
    board_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    PRIMARY KEY (harness, session_id)
);
CREATE TABLE IF NOT EXISTS harness_health (
    harness TEXT PRIMARY KEY,
    health_revision INTEGER NOT NULL UNIQUE,
    fact TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS harness_preparations (
    board_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    command_id TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY (board_id, node_id, task_id, attempt_id, generation, command_id),
    FOREIGN KEY (board_id, node_id, task_id, attempt_id, generation) REFERENCES dispatches
);
"""


_WORKSPACE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_caches (
        board_id TEXT NOT NULL, project_id TEXT NOT NULL, cache_id TEXT NOT NULL PRIMARY KEY,
        path TEXT NOT NULL UNIQUE, container TEXT, owner_sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
        path_identity TEXT NOT NULL, initialized INTEGER NOT NULL CHECK(initialized IN (0,1))
    )""",
    """CREATE TABLE IF NOT EXISTS managed_workspaces (
        board_id TEXT NOT NULL, allocation_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('worktree','scratch','macro')),
        path TEXT NOT NULL UNIQUE, work_dir TEXT NOT NULL UNIQUE, container TEXT, cache_id TEXT,
        owner_sha256 TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','clearing','retired')),
        created_at TEXT NOT NULL, retired_at TEXT, path_identity TEXT NOT NULL, work_identity TEXT,
        PRIMARY KEY (board_id, allocation_id),
        CHECK((kind = 'worktree' AND cache_id IS NOT NULL) OR kind != 'worktree' OR state = 'retired')
    )""",
    """CREATE TABLE IF NOT EXISTS managed_workspace_turns (
        board_id TEXT NOT NULL, workspace_id TEXT NOT NULL, allocation_id TEXT NOT NULL, input_commit TEXT NOT NULL,
        PRIMARY KEY (board_id, workspace_id),
        FOREIGN KEY (board_id, allocation_id) REFERENCES managed_workspaces
    )""",
    """CREATE TABLE IF NOT EXISTS retired_workspaces (
        board_id TEXT NOT NULL, allocation_id TEXT NOT NULL, retired_at TEXT NOT NULL,
        PRIMARY KEY (board_id, allocation_id)
    )""",
    """CREATE TABLE IF NOT EXISTS inbound_storage_epochs (board_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS unproven_legacy_cache_uses (
        cache_id TEXT NOT NULL REFERENCES managed_caches ON DELETE RESTRICT,
        workspace_id TEXT NOT NULL, PRIMARY KEY (cache_id,workspace_id)
    )""",
    """CREATE TABLE IF NOT EXISTS managed_workspace_import (completed INTEGER PRIMARY KEY CHECK(completed=1))""",
    """CREATE INDEX IF NOT EXISTS dispatch_workspace ON dispatches(board_id,workspace_id)
        WHERE stopped=0 OR status IN ('sealing','cleaning')""",
)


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
        return attempt_directory(root, self.fact())


class Ledger:
    def __init__(self, path: Path, node_id: str, capacity: int, *, ledger_id=None):
        self.path = path
        self.capacity = capacity
        self._lock = threading.RLock()
        exists = native_path(path.absolute()).exists()
        if ledger_id is not None and not exists:
            raise BoardError("NODE_LEDGER_MISSING", "Initialized execution node is missing its dispatch ledger")
        target = path.absolute().as_uri() + "?mode=rw" if exists else path
        db = sqlite3.connect(target, uri=exists, isolation_level=None, timeout=5, check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            if not exists:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                db.execute("INSERT INTO node_identity VALUES (1, ?, ?)", (node_id, str(uuid.uuid4())))
                db.commit()
            try:
                identity = db.execute("SELECT node_id,ledger_id FROM node_identity WHERE id=1").fetchone()
            except sqlite3.DatabaseError as error:
                raise BoardError("NODE_LEDGER_MISMATCH", "Dispatch ledger has no durable node identity") from error
            if identity is None or identity["node_id"] != node_id or ledger_id not in (None, identity["ledger_id"]):
                raise BoardError("NODE_LEDGER_MISMATCH", "Dispatch ledger identity differs from the configured node")
            self.ledger_id = identity["ledger_id"]
            # The node ledger has no version marker. Extend existing ledgers in
            # place before any reader can use the new display projection.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(dispatches)")}
            additions = {
                "workspace_id": "TEXT",
                "accepted_at": "TEXT", "started_at": "TEXT", "finished_at": "TEXT",
                "display_harness": "TEXT CHECK(display_harness IS NULL OR length(display_harness) <= 128)",
                "display_model": "TEXT CHECK(display_model IS NULL OR length(display_model) <= 256)",
            }
            db.execute("BEGIN IMMEDIATE")
            with db:
                for name, definition in additions.items():
                    if name not in columns:
                        db.execute(f"ALTER TABLE dispatches ADD COLUMN {name} {definition}")
                for definition in _WORKSPACE_SCHEMA:
                    db.execute(definition)
            db.execute("PRAGMA foreign_keys=ON")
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
                                          force_at, force, stop_initiator, stop_purpose, archive_sha256, launch FROM dispatches
                                   WHERE stopped = 0 OR status IN ('sealing','cleaning')""").fetchall()

    def inbound(self, local_board_id: str, *, limit: int = 100):
        with self.connection() as db:
            where = "board_id != ? AND " if local_board_id is not None else ""
            params = (local_board_id,) if local_board_id is not None else ()
            # Every live attempt remains visible even after many newer results.
            live = db.execute(f"""SELECT * FROM dispatches WHERE {where}
                               (stopped=0 OR status IN ('sealing','cleaning'))
                               ORDER BY rowid DESC""", params).fetchall()
            recent = db.execute(f"""SELECT * FROM dispatches WHERE {where}
                                 stopped=1 AND status NOT IN ('sealing','cleaning')
                                 ORDER BY rowid DESC LIMIT ?""", (*params, limit)).fetchall()
            return live + recent

    def inbound_pending(self, board_id: str) -> bool:
        with self.connection() as db:
            return db.execute("""SELECT 1 FROM dispatches WHERE board_id=?
                                 AND (stopped=0 OR status IN ('sealing','cleaning','archived','tombstoned')) LIMIT 1""",
                              (board_id,)).fetchone() is not None

    def live_for_board(self, board_id: str):
        with self.connection() as db:
            return db.execute(
                f"SELECT {_COLUMNS} FROM dispatches WHERE board_id=? AND stopped=0",
                (board_id,),
            ).fetchall()

    def acknowledge_tombstone(self, key: Attempt):
        with self.write() as db:
            row = self._row(db, key)
            if row is None or row["archive_sha256"] is not None or row["status"] not in ("tombstoned", "cleaned"):
                raise BoardError("NODE_STOP_BINDING", "Only a stopped, unarchived tombstone can be acknowledged")
            if row["status"] == "cleaned":
                return {"accepted": True, "status": "cleaned", "alreadyCleaned": True}
            if not row["stopped"]:
                raise BoardError("NODE_STOP_BINDING", "A live attempt cannot be acknowledged")
            db.execute(f"UPDATE dispatches SET status='cleaned' WHERE {_KEY}", key.values)
            self.changed(db)
            return {"accepted": True, "status": "cleaned", "alreadyCleaned": False}

    @staticmethod
    def _count(db, board_id=None):
        query = "SELECT count(*) FROM dispatches WHERE (stopped = 0 OR status = 'sealing')"
        if board_id is None:
            return db.execute(query).fetchone()[0]
        return db.execute(query + " AND board_id = ?", (board_id,)).fetchone()[0]

    def active_count(self, board_id=None):
        with self.connection() as db:
            return self._count(db, board_id)

    def managed_workspace(self, board_id, allocation_id):
        with self.connection() as db:
            return db.execute("SELECT * FROM managed_workspaces WHERE board_id=? AND allocation_id=?",
                              (board_id, allocation_id)).fetchone()

    def has_dispatched_workspace(self, board_id, allocation_id):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM dispatches WHERE board_id=? AND workspace_id=? LIMIT 1",
                              (board_id, allocation_id)).fetchone() is not None

    def unmaterialized_workspace_retired(self, board_id, allocation_id):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM retired_workspaces WHERE board_id=? AND allocation_id=?",
                              (board_id, allocation_id)).fetchone() is not None

    def retire_unmaterialized_workspace(self, board_id, allocation_id, *, retired_at):
        """Record retirement after the admission fence proves the workspace idle."""
        with self.write() as db:
            if self.unmaterialized_workspace_retired(board_id, allocation_id):
                return True
            # Only a dispatch admitted by this ledger binds the allocation to this board.
            inserted = db.execute(
                "INSERT INTO retired_workspaces(board_id, allocation_id, retired_at)"
                " SELECT ?1, ?2, ?3 WHERE EXISTS ("
                " SELECT 1 FROM dispatches WHERE board_id=?1 AND workspace_id=?2)",
                (board_id, allocation_id, retired_at),
            ).rowcount
            if inserted:
                self.changed(db)
            return bool(inserted)

    def inbound_storage_epoch(self, board_id):
        with self.connection() as db:
            row = db.execute("SELECT epoch FROM inbound_storage_epochs WHERE board_id=?", (board_id,)).fetchone()
        return row["epoch"] if row else 0

    def rotate_inbound_storage_epoch(self, board_id):
        with self.write() as db:
            db.execute("INSERT INTO inbound_storage_epochs VALUES (?,1)"
                       " ON CONFLICT(board_id) DO UPDATE SET epoch=epoch+1", (board_id,))

    def active_count_for_workspace(self, board_id, allocation_id):
        with self.connection() as db:
            return db.execute(
                "SELECT count(*) FROM dispatches WHERE board_id=? AND workspace_id=?"
                " AND (stopped=0 OR status IN ('sealing','cleaning'))", (board_id, allocation_id),
            ).fetchone()[0]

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
            allocation = fact.get("allocationId")
            if allocation is not None and db.execute(
                    "SELECT 1 FROM managed_workspaces WHERE board_id=?1 AND allocation_id=?2 AND state!='active'"
                    " UNION ALL SELECT 1 FROM retired_workspaces WHERE board_id=?1 AND allocation_id=?2",
                    (key.board_id, allocation)).fetchone():
                return {**key.fact(), "requestSha256": digest, "status": "conflict",
                        "errorCode": "NODE_WORKSPACE_RETIRED"}
            if draining.is_set() or self._count(db) >= self.capacity:
                return {**key.fact(), "requestSha256": digest, "status": "busy",
                        "errorCode": "NODE_CAPACITY_BUSY", "retryAfterMs": 250}
            db.execute(f"""INSERT INTO dispatches ({_COLUMNS}, request_sha256, launch, token, status, accepted_at, workspace_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'accepted', ?, ?)""",
                       (*key.values, digest, canonical_json(fact), secrets.token_hex(32),
                        datetime.now(timezone.utc).isoformat(), allocation))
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
            owner_stop = fact.get("stopInitiator") == "node-owner"
            if not row["stopped"] and (not row["cancel_requested"] or force and not row["force"] or owner_stop):
                first = not row["cancel_requested"]
                db.execute(f"""UPDATE dispatches SET cancel_requested = 1, force = ?, force_at = ?,
                               cancel_reason = ?, stop_initiator = ?, stop_purpose = ?
                               WHERE {_KEY}""",
                           (int(force), deadline,
                            fact.get("reason") if first or owner_stop else row["cancel_reason"],
                            fact.get("stopInitiator") if first or owner_stop else row["stop_initiator"],
                            fact.get("stopPurpose") if first or owner_stop else row["stop_purpose"], *key.values))
                self.changed(db)
            row = self._row(db, key)
            return {"accepted": True, **stop_view(row), "tombstoned": row["status"] == "tombstoned"}

    def mark_running(self, key: Attempt):
        with self.write() as db:
            if db.execute(f"UPDATE dispatches SET status = 'running', started_at=COALESCE(started_at,?)"
                          f" WHERE {_KEY} AND status = 'accepted'",
                          (datetime.now(timezone.utc).isoformat(), *key.values)).rowcount:
                self.changed(db)

    def record_display(self, key: Attempt, harness: str | None, model: str | None):
        with self.write() as db:
            if db.execute(f"""UPDATE dispatches SET display_harness=COALESCE(display_harness,?),
                              display_model=COALESCE(display_model,?) WHERE {_KEY} AND stopped=0""",
                          (harness, model, *key.values)).rowcount:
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

    def progress(self, key: Attempt, values: dict, *, session=None):
        with self.write() as db:
            row = self._row(db, key)
            if row["stopped"]:
                raise BoardError("ATTEMPT_STOPPED", "Execution already stopped")
            previous = json.loads(row["progress"])
            if previous.get("identityConfirmed") and values.get("identityConfirmed") is False:
                raise BoardError("IDENTITY_CONFLICT", "Identity confirmation cannot be withdrawn")
            self._register_session(db, key, session)
            merged = previous | values
            if merged != previous:
                db.execute(f"UPDATE dispatches SET progress = ? WHERE {_KEY}", (canonical_json(merged), *key.values))
                self.changed(db)

    def owns_session(self, board_id, harness, session_id):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM board_sessions WHERE board_id=? AND harness=? AND session_id=?",
                              (board_id, harness, session_id)).fetchone() is not None

    @staticmethod
    def _register_session(db, key, session):
        if session is not None:
            # The first board to report a native session owns it; a later report
            # of the same identity from another board never claims co-ownership.
            db.execute("INSERT OR IGNORE INTO board_sessions(harness, session_id, board_id) VALUES (?,?,?)",
                       (*session, key.board_id))

    def deletion_material_in_use(self, board_id, task_ids, attempt_ids):
        """Whether any unsettled attempt of these tasks is admitted on this node."""
        if not task_ids and not attempt_ids:
            return False
        with self.connection() as db:
            return db.execute("""SELECT 1 FROM dispatches WHERE board_id = ? AND (task_id IN
                                 (SELECT value FROM json_each(?)) OR attempt_id IN
                                 (SELECT value FROM json_each(?)))
                                 AND (stopped = 0 OR status IN ('sealing', 'cleaning')) LIMIT 1""",
                              (board_id, canonical_json(sorted(task_ids)), canonical_json(sorted(attempt_ids)))).fetchone() is not None

    def record_archive(self, key: Attempt, ready: dict):
        with self.write() as db:
            row = self._row(db, key)
            if row["archive_sha256"] is not None:
                if row["result_sha256"] != ready["resultSha256"] or archive_view(row) != {
                        field: ready[field] for field in ("receiptSha256", "archiveSha256", "archiveBytes", "archiveKind")}:
                    raise BoardError("NODE_RESULT_CONFLICT", "Ready marker disagrees with the immutable archive")
                return
            if row["stopped"] and row["status"] != "sealing":
                raise BoardError("ATTEMPT_STOPPED", "Execution already stopped without an archive")
            self._register_session(db, key, ready.get("session"))
            db.execute(f"""UPDATE dispatches SET status = 'archived', result_sha256 = ?,
                           receipt_sha256 = ?, archive_sha256 = ?, archive_bytes = ?, archive_kind = ? WHERE {_KEY}""",
                       (ready["resultSha256"], ready["receiptSha256"], ready["archiveSha256"],
                        ready["archiveBytes"], ready["archiveKind"], *key.values))
            self.changed(db)

    def record_stop(self, key: Attempt, reason: str, exit_code: int | None):
        with self.write() as db:
            row = self._row(db, key)
            if row["stopped"]:
                return
            if row["archive_sha256"]:
                status = "archived"
            elif reason == "spawn-not-started" and row["cancel_requested"]:
                status = "tombstoned"
            else:
                status = "sealing"
            db.execute(f"""UPDATE dispatches SET status = ?, stopped = 1, stop_reason = ?,
                           probe_unknown = 0, exit_code = ?, finished_at=COALESCE(finished_at,?) WHERE {_KEY}""",
                       (status, reason, exit_code, datetime.now(timezone.utc).isoformat(), *key.values))
            self.changed(db)

    def harness_preparation(self, key, command_id, request):
        with self.connection() as db:
            return self._harness_preparation(db, key, command_id, request)

    def _harness_preparation(self, db, key, command_id, request):
        previous = db.execute(f"SELECT request,response FROM harness_preparations WHERE {_KEY} AND command_id=?",
                              (*key.values, command_id)).fetchone()
        if previous is not None:
            if previous["request"] != canonical_json(request):
                raise BoardError("CONFLICT", "Harness preparation command changed on replay")
            return json.loads(previous["response"])
        row = self._row(db, key)
        if row["stopped"] or row["cancel_requested"]:
            raise BoardError("ATTEMPT_FINISHED", "This attempt cannot start a harness")
        retry, failed = request["retry"], request["failedOnly"]
        if retry and row["harness_retried"]:
            raise BoardError("HARNESS_RETRY_EXHAUSTED", "Only one pre-model retry is permitted per attempt")
        if retry or failed:
            if request["healthRevision"] is None or request["healthRevision"] != row["health_revision"]:
                raise BoardError("HARNESS_REVISION_MISMATCH", "Failure does not name the selected health revision")
        if row["harness_failed"]:
            raise BoardError("HARNESS_RETRY_EXHAUSTED", "This attempt already recorded its launch failure")
        return None

    def record_harness_preparation(self, key, command_id, name, request, discovered):
        with self.write() as db:
            previous = self._harness_preparation(db, key, command_id, request)
            if previous is not None:
                return previous
            retry, failed = request["retry"], request["failedOnly"]
            if failed:
                health = db.execute("SELECT fact FROM harness_health WHERE harness=?", (name,)).fetchone()
                record = json.loads(health["fact"])
                if record["revision"] == request["healthRevision"]:
                    discovered = record | {"status": "unhealthy", "available": False,
                                           "reason": "pre-model-launch-failed"}
            if discovered is not None:
                revision = db.execute("SELECT COALESCE(max(health_revision),0)+1 FROM harness_health").fetchone()[0]
                record = discovered | {"revision": revision}
                db.execute("INSERT INTO harness_health VALUES (?,?,?) ON CONFLICT(harness) DO UPDATE SET"
                           " health_revision=excluded.health_revision,fact=excluded.fact",
                           (name, revision, canonical_json(record)))
            unknown = record["status"] == "unknown" or (record.get("lastProbe") or {}).get("status") == "unknown"
            db.execute(f"""UPDATE dispatches SET health_revision=?,harness_retried=max(harness_retried,?),
                            harness_failed=?,harness_probe_unknown=? WHERE {_KEY}""",
                       (record["revision"], int(retry), int(failed), int(unknown), *key.values))
            response = {"harness": record, "retry": retry}
            db.execute("INSERT INTO harness_preparations VALUES (?,?,?,?,?,?,?,?)",
                       (*key.values, command_id, canonical_json(request), canonical_json(response)))
            self.changed(db)
            return response

    def set_harness_probe(self, key, unknown):
        with self.write() as db:
            if db.execute(f"UPDATE dispatches SET harness_probe_unknown=? WHERE {_KEY} AND harness_probe_unknown!=?",
                          (int(unknown), *key.values, int(unknown))).rowcount:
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
            "archiveBytes": row["archive_bytes"], "archiveKind": row["archive_kind"]}


def require_archive(row, sha256):
    if row is None or row["archive_sha256"] is None:
        raise BoardError("NODE_ARCHIVE_NOT_FOUND", "No archive for this attempt")
    if sha256 != row["archive_sha256"]:
        raise BoardError("NODE_ARCHIVE_MISMATCH", "Archive digest does not match this attempt")
