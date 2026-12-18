"""Routing facts from cumulative statistics and current admission load."""
from __future__ import annotations

from collections import Counter, defaultdict
import heapq

from ..service.harness_health import for_provider
from ..store.db import local_node_id
from ..evaluation.models import current_model, model_view
from .statistics import (
    COUNTS, KIND, METRICS, approximate_median, key as _key, time as _time,
)


def _empty_statistics():
    return {**dict.fromkeys(COUNTS, 0), "buckets": {metric: Counter() for metric in METRICS}}


def _statistics_fact(stats):
    samples = stats["samples"]
    bins = stats["buckets"]
    return {"samples": samples, "successes": stats["successes"], "failures": stats["failures"],
            "firstPasses": stats["first_passes"], "reworkRounds": stats["rework_rounds"],
            "defects": stats["defects"],
            "firstPassRate": stats["first_passes"] / samples if samples else None,
            "failureRate": stats["failures"] / samples if samples else None,
            "medianDeliverySeconds": approximate_median(bins["delivery_seconds"]),
            "usage": {"samples": sum(bins["input_tokens"].values()),
                      "medianInputTokens": approximate_median(bins["input_tokens"]),
                      "medianCachedInputTokens": approximate_median(bins["cached_input_tokens"]),
                      "medianOutputTokens": approximate_median(bins["output_tokens"])}}


def _stored_statistics(connection, table, kinds, *, cells=False):
    statistics = defaultdict(_empty_statistics)
    if not kinds:
        return statistics
    fields = (*KIND, "domain_node_id", "task_type") if cells else KIND
    where = " WHERE (harness,model_id,effort) IN (" + ",".join("(?,?,?)" for _ in kinds) + ")"
    values = tuple(value for kind in kinds for value in kind)
    for row in connection.execute("SELECT * FROM " + table + where, values):
        stats = statistics[_key(row, fields)]
        for field in COUNTS:
            stats[field] = row[field]
    for row in connection.execute("SELECT * FROM " + table + "_buckets" + where, values):
        statistics[_key(row, fields)]["buckets"][row["metric"]][(row["sign"], row["bucket"])] = row["count"]
    return statistics


def _infrastructure(connection, buddies):
    failures = {}
    for buddy in buddies:
        identity = buddy["buddy_id"]
        if identity in failures:
            continue
        row = connection.execute(
            "SELECT count,last_at FROM buddy_infrastructure_failures"
            " WHERE buddy_id=?", (identity,)).fetchone()
        failures[identity] = {"count": row["count"], "lastAt": row["last_at"]} if row else {"count": 0, "lastAt": None}
    return failures


def _domain_lineage(node_id, nodes):
    node = nodes[node_id]
    current = node["merged_into_id"] or node_id
    lineage = []
    while current is not None:
        lineage.append(current)
        current = nodes[current]["parent_id"]
    return lineage


def _add_statistics(target, source):
    for field in COUNTS:
        target[field] += source[field]
    for metric in METRICS:
        target["buckets"][metric].update(source["buckets"][metric])


def _kind(connection, buddy):
    # Candidates are sqlite3.Row objects; frozen evidence may be an ordinary dict.
    model_id = (buddy["model_id"] if "model_id" in buddy.keys() else
                buddy["modelId"] if "modelId" in buddy.keys() else None)
    if model_id is None:
        model_id = current_model(connection, buddy["harness"], buddy["provider"], buddy["model"], node_id=buddy["node_id"])
    return buddy["harness"], model_id, buddy["effort"]


def kind_domain_statistics(connection, buddy_kinds) -> dict:
    """Three levels per real kind; infrastructure stays split by provider.

    The enclosing kind plus each provider identifies a full buddy. Maintenance
    has no selected provider and must not invent one to read these facts.
    """
    kinds = {_kind(connection, buddy) for buddy in buddy_kinds}
    overall = _stored_statistics(connection, "kind_statistics", kinds)
    cells = _stored_statistics(connection, "kind_cell_statistics", kinds, cells=True)
    infrastructure = defaultdict(list)
    for row in connection.execute("SELECT * FROM buddy_infrastructure_failures ORDER BY harness,model,effort,provider"):
        kind = (row["harness"], current_model(connection, row["harness"], row["provider"], row["model"], node_id=row["node_id"]), row["effort"])
        if kind in kinds:
            infrastructure[kind].append({"nodeId": row["node_id"], "provider": row["provider"], "count": row["count"], "lastAt": row["last_at"]})
    nodes = {row["node_id"]: row for row in connection.execute(
        "SELECT node_id,parent_id,merged_into_id FROM domain_nodes")}
    by_domain = defaultdict(lambda: defaultdict(_empty_statistics))
    by_type = defaultdict(lambda: defaultdict(lambda: defaultdict(_empty_statistics)))
    for (*kind, node_id, task_type), stats in cells.items():
        for ancestor in _domain_lineage(node_id, nodes):
            _add_statistics(by_domain[tuple(kind)][ancestor], stats)
            _add_statistics(by_type[tuple(kind)][ancestor][task_type], stats)
    return {
        kind: {
            "overall": _statistics_fact(overall[kind]),
            "byDomain": {node_id: _statistics_fact(stats) for node_id, stats in by_domain[kind].items()},
            "byDomainTaskType": {
                node_id: {task_type: _statistics_fact(stats) for task_type, stats in types.items()}
                for node_id, types in by_type[kind].items()},
            "infrastructureFailures": infrastructure[kind],
        } for kind in kinds
    }


def domain_statistics(connection, buddies) -> dict:
    """Project each kind's facts onto the requested full buddy identities."""
    kinds = kind_domain_statistics(connection, buddies)
    infrastructure = _infrastructure(connection, buddies)
    return {buddy["buddy_id"]: {**kinds[_kind(connection, buddy)],
                              "infrastructureFailures": infrastructure[buddy["buddy_id"]]}
            for buddy in buddies}


def _loads(store, connection, services, *, now):
    groups = {
        tuple(row[:4]): row["concurrency_group_id"]
        for row in connection.execute("SELECT node_id,harness,provider,model,concurrency_group_id FROM model_services")
    }
    remaining = defaultdict(list)
    for row in connection.execute(
        "SELECT m.concurrency_group_id,a.started_at,a.created_at,"
        " COALESCE(w.expected_seconds,json_extract(t.spec_json,'$.expectedSeconds')) AS duration"
        " FROM (SELECT * FROM attempts WHERE " + store.UNRESOLVED_SQL + ") a"
        " JOIN model_services m ON (m.node_id,m.harness,m.provider,m.model)="
        "(a.node_id,a.model_harness,a.model_provider,a.model_model)"
        " JOIN tasks t ON t.task_id=a.task_id"
        " LEFT JOIN workflow_turns w ON w.attempt_id=a.attempt_id WHERE a.model_model IS NOT NULL"
    ):
        elapsed = (_time(now) - _time(row["started_at"] or row["created_at"])).total_seconds()
        remaining[row["concurrency_group_id"]].append(row["duration"] - elapsed if row["duration"] is not None else None)
    queued = defaultdict(list)
    for row in connection.execute(
        "SELECT COALESCE(r.target_node_id,d.node_id,?) AS node_id,t.adapter AS harness," + store._QUEUED_MODEL_SERVICE_PROVIDER + " AS provider,"
        + store._QUEUED_MODEL_SERVICE_MODEL + " AS model,"
        " COALESCE(d.harness,json_extract(t.spec_json,'$.decision.document.buddy.harness')) AS router_harness,"
        " COALESCE(d.provider,json_extract(t.spec_json,'$.decision.document.buddy.provider')) AS router_provider,"
        " COALESCE(d.model,json_extract(t.spec_json,'$.decision.document.buddy.model')) AS router_model,"
        " json_extract(t.spec_json,'$.expectedSeconds') AS duration"
        " FROM tasks t LEFT JOIN workflow_runs r ON r.run_id=t.task_id"
        " LEFT JOIN router_dispatches d ON d.task_id=t.task_id WHERE t.state='queued'"
        " ORDER BY t.created_at,t.task_id", (local_node_id(connection),),
    ):
        service = ((row["node_id"], row["router_harness"], row["router_provider"], row["router_model"])
                   if row["router_harness"] else (row["node_id"], row["harness"], row["provider"], row["model"]))
        group_id = groups.get(service)
        if group_id is not None:
            queued[group_id].append(row["duration"])
    loads = {}
    group_loads = {}
    for capacity in store.model_capacity_rows(connection, services):
        service = _key(capacity, ("nodeId", "harness", "provider", "model"))
        group_id = capacity["concurrencyGroupId"]
        if group_id in group_loads:
            loads[service] = group_loads[group_id]
            continue
        running = remaining[group_id]
        pending = queued[group_id]
        limit = capacity["limit"]
        overdue = sum(seconds is not None and seconds <= 0 for seconds in running)
        unknown = None in running or None in pending
        slots = [max(0, seconds) if seconds is not None else 0 for seconds in running]
        slots.extend([0] * min(len(pending) + 1, max(0, limit - len(slots))))
        heapq.heapify(slots)
        # A limit lowered below occupancy requires those excess attempts to
        # finish before any slot can admit another task.
        for _ in range(max(0, len(slots) - limit)):
            heapq.heappop(slots)
        for duration in pending:
            heapq.heapreplace(slots, slots[0] + (duration if duration is not None else 0))
        group_loads[group_id] = loads[service] = {
            "active": capacity["active"], "limit": limit, "queued": len(pending),
            "wait": {"seconds": slots[0], "atLeast": overdue > 0 or unknown, "overdue": overdue},
        }
    return loads


def candidate_facts(store, connection, buddies, *, now: str) -> dict:
    """The aggregate packet frozen for a Router, with explicit no-data rates."""
    from .profile_data import profile_view
    statistics = domain_statistics(connection, buddies)
    summaries = {_key(row, KIND): row["text"] for row in connection.execute(
        "SELECT harness,model_id,effort,text FROM kind_summaries")}
    loads = _loads(store, connection, {_key(buddy, ("node_id", "harness", "provider", "model")) for buddy in buddies}, now=now)
    return {
        buddy["buddy_id"]: {
            "billing": for_provider(connection, buddy["harness"], buddy["provider"], node_id=buddy["node_id"]),
            "load": loads[_key(buddy, ("node_id", "harness", "provider", "model"))],
            "statistics": {key: value for key, value in statistics[buddy["buddy_id"]].items()
                           if key != "infrastructureFailures"},
            "infrastructureFailures": statistics[buddy["buddy_id"]]["infrastructureFailures"],
            "summary": summaries.get(_kind(connection, buddy)),
            "modelId": _kind(connection, buddy)[1],
            "modelProfile": profile_view(connection, _kind(connection, buddy)[1]),
            "modelDisplayName": model_view(connection, _kind(connection, buddy)[1])["displayName"],
            "modelNames": model_view(connection, _kind(connection, buddy)[1])["names"],
        } for buddy in buddies
    }
