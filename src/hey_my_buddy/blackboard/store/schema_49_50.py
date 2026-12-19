"""Separate stopped work from terminal cancellation and reserve node bridge ownership."""
import sqlite3

_TASKS = (
    """CREATE TEMP TABLE schema_50_stock AS SELECT rowid AS stock_rowid,
    task_id,
    request_id,
    spec_json,
    input_fingerprint,
    fingerprint_version,
    adapter,
    cwd,
    CASE state WHEN 'concluded' THEN 'cancelled'
        WHEN 'cancelled' THEN CASE WHEN EXISTS (
            SELECT 1 FROM workflow_runs r WHERE r.run_id=tasks.task_id
            AND r.state IN ('cancelled','awaiting-host')
        ) THEN 'interrupted' ELSE 'cancelled' END ELSE state END,
    queue_reason,
    revision,
    selected_attempt_id,
    active_attempt_id,
    created_at,
    updated_at,
    accepted_at,
    acceptance_note,
    review_rejected_at,
    review_rejection_note
FROM tasks""",
    "DROP TABLE tasks",
    """CREATE TABLE IF NOT EXISTS "tasks" (
    task_id                 TEXT PRIMARY KEY,
    request_id              TEXT NOT NULL UNIQUE,
    spec_json               TEXT NOT NULL,
    input_fingerprint       TEXT NOT NULL,
    fingerprint_version     INTEGER NOT NULL,
    adapter                 TEXT NOT NULL,
    cwd                     TEXT NOT NULL,
    state                   TEXT NOT NULL
        CHECK (state IN ('queued','running','cancelling','completed','failed','interrupted','cancelled','reconciliation-needed')),
    queue_reason            TEXT,
    revision                INTEGER NOT NULL,
    selected_attempt_id     TEXT,
    active_attempt_id       TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    accepted_at             TEXT,
    acceptance_note         TEXT,
    review_rejected_at      TEXT,
    review_rejection_note   TEXT,
    CHECK ((adapter='decision' AND json_extract(spec_json,'$.expectedSeconds') IS NULL)
        OR (adapter!='decision' AND json_type(spec_json,'$.expectedSeconds') IS 'integer'
            AND json_extract(spec_json,'$.expectedSeconds') > 0)),
    -- A running task's reason lives on its active attempt row; the task's own
    -- reason is the queued writer's fact and never coexists with an attempt.
    CHECK (active_attempt_id IS NULL OR queue_reason IS NULL),
    CHECK (queue_reason IS NULL OR queue_reason NOT IN ('attempt-uncertain-after-restart','execution-connection-unknown','harness-probe-unknown','router-input-unknown'))
)""",
    """INSERT INTO tasks(rowid,
        task_id, request_id, spec_json, input_fingerprint, fingerprint_version,
        adapter, cwd, state, queue_reason, revision,
        selected_attempt_id, active_attempt_id, created_at, updated_at, accepted_at,
        acceptance_note, review_rejected_at, review_rejection_note
    ) SELECT * FROM schema_50_stock""",
    "DROP TABLE schema_50_stock",
    """CREATE INDEX IF NOT EXISTS tasks_state_idx ON tasks(state, created_at)""",
)

_WORKFLOW_RUNS = (
    """CREATE TEMP TABLE schema_50_stock AS SELECT rowid AS stock_rowid,
    target_node_id,
    run_id,
    macro_task_id,
    standalone_project_id,
    project_kind,
    checkout,
    title,
    activity_seq,
    activity_at,
    creation_key,
    buddy_json,
    buddy_revision,
    validated_buddy_revision,
    current_routing_id,
    execution_workspace_json,
    workspace_id,
    workspace_manifest_sha256,
    CASE state WHEN 'concluded' THEN 'cancelled' WHEN 'cancelled' THEN 'interrupted' ELSE state END,
    active_request_id,
    current_turn_id,
    current_attempt_id,
    continuation_count,
    final_artifact_id,
    final_attempt_id,
    created_at,
    updated_at,
    delegation_authority
FROM workflow_runs""",
    "DROP TABLE workflow_runs",
    """CREATE TABLE workflow_runs (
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
        CHECK (state IN ('executing','awaiting-host','waiting-owned','delivered','interrupted','failed','accepted','cancelled')),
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
            ((state IN ('accepted','cancelled') AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
            OR (state NOT IN ('accepted','cancelled') AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL))))
)""",
    """INSERT INTO workflow_runs(rowid,
        target_node_id, run_id, macro_task_id, standalone_project_id, project_kind,
        checkout, title, activity_seq, activity_at, creation_key,
        buddy_json, buddy_revision, validated_buddy_revision, current_routing_id, execution_workspace_json,
        workspace_id, workspace_manifest_sha256, state, active_request_id, current_turn_id,
        current_attempt_id, continuation_count, final_artifact_id, final_attempt_id, created_at,
        updated_at, delegation_authority
    ) SELECT * FROM schema_50_stock""",
    "DROP TABLE schema_50_stock",
    """CREATE INDEX workflow_runs_state_idx ON workflow_runs(state, updated_at)""",
    """CREATE INDEX workflow_runs_macro_task_idx ON workflow_runs(macro_task_id, activity_seq DESC, run_id DESC)""",
    """CREATE INDEX workflow_runs_activity_idx ON workflow_runs(activity_seq)""",
    """CREATE UNIQUE INDEX workflow_runs_creation_key_unique ON workflow_runs(creation_key) WHERE creation_key IS NOT NULL""",
)

_WORKFLOW_ARTIFACTS = (
    """CREATE TEMP TABLE schema_50_stock AS SELECT rowid AS stock_rowid,
    artifact_id,
    run_id,
    turn_id,
    attempt_id,
    kind,
    content_form,
    manifest_json,
    workspace_id,
    input_manifest_sha256,
    output_snapshot_sha256,
    shared_refs_sha256,
    record_path,
    record_sha256,
    CASE response_kind WHEN 'conclude' THEN 'cancel' ELSE response_kind END,
    response_id,
    workspace_facts_role,
    workspace_kind,
    checkout_root,
    repository_path,
    input_commit,
    staged_commit,
    output_workspace_id,
    output_manifest_sha256,
    output_commit,
    output_action,
    output_origin,
    created_at
FROM workflow_artifacts""",
    "DROP TABLE workflow_artifacts",
    """CREATE TABLE IF NOT EXISTS workflow_artifacts (
    artifact_id     TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    turn_id         TEXT,
    attempt_id      TEXT,
    kind            TEXT NOT NULL CHECK (kind IN ('input','turn-input','output','resolved-output','partial-output','abandoned-site','shared-refs','result')),
    content_form    TEXT NOT NULL CHECK (content_form IN ('sealed-inline-v1','input-reference','record-reference','result-reference')),
    manifest_json   TEXT,
    workspace_id    TEXT,
    input_manifest_sha256 TEXT,
    output_snapshot_sha256 TEXT,
    shared_refs_sha256 TEXT,
    record_path     TEXT,
    record_sha256   TEXT,
    response_kind   TEXT,
    response_id     TEXT,
    workspace_facts_role TEXT CHECK (workspace_facts_role IN ('owner','reference')),
    workspace_kind  TEXT CHECK (workspace_kind IN ('existing','worktree')),
    checkout_root   TEXT,
    repository_path TEXT,
    input_commit    TEXT,
    staged_commit   TEXT,
    output_workspace_id TEXT,
    output_manifest_sha256 TEXT,
    output_commit   TEXT,
    output_action   TEXT CHECK (output_action IN ('restore','adopt')),
    output_origin   TEXT CHECK (output_origin IN ('worker','host')),
    created_at      TEXT NOT NULL,
    CHECK ((response_kind IS NULL) = (response_id IS NULL)),
    CHECK (response_kind IS NULL OR response_kind IN ('accept','continue','cancel')),
    CHECK (response_kind IS NULL OR kind IN ('output','resolved-output','partial-output','abandoned-site','result')),
    CHECK ((kind IN ('input','turn-input') AND workspace_id IS NOT NULL AND input_manifest_sha256 IS NOT NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NULL)
        OR (kind IN ('output','resolved-output','partial-output','abandoned-site') AND workspace_id IS NULL
            AND input_manifest_sha256 IS NULL AND output_snapshot_sha256 IS NOT NULL AND shared_refs_sha256 IS NULL)
        OR (kind='shared-refs' AND workspace_id IS NULL AND input_manifest_sha256 IS NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NOT NULL)
        OR (kind='result' AND workspace_id IS NULL AND input_manifest_sha256 IS NULL
            AND output_snapshot_sha256 IS NULL AND shared_refs_sha256 IS NULL)),
    CHECK ((content_form='sealed-inline-v1' AND manifest_json IS NOT NULL AND record_path IS NULL AND record_sha256 IS NULL)
        OR (content_form='input-reference' AND kind='input' AND manifest_json IS NULL
            AND record_path IS NULL AND record_sha256 IS NULL)
        OR (content_form='record-reference' AND kind IN ('output','resolved-output','partial-output','abandoned-site')
            AND manifest_json IS NULL AND record_path IS NOT NULL AND record_sha256 IS NOT NULL)
        OR (content_form='result-reference' AND kind='result' AND turn_id IS NOT NULL AND attempt_id IS NOT NULL
            AND manifest_json IS NULL AND record_path IS NOT NULL AND record_sha256 IS NOT NULL)),
    CHECK ((kind='result') = (content_form='result-reference')),
    CHECK ((kind='input' AND workspace_facts_role='owner' AND workspace_kind IS NOT NULL
            AND checkout_root IS NOT NULL AND repository_path IS NOT NULL
            AND input_commit IS NOT NULL AND staged_commit IS NOT NULL)
        OR (kind='input' AND workspace_facts_role='reference' AND workspace_kind IS NULL
            AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)
        OR (kind!='input' AND workspace_facts_role IS NULL AND workspace_kind IS NULL
            AND checkout_root IS NULL AND repository_path IS NULL
            AND input_commit IS NULL AND staged_commit IS NULL)),
    CHECK (kind!='input' OR workspace_facts_role IS NOT NULL),
    CHECK ((kind IN ('output','resolved-output','partial-output','abandoned-site')
            AND attempt_id IS NOT NULL AND output_workspace_id IS NOT NULL
            AND output_manifest_sha256 IS NOT NULL AND output_commit IS NOT NULL)
        OR (kind NOT IN ('output','resolved-output','partial-output','abandoned-site')
            AND output_workspace_id IS NULL AND output_manifest_sha256 IS NULL
            AND output_commit IS NULL AND output_action IS NULL)),
    CHECK ((kind='resolved-output' AND output_action IS NOT NULL)
        OR (kind!='resolved-output' AND output_action IS NULL)),
    CHECK ((kind IN ('output','partial-output') AND output_origin IS NOT NULL)
        OR (kind NOT IN ('output','partial-output') AND output_origin IS NULL))
)""",
    """INSERT INTO workflow_artifacts(rowid,
        artifact_id, run_id, turn_id, attempt_id, kind,
        content_form, manifest_json, workspace_id, input_manifest_sha256, output_snapshot_sha256,
        shared_refs_sha256, record_path, record_sha256, response_kind, response_id,
        workspace_facts_role, workspace_kind, checkout_root, repository_path, input_commit,
        staged_commit, output_workspace_id, output_manifest_sha256, output_commit, output_action,
        output_origin, created_at
    ) SELECT * FROM schema_50_stock""",
    "DROP TABLE schema_50_stock",
    """CREATE INDEX IF NOT EXISTS workflow_artifacts_run_idx ON workflow_artifacts(run_id, created_at)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_input_unique
    ON workflow_artifacts(run_id, attempt_id, input_manifest_sha256) WHERE input_manifest_sha256 IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_output_unique
    ON workflow_artifacts(run_id, attempt_id, output_snapshot_sha256) WHERE output_snapshot_sha256 IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_result_unique
    ON workflow_artifacts(run_id, attempt_id) WHERE kind='result'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_shared_refs_unique
    ON workflow_artifacts(run_id, attempt_id, shared_refs_sha256) WHERE shared_refs_sha256 IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_artifacts_workspace_owner_unique
    ON workflow_artifacts(workspace_id, input_manifest_sha256) WHERE workspace_facts_role='owner'""",
)

_WORKFLOW_CANCELLATIONS = (
    """CREATE TEMP TABLE schema_50_stock AS SELECT rowid AS stock_rowid,
    conclusion_id,
    run_id,
    attempt_id,
    CASE execution_status WHEN 'cancelled' THEN 'interrupted' ELSE execution_status END,
    note,
    reason_code,
    reason_params_json,
    artifact_id,
    actor_role,
    actor_id,
    created_at
FROM workflow_host_conclusions""",
    "DROP TABLE workflow_host_conclusions",
    """CREATE TABLE IF NOT EXISTS workflow_cancellations (
    cancellation_id    TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id       TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    execution_status TEXT NOT NULL CHECK (execution_status IN ('failed','interrupted','awaiting-host','delivered')),
    note             TEXT,
    reason_code      TEXT,
    reason_params_json TEXT,
    artifact_id      TEXT REFERENCES workflow_artifacts(artifact_id) ON DELETE RESTRICT,
    actor_role       TEXT NOT NULL,
    actor_id         TEXT,
    created_at       TEXT NOT NULL,
    CHECK (actor_role IN ('host','lead','console','service','workflow','bridge')),
    CHECK (actor_role='host' OR actor_id IS NOT NULL),
    CHECK ((note IS NOT NULL AND reason_code IS NULL AND reason_params_json IS NULL)
        OR (note IS NULL AND reason_code IS NOT NULL AND reason_params_json IS NOT NULL
            AND json_valid(reason_params_json) AND json_type(reason_params_json)='object'))
)""",
    """INSERT INTO workflow_cancellations(rowid,
        cancellation_id, run_id, attempt_id, execution_status, note,
        reason_code, reason_params_json, artifact_id, actor_role, actor_id,
        created_at
    ) SELECT * FROM schema_50_stock""",
    "DROP TABLE schema_50_stock",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_cancellations_run_idx ON workflow_cancellations(run_id)""",
)

_EXECUTION_NODES = (
    """CREATE TEMP TABLE schema_50_stock AS SELECT rowid AS stock_rowid,
    node_id,
    node_name,
    alias,
    is_local,
    platform,
    arch,
    trust_state,
    relay_route,
    ledger_id,
    created_at,
    updated_at,
    account_scope,
    peer_board_id,
    NULL
FROM execution_nodes""",
    "DROP TABLE execution_nodes",
    """CREATE TABLE execution_nodes (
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
    bridge_id TEXT CHECK ((is_local = 1 AND bridge_id IS NULL) OR is_local = 0),
    CHECK (is_local = 0 OR account_scope = 'shared'),
    CHECK (lower(trim(node_name)) != 'local')
)""",
    """INSERT INTO execution_nodes(rowid,
        node_id, node_name, alias, is_local, platform,
        arch, trust_state, relay_route, ledger_id, created_at,
        updated_at, account_scope, peer_board_id, bridge_id
    ) SELECT * FROM schema_50_stock""",
    "DROP TABLE schema_50_stock",
    """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_display_name_unique ON execution_nodes(COALESCE(alias, node_name)) WHERE trust_state = 'active'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_local_unique ON execution_nodes(is_local) WHERE is_local = 1""",
    """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_relay_route_unique ON execution_nodes(relay_route) WHERE relay_route IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS execution_nodes_peer_board_unique ON execution_nodes(peer_board_id) WHERE peer_board_id IS NOT NULL""",
)


def upgrade(connection: sqlite3.Connection) -> None:
    for statements in (_TASKS, _WORKFLOW_RUNS, _WORKFLOW_ARTIFACTS, _WORKFLOW_CANCELLATIONS, _EXECUTION_NODES):
        for statement in statements:
            connection.execute(statement)
    connection.execute("UPDATE meta SET value='50' WHERE key='schema_version'")
