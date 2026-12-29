"""Schema 53 records managed remote workspaces and retires historical remote folders."""
from __future__ import annotations

import sqlite3

_TABLES = (
    """CREATE TABLE projects (
    project_id TEXT PRIMARY KEY,
    kind       TEXT NOT NULL CHECK (kind IN ('git','folder')),
    path       TEXT,
    CHECK (kind = 'folder' OR path IS NOT NULL)
);""",
    """CREATE TABLE workflow_runs (
    target_node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    run_id                  TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE RESTRICT,
    macro_task_id            TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    standalone_project_id    TEXT REFERENCES projects(project_id) ON DELETE RESTRICT,
    project_kind             TEXT NOT NULL CHECK (project_kind IN ('git','folder')),
    checkout                 TEXT NOT NULL CHECK (checkout IN ('existing','worktree','none','scratch','macro')),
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
        OR (checkout IN ('scratch','macro') AND workspace_manifest_sha256 IS NULL
            AND (checkout='scratch' OR macro_task_id IS NOT NULL)
            AND ((state IN ('accepted','cancelled')) = (workspace_id IS NULL)))
        OR (checkout IN ('existing','worktree') AND project_kind='git' AND
            ((state IN ('accepted','cancelled') AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
            OR (state NOT IN ('accepted','cancelled') AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL))))
);""",
    """CREATE TABLE workflow_turns (
    turn_id             TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    attempt_id          TEXT REFERENCES attempts(attempt_id) ON DELETE RESTRICT,
    generation          INTEGER,
    turn_index          INTEGER NOT NULL,
    resume_mode         TEXT NOT NULL
        CHECK (resume_mode IN ('initial','reconstructed-new-session','native-session')),
    previous_session_id TEXT,
    input_json          TEXT NOT NULL,
    workspace_id        TEXT,
    workspace_manifest_sha256 TEXT,
    response_kind       TEXT,
    response_id         TEXT,
    -- Frozen access for this turn, independent of later run intent changes.
    access              TEXT NOT NULL CHECK (access IN ('read','write','full')),
    -- Only an explicit full turn carries the Host's one-line note.
    access_note         TEXT,
    expected_seconds    INTEGER NOT NULL CHECK (expected_seconds > 0),
    state               TEXT NOT NULL CHECK (state IN ('prepared','running','returned','failed','interrupted','rejected')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    CHECK ((response_kind IS NULL) = (response_id IS NULL)),
    CHECK (response_kind IS NULL OR response_kind='continue'),
    CHECK ((access='full') = (access_note IS NOT NULL)),
    CHECK ((json_extract(input_json,'$.version') IS 5
            AND json_extract(input_json,'$.executionWorkspace.kind') IS 'none'
            AND workspace_id IS NULL AND workspace_manifest_sha256 IS NULL)
        OR (json_type(input_json,'$.version') IS 'integer'
            AND json_extract(input_json,'$.version') IS 6
            AND COALESCE(json_extract(input_json,'$.executionWorkspace.kind') IN ('scratch','macro'), 0)
            AND workspace_id IS NOT NULL
            AND json_extract(input_json,'$.executionWorkspace.workspaceId') IS workspace_id
            AND workspace_manifest_sha256 IS NULL)
        OR (json_type(input_json,'$.version') IS 'integer'
            AND json_extract(input_json,'$.version') BETWEEN 1 AND 4
            AND workspace_id IS NOT NULL AND workspace_manifest_sha256 IS NOT NULL)),
    UNIQUE(run_id, turn_index)
);""",
    """CREATE TABLE workspace_reservations (
    reservation_id  TEXT PRIMARY KEY,
    workspace_id    TEXT NOT NULL,
    checkout_root   TEXT,
    access          TEXT NOT NULL CHECK (access IN ('read','write')),
    holder_task_id  TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    manifest_sha256 TEXT,
    state           TEXT NOT NULL CHECK (state IN ('held','released')),
    created_at      TEXT NOT NULL,
    released_at     TEXT,
    CHECK ((checkout_root IS NULL) = (manifest_sha256 IS NULL))
);""",
)

_INDEXES = (
    """CREATE INDEX workflow_runs_state_idx ON workflow_runs(state, updated_at);""",
    """CREATE INDEX workflow_runs_macro_task_idx ON workflow_runs(macro_task_id, activity_seq DESC, run_id DESC);""",
    """CREATE INDEX workflow_runs_activity_idx ON workflow_runs(activity_seq);""",
    """CREATE UNIQUE INDEX workflow_runs_creation_key_unique ON workflow_runs(creation_key) WHERE creation_key IS NOT NULL;""",
    """CREATE INDEX IF NOT EXISTS workflow_turns_attempt_idx ON workflow_turns(attempt_id);""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workspace_reservations_writer_unique
    ON workspace_reservations(COALESCE(checkout_root, workspace_id)) WHERE state='held' AND access='write';""",
    """CREATE INDEX IF NOT EXISTS workspace_reservations_workspace_idx ON workspace_reservations(workspace_id, state);""",
    """CREATE INDEX IF NOT EXISTS workspace_reservations_checkout_idx ON workspace_reservations(checkout_root, state);""",
    """CREATE INDEX IF NOT EXISTS workspace_reservations_holder_idx ON workspace_reservations(holder_task_id, state);""",
)

_MANAGED = (
    """CREATE TABLE IF NOT EXISTS remote_managed_workspaces (
    workspace_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL REFERENCES execution_nodes(node_id) ON DELETE RESTRICT,
    run_id TEXT REFERENCES workflow_runs(run_id) ON DELETE RESTRICT,
    macro_task_id TEXT REFERENCES macro_tasks(macro_task_id) ON DELETE RESTRICT,
    state TEXT NOT NULL CHECK (state IN ('active','clearing','cleaned')),
    node_ledger_id TEXT,
    created_at TEXT NOT NULL,
    cleared_at TEXT,
    CHECK ((run_id IS NULL) <> (macro_task_id IS NULL)),
    CHECK ((state = 'cleaned') = (cleared_at IS NOT NULL))
);""",
    """CREATE UNIQUE INDEX IF NOT EXISTS remote_managed_workspaces_run_unique
    ON remote_managed_workspaces(node_id, run_id)
    WHERE run_id IS NOT NULL AND state IN ('active','clearing');""",
    """CREATE UNIQUE INDEX IF NOT EXISTS remote_managed_workspaces_macro_unique
    ON remote_managed_workspaces(node_id, macro_task_id)
    WHERE macro_task_id IS NOT NULL AND state IN ('active','clearing');""",
)


class RemoteNoneRuns(ValueError):
    def __init__(self, run_ids):
        self.run_ids = run_ids
        super().__init__("Finish historical remote none runs before upgrading: " + ", ".join(run_ids))


def nonterminal_remote_none_runs(connection: sqlite3.Connection) -> list[str]:
    """Refuse to convert remote none work that can still be continued."""
    version = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    terminal = "concluded" if version is not None and int(version[0]) < 50 else "cancelled"
    runs = connection.execute(
        "SELECT run_id FROM workflow_runs WHERE checkout='none'"
        " AND target_node_id != (SELECT node_id FROM execution_nodes WHERE is_local=1)"
        " AND state NOT IN ('accepted',?) ORDER BY run_id", (terminal,),
    ).fetchall()
    return [row[0] for row in runs]


def upgrade(connection: sqlite3.Connection) -> None:
    """Keep frozen rows byte-for-byte while changing the owning schema."""
    if runs := nonterminal_remote_none_runs(connection):
        raise RemoteNoneRuns(runs)
    for table, ddl in zip(("projects", "workflow_runs", "workflow_turns", "workspace_reservations"), _TABLES, strict=True):
        connection.execute(f"CREATE TEMP TABLE schema53_stock AS SELECT rowid AS source_rowid,* FROM {table}")
        connection.execute(f"DROP TABLE {table}")
        connection.execute(ddl)
        columns = ",".join(row[1] for row in connection.execute(f"PRAGMA table_info({table})"))
        connection.execute(f"INSERT INTO {table}(rowid,{columns}) SELECT * FROM schema53_stock ORDER BY source_rowid")
        connection.execute("DROP TABLE schema53_stock")
    for ddl in (*_INDEXES, *_MANAGED):
        connection.execute(ddl)
    connection.execute(
        "UPDATE projects SET path=NULL WHERE kind='folder'"
        " AND EXISTS (SELECT 1 FROM workflow_runs r JOIN execution_nodes n ON n.node_id=r.target_node_id"
        " WHERE r.standalone_project_id=projects.project_id AND n.is_local=0 AND r.checkout='none')"
        " AND NOT EXISTS (SELECT 1 FROM workflow_runs r JOIN execution_nodes n ON n.node_id=r.target_node_id"
        " WHERE r.standalone_project_id=projects.project_id AND (n.is_local=1 OR r.checkout!='none'))"
        " AND NOT EXISTS (SELECT 1 FROM macro_tasks m WHERE m.project_id=projects.project_id)"
    )
    connection.execute("UPDATE meta SET value='53' WHERE key='schema_version'")
