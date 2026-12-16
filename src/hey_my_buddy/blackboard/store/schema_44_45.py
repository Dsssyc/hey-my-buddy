"""Give each existing board and its local execution node durable identities."""

from datetime import datetime, timezone
import hashlib
import json
import platform
import re
import sys
import uuid


BOARD_IDENTITY_DDL = """
CREATE TABLE board_identity (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    board_id TEXT NOT NULL CHECK (length(trim(board_id)) > 0),
    created_at TEXT NOT NULL
);
"""

EXECUTION_NODES_DDL = """
CREATE TABLE execution_nodes (
    node_id TEXT PRIMARY KEY CHECK (length(trim(node_id)) > 0),
    alias TEXT NOT NULL UNIQUE CHECK (length(trim(alias)) > 0),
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

ATTEMPT_DISPATCHES_DDL = """
CREATE TABLE attempt_dispatches (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    request_sha256 TEXT CHECK (length(request_sha256) = 64),
    input_ref_json TEXT CHECK (input_ref_json IS NULL OR (json_valid(input_ref_json) AND json_type(input_ref_json) = 'object')),
    current_call_id TEXT,
    dispatch_state TEXT NOT NULL
        CHECK (dispatch_state IN ('preparing-input','pending-unstarted','inflight-unknown','busy-backoff','accepted')),
    retry_after TEXT,
    receipt_sha256 TEXT CHECK (receipt_sha256 IS NULL OR length(receipt_sha256) = 64),
    archive_sha256 TEXT CHECK (archive_sha256 IS NULL OR length(archive_sha256) = 64),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((dispatch_state = 'busy-backoff') = (retry_after IS NOT NULL)),
    CHECK ((request_sha256 IS NULL) = (input_ref_json IS NULL)),
    CHECK ((dispatch_state = 'preparing-input') = (request_sha256 IS NULL AND input_ref_json IS NULL))
);
"""

QUOTA_GROUPS_DDL = """
CREATE TABLE quota_groups (
    group_id TEXT PRIMARY KEY CHECK (length(trim(group_id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    default_key TEXT UNIQUE,
    concurrency_limit INTEGER CHECK (concurrency_limit >= 1),
    consecutive_rejections INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_rejections >= 0),
    cooling_until TEXT,
    last_rejected_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((consecutive_rejections = 0 AND cooling_until IS NULL AND last_rejected_at IS NULL)
        OR (consecutive_rejections > 0 AND last_rejected_at IS NOT NULL))
);
"""

NODE_TABLES = {
    "harness_health": """
CREATE TABLE harness_health (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    manual_path TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('unknown','ready','missing','login-required','unhealthy')),
    record_json TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT,
    expires_at TEXT,
    scan_after TEXT,
    PRIMARY KEY (node_id, harness)
);
""",
    "harness_account_reads": """
CREATE TABLE harness_account_reads (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (node_id, harness)
);
""",
    "catalog_current": """
CREATE TABLE catalog_current (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    content TEXT,
    updated_at TEXT NOT NULL,
    read_at TEXT,
    account_status TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY (node_id, harness)
);
""",
    "model_services": """
CREATE TABLE model_services (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    harness           TEXT NOT NULL,
    provider          TEXT NOT NULL,
    model             TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    context_window INTEGER,
    input_modalities_json TEXT NOT NULL DEFAULT '[]',
    unavailable_code TEXT,
    unavailable_params_json TEXT,
    unavailable_content TEXT,
    pending_since TEXT,
    confirmed_absent_at TEXT,
    quota_group_id TEXT NOT NULL REFERENCES quota_groups(group_id) ON DELETE RESTRICT,
    source_sequence INTEGER,
    CHECK ((unavailable_code IS NULL) = (unavailable_params_json IS NULL)),
    PRIMARY KEY (node_id, harness, provider, model)
);
""",
    "buddies": """
CREATE TABLE buddies (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    buddy_id          TEXT PRIMARY KEY,
    alias             TEXT,
    harness             TEXT NOT NULL,
    provider            TEXT NOT NULL,
    model               TEXT NOT NULL,
    effort              TEXT NOT NULL,
    effort_rank         INTEGER NOT NULL DEFAULT 0,
    retired             INTEGER NOT NULL DEFAULT 0,
    enabled             INTEGER NOT NULL DEFAULT 1,
    UNIQUE (node_id, harness, provider, model, effort),
    FOREIGN KEY (node_id, harness, provider, model)
        REFERENCES model_services(node_id, harness, provider, model) ON DELETE RESTRICT
);
""",
    "model_correspondences": """
CREATE TABLE model_correspondences (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    correspondence_id TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(model_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('same-name','profile','user')),
    evidence_url TEXT,
    evidence_date TEXT,
    CHECK ((source='profile' AND evidence_url IS NOT NULL AND evidence_url <> '' AND evidence_date IS NOT NULL AND evidence_date <> '')
        OR (source!='profile' AND evidence_url IS NULL AND evidence_date IS NULL))
);
""",
    "buddy_infrastructure_failures": """
CREATE TABLE buddy_infrastructure_failures (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    buddy_id TEXT PRIMARY KEY,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (typeof(count)='integer' AND count > 0),
    last_at TEXT NOT NULL,
    UNIQUE (node_id, harness, provider, model, effort)
);
""",
    "attempts": """
CREATE TABLE attempts (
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
    stop_initiator      TEXT CHECK (stop_initiator IN ('host','lead','console','service','unknown')),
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
""",
    "workflow_runs": """
CREATE TABLE workflow_runs (
    target_node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    run_id                  TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE RESTRICT,
    macro_task_id            TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    standalone_project_id    TEXT REFERENCES projects(project_id) ON DELETE RESTRICT,
    project_kind             TEXT NOT NULL CHECK (project_kind IN ('git','folder')),
    checkout                 TEXT NOT NULL CHECK (checkout IN ('existing','worktree','none')),
    title                   TEXT,
    activity_seq            INTEGER NOT NULL DEFAULT 0,
    activity_at             TEXT,
    creation_key            TEXT,
    buddy_json TEXT,
    buddy_revision INTEGER NOT NULL DEFAULT 0,
    validated_buddy_revision INTEGER,
    current_routing_id      TEXT,
    execution_workspace_json TEXT NOT NULL,
    workspace_id            TEXT,
    workspace_manifest_sha256 TEXT,
    state                   TEXT NOT NULL
        CHECK (state IN ('executing','awaiting-host','waiting-owned','delivered','accepted','concluded','cancelled','failed')),
    active_request_id       TEXT,
    current_turn_id         TEXT,
    current_attempt_id      TEXT,
    continuation_count      INTEGER NOT NULL DEFAULT 0,
    final_artifact_id       TEXT,
    final_attempt_id        TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    delegation_authority INTEGER NOT NULL DEFAULT 0 CHECK (delegation_authority IN (0,1)),
    CHECK ((macro_task_id IS NULL AND standalone_project_id IS NOT NULL)
        OR (macro_task_id IS NOT NULL AND standalone_project_id IS NULL)),
    CHECK ((checkout='none' AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
        OR (checkout IN ('existing','worktree') AND project_kind='git' AND
            ((state IN ('accepted','concluded') AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
            OR (state NOT IN ('accepted','concluded') AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL))))
);
""",
    "router_dispatches": """
CREATE TABLE router_dispatches (
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    task_id      TEXT NOT NULL PRIMARY KEY REFERENCES tasks(task_id) ON DELETE RESTRICT,
    decision_id  TEXT NOT NULL,
    round        INTEGER NOT NULL CHECK (round >= 1),
    router_index INTEGER NOT NULL CHECK (router_index >= 0),
    buddy_id   TEXT NOT NULL,
    harness      TEXT NOT NULL,
    provider     TEXT NOT NULL,
    model        TEXT NOT NULL,
    effort       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (decision_id, round) REFERENCES router_requests(decision_id, round) ON DELETE RESTRICT
);
""",
}

NODE_INDEXES = (
    "CREATE INDEX model_services_quota_group_idx ON model_services(quota_group_id)",
    """CREATE UNIQUE INDEX attempts_effective_unique ON attempts(task_id)
    WHERE execution_state IN ('starting','executing','finalizing','uncertain');""",
    """CREATE INDEX attempts_active_idx ON attempts(execution_state);""",
    """CREATE INDEX attempts_model_service_idx
    ON attempts(node_id, model_harness, model_provider, model_model) WHERE model_model IS NOT NULL;""",
    """CREATE INDEX model_correspondences_service_idx
    ON model_correspondences(node_id, harness, provider, model);""",
    """CREATE INDEX buddies_harness_idx ON buddies(node_id, harness, buddy_id);""",
    """CREATE INDEX workflow_runs_state_idx ON workflow_runs(state, updated_at);""",
    """CREATE INDEX workflow_runs_macro_task_idx ON workflow_runs(macro_task_id, activity_seq DESC, run_id DESC);""",
    """CREATE INDEX workflow_runs_activity_idx ON workflow_runs(activity_seq);""",
    """CREATE UNIQUE INDEX workflow_runs_creation_key_unique ON workflow_runs(creation_key) WHERE creation_key IS NOT NULL;""",
    """CREATE UNIQUE INDEX attempts_router_binding_unique ON attempts(attempt_id, task_id, generation);""",
    """CREATE UNIQUE INDEX attempts_router_outcome_binding_unique ON attempts(attempt_id, task_id);""",
)

CORRESPONDENCE_TRIGGERS = (
    """CREATE TRIGGER model_correspondences_no_update BEFORE UPDATE ON model_correspondences
BEGIN SELECT RAISE(ABORT, 'model correspondence rows cannot be updated; undo deletes the latest change'); END;""",
    """CREATE TRIGGER model_correspondences_delete_latest_only BEFORE DELETE ON model_correspondences
WHEN NOT EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid<OLD.rowid)
    OR EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid>OLD.rowid)
BEGIN SELECT RAISE(ABORT, 'model correspondences only delete the latest change of a service'); END;""",
)


def legacy_buddy_id(*identity_parts):
    """Encode identity parts with the schema 44 catalog's buddy ID rules."""
    identity = ":".join(identity_parts)
    safe = re.sub(r"[^A-Za-z0-9._:-]", "-", identity)
    if safe == identity and len(identity) <= 128:
        return identity
    return safe[:95] + ":" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def _convert_selections(connection, node_id):
    rows = connection.execute(
        "SELECT continuation_id, buddy_selection_json FROM workflow_continuations "
        "WHERE buddy_selection_json IS NOT NULL"
    ).fetchall()
    for continuation_id, encoded in rows:
        selection = json.loads(encoded)
        if selection == "route":
            converted = {"kind": "route"}
        else:
            harness, provider, model, effort = selection.split(" / ")
            converted = {"kind": "buddy", "nodeId": node_id, "harness": harness,
                         "provider": provider, "model": model, "effort": effort}
        connection.execute(
            "UPDATE workflow_continuations SET buddy_selection_json=? WHERE continuation_id=?",
            (json.dumps(converted, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
             continuation_id),
        )


def upgrade(connection):
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    node_id = str(uuid.uuid4())
    connection.execute(BOARD_IDENTITY_DDL)
    connection.execute("INSERT INTO board_identity(id, board_id, created_at) VALUES(1, ?, ?)",
                       (str(uuid.uuid4()), now))
    connection.execute(EXECUTION_NODES_DDL)
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_local_unique ON execution_nodes(is_local) WHERE is_local = 1"
    )
    connection.execute(
        "INSERT INTO execution_nodes(node_id, alias, is_local, platform, arch, created_at, updated_at) "
        "VALUES(?, 'local', 1, ?, ?, ?, ?)", (node_id, sys.platform, platform.machine() or "unknown", now, now),
    )
    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_relay_route_unique ON execution_nodes(relay_route) WHERE relay_route IS NOT NULL")
    connection.execute(QUOTA_GROUPS_DDL)
    cooling = {(row["harness"], row["provider"]): tuple(row)[2:]
               for row in connection.execute(
                   "SELECT harness,provider,consecutive_rejections,cooling_until,last_rejected_at FROM provider_cooling")}
    connection.execute("DROP TABLE provider_cooling")
    buddy_ids = {(harness, provider, model, effort): buddy_id
                 for harness, provider, model, effort, buddy_id in connection.execute(
                     "SELECT harness, provider, model, effort, buddy_id FROM buddies")}

    # Recreate each table under its original name so SQLite leaves foreign keys
    # in the referring tables alone. The caller holds the upgrade transaction.
    names = set()
    for table, ddl in NODE_TABLES.items():
        rows = [dict(row) for row in connection.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid")]
        connection.execute(f"DROP TABLE {table}")
        connection.execute(ddl)
        node_column = "target_node_id" if table == "workflow_runs" else "node_id"
        for row in rows:
            row[node_column] = node_id
            if table == "model_services":
                identity = (row["harness"], row["provider"], row["model"])
                group_id = str(uuid.uuid4())
                name = " / ".join(identity)
                while name in names:
                    name += f" ({uuid.uuid4().hex[:8]})"
                names.add(name)
                default_key = json.dumps(identity, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                rejection = cooling.get(identity[:2], (0, None, None))
                connection.execute(
                    "INSERT INTO quota_groups(group_id,name,default_key,concurrency_limit,"
                    "consecutive_rejections,cooling_until,last_rejected_at,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (group_id, name, default_key, row["concurrency_limit"], *rejection, now, now),
                )
                row["quota_group_id"] = group_id
            if table == "buddy_infrastructure_failures":
                identity = (row["harness"], row["provider"], row["model"], row["effort"])
                row["buddy_id"] = buddy_ids.get(identity) or legacy_buddy_id(*identity)
        columns = ["rowid", *(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))]
        connection.executemany(
            f"INSERT INTO {table}({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
            ([row[column] for column in columns] for row in rows),
        )
    for statement in NODE_INDEXES:
        connection.execute(statement)
    for statement in CORRESPONDENCE_TRIGGERS:
        connection.execute(statement)
    connection.execute(ATTEMPT_DISPATCHES_DDL)
    connection.execute(
        "CREATE INDEX attempt_dispatches_state_idx ON attempt_dispatches(dispatch_state, retry_after)"
    )
    _convert_selections(connection, node_id)
    connection.execute("UPDATE meta SET value='45' WHERE key='schema_version'")
