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
    connection.execute("UPDATE meta SET value='48' WHERE key='schema_version'")
