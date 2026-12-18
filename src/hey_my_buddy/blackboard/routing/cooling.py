"""Cooling derived from committed quota rejections."""
from datetime import datetime, timedelta, timezone

from ..store.db import local_node_id, utc_now


def _time(value):
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _iso(stamp):
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _view(row):
    return {"scope": row["scope"], "groupId": row["group_id"], "groupName": row["name"],
            "provider": row["provider"], "model": row["model"], "coolingUntil": row["cooling_until"],
            "consecutiveRejections": row["consecutive_rejections"]}


_GROUP_STATE = (
    "SELECT DISTINCT 'group' AS scope,g.group_id,g.name,m.provider,NULL AS model,"
    " g.cooling_until,g.consecutive_rejections"
    " FROM model_services m JOIN cooling_groups g ON g.group_id=m.cooling_group_id"
)
_SERVICE_STATE = (
    "SELECT 'service' AS scope,NULL AS group_id,NULL AS name,m.provider,m.model,"
    " c.cooling_until,c.consecutive_rejections"
    " FROM model_services m JOIN model_service_cooling c USING(node_id,harness,provider,model)"
)
_IDENTITY = "node_id,harness,provider,model"


def _matching(connection, harness, provider, model, node_id):
    node_id = local_node_id(connection) if node_id is None else node_id
    sql = " FROM model_services WHERE node_id=? AND harness=? AND provider=?"
    params = (node_id, harness, provider)
    if model is not None:
        sql += " AND model=?"
        params += (model,)
    return sql, params


def _targets(connection, harness, provider, model, node_id):
    matching, params = _matching(connection, harness, provider, model, node_id)
    return (
        f"SELECT cooling_group_id{matching} AND cooling_group_id IS NOT NULL",
        f"SELECT {_IDENTITY}{matching} AND cooling_group_id IS NULL",
        params,
    )


def record_rejection(connection, harness, provider, failure, *, model=None, node_id=None, now=None):
    """Count one rejection per group or standalone service in the result transaction."""
    present = _time(now or utc_now())
    stamp = _iso(present)
    reset = _time(failure.get("resetsAt"))
    groups, services, params = _targets(connection, harness, provider, model, node_id)

    def state(previous_count):
        count = previous_count + 1
        seconds = min(1800 * 2 ** min(count - 1, 6), 86400)
        until = present + timedelta(seconds=seconds)
        if reset is not None and reset > present:
            until = min(until, reset)
        return count, _iso(until), stamp, stamp

    for row in connection.execute(
        f"SELECT group_id,consecutive_rejections FROM cooling_groups WHERE group_id IN ({groups})", params,
    ).fetchall():
        connection.execute(
            "UPDATE cooling_groups SET consecutive_rejections=?,cooling_until=?,last_rejected_at=?,updated_at=?"
            " WHERE group_id=?", (*state(row["consecutive_rejections"]), row["group_id"]),
        )
    for row in connection.execute(
        f"SELECT {_IDENTITY},COALESCE(c.consecutive_rejections,0) FROM ({services})"
        " LEFT JOIN model_service_cooling c USING(node_id,harness,provider,model)", params,
    ).fetchall():
        connection.execute(
            f"INSERT INTO model_service_cooling({_IDENTITY},consecutive_rejections,cooling_until,last_rejected_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node_id,harness,provider,model) DO UPDATE SET"
            " consecutive_rejections=excluded.consecutive_rejections,cooling_until=excluded.cooling_until,"
            " last_rejected_at=excluded.last_rejected_at,updated_at=excluded.updated_at",
            (*row[:4], *state(row[4])),
        )


def clear_on_success(connection, harness, provider, *, started_at, model=None, node_id=None):
    """A success begun after the last rejection ends the matching sequence."""
    groups, services, params = _targets(connection, harness, provider, model, node_id)
    connection.execute(
        "UPDATE cooling_groups SET consecutive_rejections=0,cooling_until=NULL,last_rejected_at=NULL,updated_at=?"
        f" WHERE julianday(?)>julianday(last_rejected_at) AND group_id IN ({groups})",
        (utc_now(), started_at, *params),
    )
    connection.execute(
        "DELETE FROM model_service_cooling"
        f" WHERE julianday(?)>julianday(last_rejected_at) AND ({_IDENTITY}) IN ({services})",
        (started_at, *params),
    )


def providers(connection, harness, *, node_id=None):
    node_id = local_node_id(connection) if node_id is None else node_id
    selection = " WHERE m.node_id=? AND m.harness=?"
    return [_view(row) for row in connection.execute(
        _GROUP_STATE + selection + " AND g.consecutive_rejections>0 UNION ALL "
        + _SERVICE_STATE + selection + " AND m.cooling_group_id IS NULL ORDER BY provider,group_id,model",
        (node_id, harness, node_id, harness),
    )]


def cooling(connection, buddy, *, now=None):
    if buddy is None:
        return None
    node_id = buddy["node_id"] if "node_id" in buddy.keys() else buddy["nodeId"]
    identity = (node_id, buddy["harness"], buddy["provider"], buddy["model"])
    selection = " WHERE (m.node_id,m.harness,m.provider,m.model)=(?,?,?,?)"
    row = connection.execute(
        "SELECT * FROM (" + _GROUP_STATE + selection + " UNION ALL "
        + _SERVICE_STATE + selection + " AND m.cooling_group_id IS NULL)"
        " WHERE julianday(cooling_until)>julianday(?)",
        (*identity, *identity, now or utc_now()),
    ).fetchone()
    if row is None:
        return None
    view = _view(row)
    if view["scope"] == "group":
        del view["model"]
    return view


def clear_cooling(connection, harness=None, provider=None, *, model=None, group_id=None, node_id=None):
    """Clear deadlines while preserving consecutive rejection counts."""
    now = utc_now()
    if group_id is not None:
        changed = connection.execute(
            "UPDATE cooling_groups SET cooling_until=NULL,updated_at=? WHERE group_id=? AND cooling_until IS NOT NULL",
            (now, group_id),
        )
        return {"groupId": group_id, "cleared": changed.rowcount > 0}
    groups, services, params = _targets(connection, harness, provider, model, node_id)
    groups_changed = connection.execute(
        "UPDATE cooling_groups SET cooling_until=NULL,updated_at=?"
        f" WHERE group_id IN ({groups}) AND cooling_until IS NOT NULL", (now, *params),
    ).rowcount
    services_changed = connection.execute(
        "UPDATE model_service_cooling SET cooling_until=NULL,updated_at=?"
        f" WHERE ({_IDENTITY}) IN ({services}) AND cooling_until IS NOT NULL", (now, *params),
    ).rowcount
    return {"harness": harness, "provider": provider, "cleared": groups_changed + services_changed > 0,
            **({"model": model} if model is not None else {}),
            **({"nodeId": node_id} if node_id is not None else {})}
