"""Quota-group cooling derived from committed quota rejections."""
from datetime import datetime, timedelta, timezone

from ..store.db import local_node_id, utc_now


def _time(value):
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _iso(stamp):
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _view(row):
    return {"groupId": row["group_id"], "groupName": row["name"], "provider": row["provider"],
            "coolingUntil": row["cooling_until"], "consecutiveRejections": row["consecutive_rejections"]}


_GROUPS = (
    "SELECT DISTINCT q.group_id,q.name,m.provider,q.cooling_until,q.consecutive_rejections"
    " FROM model_services m JOIN quota_groups q ON q.group_id=m.quota_group_id"
)


def _services(connection, harness, provider, model, node_id):
    node_id = local_node_id(connection) if node_id is None else node_id
    sql = "SELECT DISTINCT quota_group_id FROM model_services WHERE node_id=? AND harness=? AND provider=?"
    params = (node_id, harness, provider)
    if model is not None:
        sql += " AND model=?"
        params += (model,)
    return sql, params


def record_rejection(connection, harness, provider, failure, *, model=None, node_id=None, now=None):
    """Count one rejection per matching quota group inside the result transaction."""
    present = _time(now or utc_now())
    reset = _time(failure.get("resetsAt"))
    services, params = _services(connection, harness, provider, model, node_id)
    rows = connection.execute(
        f"SELECT group_id,consecutive_rejections FROM quota_groups WHERE group_id IN ({services})", params,
    ).fetchall()
    for row in rows:
        count = row["consecutive_rejections"] + 1
        seconds = min(1800 * 2 ** min(count - 1, 6), 86400)
        until = present + timedelta(seconds=seconds)
        if reset is not None and reset > present:
            until = min(until, reset)
        connection.execute(
            "UPDATE quota_groups SET consecutive_rejections=?,cooling_until=?,last_rejected_at=?,updated_at=?"
            " WHERE group_id=?", (count, _iso(until), _iso(present), _iso(present), row["group_id"]),
        )


def clear_on_success(connection, harness, provider, *, started_at, model=None, node_id=None):
    """A success begun after the last rejection ends its group's rejection sequence."""
    services, params = _services(connection, harness, provider, model, node_id)
    connection.execute(
        "UPDATE quota_groups SET consecutive_rejections=0,cooling_until=NULL,last_rejected_at=NULL,updated_at=?"
        f" WHERE julianday(?)>julianday(last_rejected_at) AND group_id IN ({services})",
        (utc_now(), started_at, *params),
    )


def providers(connection, harness, *, node_id=None):
    node_id = local_node_id(connection) if node_id is None else node_id
    return [_view(row) for row in connection.execute(
        _GROUPS + " WHERE m.node_id=? AND m.harness=? AND q.consecutive_rejections>0"
        " ORDER BY m.provider,q.group_id", (node_id, harness),
    )]


def cooling(connection, buddy, *, now=None):
    if buddy is None:
        return None
    node_id = buddy["node_id"] if "node_id" in buddy.keys() else buddy["nodeId"]
    row = connection.execute(
        _GROUPS + " WHERE (m.node_id,m.harness,m.provider,m.model)=(?,?,?,?) AND julianday(q.cooling_until)>julianday(?)",
        (node_id, buddy["harness"], buddy["provider"], buddy["model"], now or utc_now()),
    ).fetchone()
    return _view(row) if row is not None else None


def redetect(connection, harness=None, provider=None, *, group_id=None, node_id=None):
    """Clear the deadline while preserving the consecutive rejection count."""
    if group_id is not None:
        changed = connection.execute(
            "UPDATE quota_groups SET cooling_until=NULL,updated_at=? WHERE group_id=? AND cooling_until IS NOT NULL",
            (utc_now(), group_id),
        )
        return {"groupId": group_id, "cleared": changed.rowcount > 0}
    services, params = _services(connection, harness, provider, None, node_id)
    changed = connection.execute(
        f"UPDATE quota_groups SET cooling_until=NULL,updated_at=?"
        f" WHERE group_id IN ({services}) AND cooling_until IS NOT NULL", (utc_now(), *params),
    )
    return {"harness": harness, "provider": provider, "cleared": changed.rowcount > 0,
            **({"nodeId": node_id} if node_id is not None else {})}
