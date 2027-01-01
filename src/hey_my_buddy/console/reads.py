"""The console's periodic read projection.

The old periodic snapshot re-derived the latest hundred fully decorated task rows
and the full evaluation/routing/harness projection every poll. This
module builds the projection the console actually polls:

* the evaluation core (``EvaluationStore.console_core``) — configuration,
  routed buddies with provider cooling, policy and model-service capacity;
* harness health and routing health, as before;
* ``tasks`` reduced to ``pendingCount`` — the full-board count of micro task
  roots awaiting their Host, with the exact dedup semantics the top bar used;
* maintenance runs, pending work, the domain tree and cumulative kind facts.

The projection also reports the earliest time at which one of its fields can
flip (provider cooling and router skip windows), so a read cache can serve it
unchanged without freezing state that must expire.
"""
from __future__ import annotations

import json
import math
import time as _time
from urllib.parse import urlsplit

from ..blackboard.routing.evidence import kind_domain_statistics
from ..blackboard.routing.maintenance_data import pending_count
from ..protocol.reasons import reason_from_json
from ..protocol.c4_relay import cached_c4_status


_UUID_PATTERN = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def _selected_path(peer: dict) -> dict | None:
    """Extract the active transport path from real c4 0.9.0-rc.8+ /_peers connection telemetry."""
    connections = peer.get("connections")
    if not isinstance(connections, list):
        return None
    candidates = []
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        paths = connection.get("paths")
        if not isinstance(paths, list):
            continue
        lane = connection.get("lane")
        stats = connection.get("stats") if isinstance(connection.get("stats"), dict) else {}
        for path in paths:
            if isinstance(path, dict) and path.get("selected") is True:
                candidates.append((lane, path, stats))
    if not candidates:
        return None

    def number(raw: dict, name: str):
        value = raw.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value >= 0 and (isinstance(value, int) or math.isfinite(value)):
                return value
        return None

    def priority(item: tuple[str | None, dict, dict]):
        lane, raw, _ = item
        kind = raw.get("kind") or ""
        rtt = number(raw, "rtt_ms")
        return (
            0 if lane == "data" else 1,
            0 if isinstance(kind, str) and kind.startswith("direct") else 1,
            rtt if rtt is not None else float("inf"),
        )

    _, best_path, best_stats = min(candidates, key=priority)
    raw_kind = best_path.get("kind")
    return {
        "kind": raw_kind.strip() if isinstance(raw_kind, str) and raw_kind.strip() else None,
        "rttMs": number(best_path, "rtt_ms"),
        "sentBytes": number(best_stats, "udp_tx_bytes"),
        "receivedBytes": number(best_stats, "udp_rx_bytes"),
    }


def _live_peers(status: dict) -> list[dict]:
    import re
    peers = []
    for peer in status.get("peers") or []:
        if not isinstance(peer, dict):
            continue
        relay_id = peer.get("relay_id") or peer.get("relayId")
        node_id = None
        if isinstance(relay_id, str) and relay_id.startswith("hmb-node-"):
            candidate = relay_id.removeprefix("hmb-node-")
            if re.fullmatch(_UUID_PATTERN, candidate):
                node_id = candidate
        route_count = peer.get("route_count", peer.get("routeCount", 0))
        peers.append({
            "relayId": relay_id,
            "nodeId": node_id,
            "status": peer.get("status"),
            "routeCount": route_count if isinstance(route_count, int) and not isinstance(route_count, bool) else 0,
            "selectedPath": _selected_path(peer),
        })
    return peers


def bridge_views(statuses: list[dict]) -> list[dict]:
    views = []
    for status in statuses:
        bridge = None
        if status.get('bridgeUrl'):
            try:
                url = urlsplit(status['bridgeUrl'])
                if url.scheme in {'http', 'https'} and url.hostname:
                    bridge = f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}"
            except ValueError:
                pass
        views.append({'bridgeId': status['bridgeId'], 'label': status.get('label'),
                      'configured': status['configured'], 'state': status['state'], 'bridgeUrl': bridge,
                      'relayId': status['relayId'], 'seedUrl': status.get('seedUrl'),
                      'peers': _live_peers(status), 'lastError': status.get('lastError')})
    return views


def nodes_live(service) -> dict:
    """The independent live node/topology read surface; no board cursor or cache."""
    status = service.network_status()
    network = getattr(service, "network", None)
    mesh = getattr(network, "mesh", None)
    scheduler = getattr(network, "scheduler", None)
    bridges = bridge_views(status['bridges'])
    probe = cached_c4_status()
    local_node = getattr(service, "node", None) or getattr(service.store, "local_node", None)
    inbound_peers = []
    inbound_executions = []
    workspace_root = getattr(local_node, "workspace_root", None)
    if local_node is not None:
        if callable(getattr(local_node, "list_inbound_peers", None)):
            inbound_peers = local_node.list_inbound_peers()
        if callable(getattr(local_node, "list_inbound_attempts", None)):
            inbound_executions = local_node.list_inbound_attempts(limit=100)
    from ..blackboard.store.store import BoardStore
    with service.store.db.read() as connection:
        active = {
            row["node_id"]: row["count"] for row in connection.execute(
                "SELECT a.node_id, COUNT(*) AS count FROM attempts a"
                " JOIN execution_nodes n ON n.node_id=a.node_id AND n.trust_state='active'"
                f" WHERE {BoardStore.UNRESOLVED_SQL} GROUP BY a.node_id")
        }
    return {
        "boardId": status['boardId'],
        "bridges": bridges,
        "c4": {key: probe[key] for key in ('available', 'version', 'pinnedVersion', 'minimumVersion', 'source')},
        "inboundPeers": inbound_peers,
        "inboundExecutions": inbound_executions,
        "activeExecutionsByNode": active,
        "activeInvites": mesh.active_invites() if mesh is not None else [],
        "authRevokedNodeIds": scheduler.auth_revoked_node_ids() if scheduler is not None else [],
        "workspaceRoot": workspace_root() if callable(workspace_root) else None,
    }


def _maintenance_view(connection) -> dict:
    runs = list(connection.execute(
        "SELECT m.maintenance_run_id,m.trigger_type,m.buddy_id,m.task_id,m.state,m.reason_code,"
        " m.reason_params_json,m.started_at,m.finished_at,b.node_id,COALESCE(n.alias, n.node_name) AS node_alias,"
        " b.harness,b.provider,b.model,b.effort"
        " FROM maintenance_runs m JOIN buddies b ON b.buddy_id=m.buddy_id"
        " JOIN execution_nodes n ON n.node_id=b.node_id"
        " ORDER BY m.rowid DESC"))
    attempts = {run["task_id"]: [] for run in runs}
    for row in connection.execute(
        "SELECT a.attempt_id,a.task_id,a.result_json FROM attempts a"
        " JOIN maintenance_runs m ON m.task_id=a.task_id ORDER BY a.task_id,a.generation"):
        recorded = json.loads(row["result_json"]) if row["result_json"] else {}
        result = recorded.get("result") or {}
        usage = result.get("usage") or {}
        attempts[row["task_id"]].append({
            "attemptId": row["attempt_id"], "elapsedMs": usage.get("elapsedMs"),
            "toolCalls": usage.get("toolCalls"), "tokenUsage": result.get("tokenUsage"),
        })
    return {
        "pendingCount": pending_count(connection),
        "runs": [{
            "maintenanceRunId": row["maintenance_run_id"], "triggerType": row["trigger_type"],
            "buddyId": row["buddy_id"],
            "buddy": {"nodeId": row["node_id"], "nodeAlias": row["node_alias"],
                      "harness": row["harness"], "provider": row["provider"],
                      "model": row["model"], "effort": row["effort"]},
            "taskId": row["task_id"], "state": row["state"],
            "reason": reason_from_json(row["reason_code"], row["reason_params_json"]),
            "startedAt": row["started_at"], "finishedAt": row["finished_at"],
            "usage": {"attempts": attempts[row["task_id"]]},
        } for row in runs],
    }


def _previous_groups(connection) -> dict[tuple[str, str, str], list[dict]]:
    """Find sampled earlier identities for names currently assigned to each kind."""
    from ..blackboard.evaluation.models import CURRENT_CORRESPONDENCES

    groups = {}
    seen = set()
    for row in connection.execute(
        'WITH current AS (' + CURRENT_CORRESPONDENCES + ') '
        'SELECT current.node_id,current.harness,current.provider,current.model,'
        ' current.model_id AS current_model_id,current.created_at AS since,'
        ' earlier.model_id,models.display_name,statistics.effort'
        ' FROM current'
        ' JOIN model_correspondences earlier ON earlier.node_id=current.node_id AND earlier.harness=current.harness'
        ' AND earlier.provider=current.provider AND earlier.model=current.model'
        ' AND earlier.rowid<current.correspondence_order AND earlier.model_id<>current.model_id'
        ' JOIN kind_statistics statistics ON statistics.harness=current.harness'
        ' AND statistics.model_id=earlier.model_id AND statistics.samples>0'
        ' JOIN models ON models.model_id=earlier.model_id'
        ' WHERE NOT EXISTS (SELECT 1 FROM current active WHERE active.model_id=earlier.model_id)'
        ' ORDER BY current.created_at DESC,current.correspondence_order DESC,earlier.rowid DESC'
    ):
        kind = (row['harness'], row['current_model_id'], row['effort'])
        name_and_old_model = (kind, row['node_id'], row['provider'], row['model'], row['model_id'])
        if name_and_old_model in seen:
            continue
        seen.add(name_and_old_model)
        old_models = groups.setdefault(kind, {})
        group = old_models.setdefault(row['model_id'], {
            'modelId': row['model_id'], 'modelDisplayName': row['display_name'], 'names': [],
        })
        group['names'].append({
            'nodeId': row['node_id'], 'harness': row['harness'], 'provider': row['provider'], 'model': row['model'],
            'since': row['since'],
        })
    return {kind: list(old_models.values()) for kind, old_models in groups.items()}


def _kind_evaluations(connection) -> list[dict]:
    from ..blackboard.evaluation.models import CURRENT_CORRESPONDENCES, model_view
    kinds = [dict(row) for row in connection.execute(
        'SELECT b.harness,m.model_id,b.effort FROM buddies b'
        " JOIN execution_nodes n ON n.node_id=b.node_id AND n.trust_state='active'"
        ' JOIN (' + CURRENT_CORRESPONDENCES + ') m'
        ' ON m.node_id=b.node_id AND m.harness=b.harness AND m.provider=b.provider AND m.model=b.model'
        ' UNION SELECT harness,model_id,effort FROM kind_statistics'
        ' UNION SELECT harness,model_id,effort FROM kind_summaries ORDER BY harness,model_id,effort')]
    statistics = kind_domain_statistics(connection, kinds)
    previous_groups = _previous_groups(connection)
    summaries = {(row['harness'], row['model_id'], row['effort']): {'text': row['text']}
                 for row in connection.execute('SELECT harness,model_id,effort,text FROM kind_summaries')}
    result = []
    for kind in kinds:
        model = model_view(connection, kind['model_id'])
        key = (kind['harness'], kind['model_id'], kind['effort'])
        result.append({'harness': kind['harness'], 'effort': kind['effort'],
                       'modelId': model['modelId'], 'modelDisplayName': model['displayName'],
                       'modelNames': model['names'], 'summary': summaries.get(key),
                       'statistics': statistics[key], 'previousGroups': previous_groups.get(key, [])})
    return result


def console_snapshot_projection(service, *, clock=_time.time) -> tuple[dict, float]:
    """Assemble the console snapshot and its earliest change boundary.

    Returns ``(projection, deadline)`` where ``deadline`` is epoch seconds: the
    earliest future moment at which some field of the projection can flip on
    time alone. Database changes are not tracked here — the caller's marker
    covers them — and neither is the console's own session/access state.

    While discovery is automatic, the projection also borrows the rate-limited
    harness scan: the deadline is capped at the scan interval so an idle
    console that keeps answering from the cache still re-enters this function
    (and kicks the scan) instead of starving the 180-second cadence — including
    the cold case where every health record is still unknown and carries no
    ``scanAfter`` of its own.
    """
    # A periodic read still borrows the rate-limited harness scan exactly as
    # the previous implementation did; the scan itself is bounded by its own
    # 180-second markers and writes land as ordinary database changes.
    automatic = bool(getattr(service, "automatic_discovery", False))
    if automatic:
        service.harnesses.kick()
    now = clock()
    from ..blackboard.service.harness_health import SCAN_SECONDS
    from ..blackboard.tasks import macro_tasks
    from .read_cache import collect_deadline

    projection = service.evaluation.console_core()
    projection["harnesses"] = service.harnesses.all()
    projection["harnessesByNode"] = {
        node["nodeId"]: projection["harnesses"] if node["isLocal"] else service.harnesses.all(node_id=node["nodeId"])
        for node in projection["executionNodes"] if node["trustState"] == "active"
    }
    projection["bridges"] = bridge_views(service.network_status()['bridges'])
    projection["routingHealth"] = service.decisions.health_summary()
    projection["capabilities"] = service.evaluation.capabilities()
    projection["reminderSettings"] = service.reminder_settings_view()
    projection["tasks"] = {"pendingCount": macro_tasks.pending_root_count(service.store)}
    with service.store.db.read() as connection:
        projection["maintenance"] = _maintenance_view(connection)
        direct_counts = {row["domain_node_id"]: row["direct_count"] for row in connection.execute(
            "SELECT domain_node_id,COUNT(*) AS direct_count"
            " FROM micro_task_classifications GROUP BY domain_node_id")}
        projection["domainNodes"] = [
            {"nodeId": row["node_id"], "name": row["name"],
             "definition": row["definition"], "parentId": row["parent_id"],
             "mergedIntoId": row["merged_into_id"],
             "directCount": direct_counts.get(row["node_id"], 0)}
            for row in connection.execute(
                "SELECT node_id,name,definition,parent_id,merged_into_id FROM domain_nodes"
                " ORDER BY node_id")]
        projection["kindEvaluations"] = _kind_evaluations(connection)
    deadline = collect_deadline(projection, after=now)
    if automatic:
        deadline = min(deadline, now + SCAN_SECONDS)
    if service.network is not None:
        # Local relay restarts and CLI network changes do not write to SQLite.
        deadline = min(deadline, now + 10)
    return projection, deadline
