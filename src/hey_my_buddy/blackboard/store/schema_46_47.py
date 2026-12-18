"""Separate concurrency membership from quota-rejection cooling."""
import sqlite3


CONCURRENCY_GROUPS_DDL = """
CREATE TABLE concurrency_groups (
    group_id TEXT PRIMARY KEY CHECK (length(trim(group_id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    default_key TEXT UNIQUE,
    concurrency_limit INTEGER CHECK (concurrency_limit >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

COOLING_GROUPS_DDL = """
CREATE TABLE cooling_groups (
    group_id TEXT PRIMARY KEY CHECK (length(trim(group_id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    consecutive_rejections INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_rejections >= 0),
    cooling_until TEXT,
    last_rejected_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((consecutive_rejections = 0 AND cooling_until IS NULL AND last_rejected_at IS NULL)
        OR (consecutive_rejections > 0 AND last_rejected_at IS NOT NULL))
);
"""

MODEL_SERVICES_DDL = """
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
    concurrency_group_id TEXT NOT NULL REFERENCES concurrency_groups(group_id) ON DELETE RESTRICT,
    cooling_group_id TEXT REFERENCES cooling_groups(group_id) ON DELETE SET NULL,
    source_sequence INTEGER,
    CHECK ((unavailable_code IS NULL) = (unavailable_params_json IS NULL)),
    PRIMARY KEY (node_id, harness, provider, model)
);
"""

MODEL_SERVICE_COOLING_DDL = """
CREATE TABLE model_service_cooling (
    node_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    consecutive_rejections INTEGER NOT NULL CHECK (consecutive_rejections > 0),
    cooling_until TEXT,
    last_rejected_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (node_id, harness, provider, model),
    FOREIGN KEY (node_id, harness, provider, model)
        REFERENCES model_services(node_id, harness, provider, model) ON DELETE CASCADE
);
"""

def upgrade(connection: sqlite3.Connection) -> None:
    connection.execute(CONCURRENCY_GROUPS_DDL)
    connection.execute(
        "INSERT INTO concurrency_groups"
        " (rowid,group_id,name,default_key,concurrency_limit,created_at,updated_at)"
        " SELECT rowid,group_id,name,default_key,concurrency_limit,created_at,updated_at FROM quota_groups"
    )
    connection.execute(COOLING_GROUPS_DDL)
    # Drop and recreate under the original name so dependent foreign keys
    # keep their targets. The installer disables enforcement for the rebuild.
    connection.execute("CREATE TEMP TABLE old_model_services AS SELECT rowid AS old_rowid,* FROM model_services")
    connection.execute("DROP TABLE model_services")
    connection.execute(MODEL_SERVICES_DDL)
    columns = (
        "node_id,harness,provider,model,description,context_window,input_modalities_json,"
        "unavailable_code,unavailable_params_json,unavailable_content,pending_since,confirmed_absent_at,source_sequence"
    )
    connection.execute(
        f"INSERT INTO model_services(rowid,{columns},concurrency_group_id)"
        f" SELECT old_rowid,{columns},quota_group_id FROM old_model_services"
    )
    connection.execute("DROP TABLE old_model_services")
    connection.execute(MODEL_SERVICE_COOLING_DDL)
    connection.execute(
        "INSERT INTO model_service_cooling"
        " (node_id,harness,provider,model,consecutive_rejections,cooling_until,last_rejected_at,updated_at)"
        " SELECT m.node_id,m.harness,m.provider,m.model,q.consecutive_rejections,"
        " q.cooling_until,q.last_rejected_at,q.updated_at"
        " FROM model_services m JOIN quota_groups q ON q.group_id=m.concurrency_group_id"
        " WHERE q.consecutive_rejections>0"
    )
    connection.execute("DROP TABLE quota_groups")
    connection.execute("CREATE INDEX model_services_concurrency_group_idx ON model_services(concurrency_group_id);")
    connection.execute(
        "CREATE INDEX model_services_cooling_group_idx ON model_services(cooling_group_id)"
        " WHERE cooling_group_id IS NOT NULL;"
    )
    connection.execute("UPDATE meta SET value='47' WHERE key='schema_version'")
