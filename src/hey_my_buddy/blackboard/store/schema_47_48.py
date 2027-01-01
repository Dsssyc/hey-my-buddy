"""Add execution-node account scope, peer identity and a publishable local name."""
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
    updated_at TEXT NOT NULL,
    account_scope TEXT NOT NULL DEFAULT 'shared' CHECK (account_scope IN ('shared','separate')),
    peer_board_id TEXT CHECK (peer_board_id IS NULL OR length(trim(peer_board_id)) > 0),
    CHECK (is_local = 0 OR account_scope = 'shared'),
    CHECK (lower(trim(node_name)) != 'local')
);
"""

_NODE_INDEXES = """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_display_name_unique ON execution_nodes(COALESCE(alias, node_name));
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_local_unique ON execution_nodes(is_local) WHERE is_local = 1;
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_relay_route_unique ON execution_nodes(relay_route) WHERE relay_route IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_peer_board_unique ON execution_nodes(peer_board_id) WHERE peer_board_id IS NOT NULL;
"""

_ATTEMPTS_TABLE = """CREATE TABLE attempts (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    attempt_id          TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    generation          INTEGER NOT NULL,
    nonce_verifier      TEXT NOT NULL,
    execution_state     TEXT NOT NULL
        CHECK (execution_state IN ('starting','executing','finalizing','uncertain','finished')),
    ownership           TEXT NOT NULL DEFAULT 'owned' CHECK (ownership IN ('owned','uncertain')),
    -- The attempt's own waiting facts, each owned by exactly one writer: the
    -- connection reason while the execution's liveness is unresolved, an unknown
    -- harness probe observed before or without a reconnect, and the Router's
    -- control wait. A restart-marked uncertain attempt and a live-session
    -- disconnect are distinguished by the reason itself.
    connection_reason TEXT CHECK (connection_reason IN ('attempt-uncertain-after-restart','execution-connection-unknown')),
    probe_unknown     INTEGER NOT NULL DEFAULT 0 CHECK (probe_unknown IN (0,1)),
    waiting_reason    TEXT CHECK (waiting_reason IN ('router-input-unknown')),
    -- The monotone barrier of the execution's waiting hints: every hint carries
    -- a per-attempt sequence, and only a higher one rewrites waiting_reason,
    -- so a late replay of an older dispatch cannot revive a cleared wait.
    waiting_hint_seq  INTEGER NOT NULL DEFAULT 0 CHECK (waiting_hint_seq >= 0),
    -- Frozen at admission for the attempt's own recorded session file.
    session_group_id   TEXT,
    runtime_identity    TEXT,
    adapter             TEXT NOT NULL,
    -- Frozen model-service identity (harness/provider/model, no effort dimension).
    -- Written once by the claim transaction that resolved it and never updated
    -- afterwards, so a historical or shutdown-uncertain attempt can never change
    -- which model service's concurrency slot it occupies. NULL for model-less work
    -- (commands) which counts only against the machine-wide ceiling.
    model_harness       TEXT,
    model_provider      TEXT,
    model_model         TEXT,
    model_id            TEXT REFERENCES models(model_id) ON DELETE RESTRICT,
    result_json         TEXT,
    result_form         TEXT CHECK (result_form IN ('archived-report-v1','current-report-v2')),
    shutdown_confirmed  INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at TEXT,
    stop_initiator      TEXT CHECK (stop_initiator IN ('host','lead','console','service','unknown','node-owner')),
    stop_purpose        TEXT CHECK (stop_purpose IN ('pause','end')),
    grace_deadline      TEXT,
    force_reason        TEXT,
    force_requested_at  TEXT,
    identity_confirmed_at TEXT,
    cleanup_pending     INTEGER NOT NULL DEFAULT 0 CHECK (cleanup_pending IN (0,1)),
    started_at          TEXT,
    finished_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 1,
    CHECK ((result_json IS NULL AND result_form IS NULL)
        OR (result_json IS NOT NULL AND result_form IS NOT NULL)),
    -- The connection reason names why a still-running attempt is uncertain: it
    -- is bound to execution_state, not ownership, because a finished attempt may
    -- keep its historical uncertain ownership, and a committed result ends every
    -- live connection question without proving a stop.
    CHECK ((execution_state='uncertain' AND result_json IS NULL AND connection_reason IS NOT NULL)
        OR ((execution_state!='uncertain' OR result_json IS NOT NULL) AND connection_reason IS NULL)),
    -- Receiving a receipt settles every wait: no probe flag or Router wait may
    -- survive into finalizing, finished or a committed result.
    CHECK ((execution_state NOT IN ('finalizing','finished') AND result_json IS NULL)
        OR (probe_unknown = 0 AND waiting_reason IS NULL)),
    UNIQUE(task_id, generation)
);
"""

_ATTEMPT_INDEXES = """CREATE UNIQUE INDEX attempts_effective_unique ON attempts(task_id)
    WHERE execution_state IN ('starting','executing','finalizing','uncertain');
CREATE INDEX attempts_active_idx ON attempts(execution_state);
CREATE INDEX attempts_model_service_idx
    ON attempts(node_id, model_harness, model_provider, model_model) WHERE model_model IS NOT NULL;
CREATE UNIQUE INDEX attempts_router_binding_unique ON attempts(attempt_id, task_id, generation);
CREATE UNIQUE INDEX attempts_router_outcome_binding_unique ON attempts(attempt_id, task_id);
"""

_ATTEMPT_COLUMNS = "node_id, attempt_id, task_id, generation, nonce_verifier, execution_state, ownership, connection_reason, probe_unknown, waiting_reason, waiting_hint_seq, session_group_id, runtime_identity, adapter, model_harness, model_provider, model_model, model_id, result_json, result_form, shutdown_confirmed, cancel_requested_at, stop_initiator, stop_purpose, grace_deadline, force_reason, force_requested_at, identity_confirmed_at, cleanup_pending, started_at, finished_at, created_at, updated_at, revision"


def upgrade(connection: sqlite3.Connection) -> None:
    # Recreate under the original name so all inbound foreign keys keep their targets.
    connection.execute(
        "CREATE TEMP TABLE old_execution_nodes AS SELECT rowid AS old_rowid,* FROM execution_nodes"
    )
    connection.execute("DROP TABLE execution_nodes")
    connection.execute(_NODE_TABLE)
    connection.execute(
        """INSERT INTO execution_nodes
        (rowid,node_id,node_name,alias,is_local,platform,arch,trust_state,relay_route,ledger_id,created_at,updated_at)
        SELECT old_rowid,node_id,
            CASE WHEN reserved_local THEN
                CASE platform WHEN 'darwin' THEN 'mac' WHEN 'win32' THEN 'win'
                    WHEN 'linux' THEN 'linux' ELSE 'node' END || '-' || lower(substr(node_id,1,4))
                ELSE node_name END,
            CASE WHEN reserved_local THEN COALESCE(alias,'local') ELSE alias END,
            is_local,platform,arch,trust_state,relay_route,ledger_id,created_at,updated_at
        FROM (SELECT *, is_local=1 AND lower(trim(node_name))='local' AS reserved_local
              FROM old_execution_nodes)"""
    )
    connection.execute("DROP TABLE old_execution_nodes")
    for statement in _NODE_INDEXES.splitlines():
        connection.execute(statement)
    # A new stop initiator is a stored form change. Keep rowids because several
    # historical references and index orderings preserve insertion identity.
    connection.execute("CREATE TEMP TABLE old_attempts AS SELECT rowid AS old_rowid,* FROM attempts")
    connection.execute("DROP TABLE attempts")
    connection.execute(_ATTEMPTS_TABLE)
    connection.execute(f"INSERT INTO attempts(rowid,{_ATTEMPT_COLUMNS}) "
                       f"SELECT old_rowid,{_ATTEMPT_COLUMNS} FROM old_attempts")
    connection.execute("DROP TABLE old_attempts")
    for statement in _ATTEMPT_INDEXES.split(";"):
        if statement.strip():
            connection.execute(statement)
    connection.execute("UPDATE meta SET value='48' WHERE key='schema_version'")
