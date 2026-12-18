"""Separate execution node names from Board aliases and remove remote path facts."""
import json
import sqlite3


_NODE_TABLE = """CREATE TABLE execution_nodes (
    node_id TEXT PRIMARY KEY CHECK (length(trim(node_id)) > 0),
    node_name TEXT NOT NULL CHECK (length(trim(node_name)) > 0),
    alias TEXT CHECK (alias IS NULL OR length(trim(alias)) > 0),
    is_local INTEGER NOT NULL DEFAULT 0 CHECK (is_local IN (0, 1)),
    platform TEXT NOT NULL CHECK (length(trim(platform)) > 0),
    arch TEXT NOT NULL CHECK (length(trim(arch)) > 0),
    trust_state TEXT NOT NULL DEFAULT 'active' CHECK (trust_state IN ('active','revoked')),
    relay_route TEXT CHECK ((is_local=1 AND relay_route IS NULL) OR is_local=0),
    ledger_id TEXT CHECK (ledger_id IS NULL OR length(trim(ledger_id)) > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_NODE_INDEXES = """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_display_name_unique ON execution_nodes(COALESCE(alias, node_name));
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_local_unique ON execution_nodes(is_local) WHERE is_local = 1;
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_relay_route_unique ON execution_nodes(relay_route) WHERE relay_route IS NOT NULL;
"""


def _redact_candidates(record):
    for candidate in record.get("candidates") or ():
        candidate.pop("path", None)


def upgrade(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TEMP TABLE old_execution_nodes AS SELECT rowid AS old_rowid,* FROM execution_nodes"
    )
    connection.execute("DROP TABLE execution_nodes")
    connection.execute(_NODE_TABLE)
    connection.execute(
        "INSERT INTO execution_nodes"
        " (rowid,node_id,node_name,alias,is_local,platform,arch,trust_state,relay_route,ledger_id,created_at,updated_at)"
        " SELECT old_rowid,node_id,alias,NULL,is_local,platform,arch,trust_state,relay_route,ledger_id,created_at,updated_at"
        " FROM old_execution_nodes"
    )
    connection.execute("DROP TABLE old_execution_nodes")
    for statement in _NODE_INDEXES.splitlines():
        connection.execute(statement)

    for node_id, harness, content in connection.execute(
        "SELECT node_id,harness,record_json FROM harness_health"
        " WHERE node_id != (SELECT node_id FROM execution_nodes WHERE is_local=1)"
    ).fetchall():
        record = json.loads(content)
        for field in ("executable", "command", "manualPath", "fingerprint", "locationFingerprint", "scanFingerprint", "nodeCandidates"):
            record.pop(field, None)
        _redact_candidates(record)
        if record.get("lastProbe") is not None:
            _redact_candidates(record["lastProbe"])
        connection.execute(
            "UPDATE harness_health SET manual_path=NULL, record_json=? WHERE node_id=? AND harness=?",
            (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")), node_id, harness),
        )
    connection.execute("UPDATE meta SET value='46' WHERE key='schema_version'")
