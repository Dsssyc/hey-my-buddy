"""Purge revoked node live state and scope display-name uniqueness to active nodes."""
import sqlite3


_DISPLAY_NAME_INDEX = (
    "CREATE UNIQUE INDEX execution_nodes_display_name_unique"
    " ON execution_nodes(COALESCE(alias, node_name)) WHERE trust_state = 'active'"
)

_DELETE_TRIGGER = """CREATE TRIGGER model_correspondences_delete_latest_only BEFORE DELETE ON model_correspondences
WHEN NOT EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid<OLD.rowid)
    OR EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid>OLD.rowid)
BEGIN SELECT RAISE(ABORT, 'model correspondences only delete the latest change of a service'); END"""

_REFERENCES = (
    "SELECT 1 FROM attempts WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM workflow_runs WHERE target_node_id=? LIMIT 1",
    "SELECT 1 FROM router_dispatches WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM buddies WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM model_services WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM model_correspondences WHERE node_id=? LIMIT 1",
)


def _marks(values):
    return ",".join("?" for _ in values)


def _purge_node(connection: sqlite3.Connection, node_id: str) -> None:
    buddy_ids = tuple(row[0] for row in connection.execute(
        "SELECT buddy_id FROM buddies WHERE node_id=?", (node_id,)
    ))
    if buddy_ids:
        marks = _marks(buddy_ids)
        connection.execute(
            f"UPDATE router_settings SET profile_buddy_id=NULL WHERE profile_buddy_id IN ({marks})",
            buddy_ids,
        )
        connection.execute(
            f"UPDATE router_settings SET maintenance_buddy_id=NULL WHERE maintenance_buddy_id IN ({marks})",
            buddy_ids,
        )
        removed = connection.execute(
            f"DELETE FROM router_buddies WHERE buddy_id IN ({marks})", buddy_ids
        ).rowcount
        if removed:
            remaining = [row[0] for row in connection.execute(
                "SELECT buddy_id FROM router_buddies ORDER BY position"
            )]
            connection.execute("DELETE FROM router_buddies")
            connection.executemany(
                "INSERT INTO router_buddies(position,buddy_id) VALUES(?,?)", enumerate(remaining)
            )
        connection.execute(
            f"DELETE FROM evaluation_preferences WHERE buddy_id IN ({marks})", buddy_ids
        )
    connection.execute("DELETE FROM harness_health WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM harness_account_reads WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM catalog_current WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM buddy_infrastructure_failures WHERE node_id=?", (node_id,))
    connection.execute(
        "DELETE FROM buddies WHERE node_id=? AND buddy_id NOT IN ("
        " SELECT buddy_id FROM profile_runs UNION SELECT buddy_id FROM maintenance_runs)",
        (node_id,),
    )
    connection.execute(
        "UPDATE buddies SET enabled=0, alias=NULL WHERE node_id=?", (node_id,)
    )
    groups = tuple(row[0] for row in connection.execute(
        "SELECT DISTINCT concurrency_group_id FROM model_services WHERE node_id=?", (node_id,)
    ))
    connection.execute(
        "DELETE FROM model_services WHERE node_id=? AND NOT EXISTS ("
        " SELECT 1 FROM buddies b WHERE b.node_id=model_services.node_id"
        " AND b.harness=model_services.harness AND b.provider=model_services.provider"
        " AND b.model=model_services.model)",
        (node_id,),
    )
    connection.execute(
        "DELETE FROM model_service_cooling WHERE node_id=? AND NOT EXISTS ("
        " SELECT 1 FROM model_services ms WHERE ms.node_id=model_service_cooling.node_id"
        " AND ms.harness=model_service_cooling.harness AND ms.provider=model_service_cooling.provider"
        " AND ms.model=model_service_cooling.model)",
        (node_id,),
    )
    connection.execute(
        "UPDATE model_services SET cooling_group_id=NULL WHERE node_id=?", (node_id,)
    )
    connection.execute(
        "DELETE FROM model_correspondences WHERE node_id=? AND NOT EXISTS ("
        " SELECT 1 FROM model_services ms WHERE ms.node_id=model_correspondences.node_id"
        " AND ms.harness=model_correspondences.harness AND ms.provider=model_correspondences.provider"
        " AND ms.model=model_correspondences.model)",
        (node_id,),
    )
    for group_id in groups:
        connection.execute(
            "DELETE FROM concurrency_groups WHERE group_id=?"
            " AND NOT EXISTS (SELECT 1 FROM model_services WHERE concurrency_group_id=?)",
            (group_id, group_id),
        )
    connection.execute(
        "UPDATE execution_nodes SET alias=NULL, relay_route=NULL, peer_board_id=NULL"
        " WHERE node_id=? AND trust_state='revoked'",
        (node_id,),
    )
    if all(connection.execute(query, (node_id,)).fetchone() is None for query in _REFERENCES):
        connection.execute("DELETE FROM execution_nodes WHERE node_id=?", (node_id,))


def upgrade(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX execution_nodes_display_name_unique")
    connection.execute("DROP TRIGGER model_correspondences_delete_latest_only")
    revoked = [row[0] for row in connection.execute(
        "SELECT node_id FROM execution_nodes WHERE trust_state='revoked' ORDER BY rowid"
    )]
    for node_id in revoked:
        _purge_node(connection, node_id)
    connection.execute(_DISPLAY_NAME_INDEX)
    connection.execute(_DELETE_TRIGGER)
    connection.execute("UPDATE meta SET value='49' WHERE key='schema_version'")
