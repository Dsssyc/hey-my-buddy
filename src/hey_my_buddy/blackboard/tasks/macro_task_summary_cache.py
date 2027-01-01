"""Bounded, board-local memoization of macro summaries over a SQLite snapshot.

The list still discovers membership, matching and ordering on every changed
read. Only _summary is reused. Markers contain derived scalar facts, receipt
presence/stop facts and bounded presentation fields, never execution results,
turn inputs, request bodies or manifests. Events are not a substitute for SQL
facts: presentation corrections also invalidate their group.
"""
from __future__ import annotations

import copy
import json
import threading
import time
from collections import OrderedDict

from . import micro_task

MAX_ENTRIES = 256
MAX_BYTES = 4 * 1024 * 1024
MAX_AGE_SECONDS = 3600
TEXT_BOUND = 4096
_CREATION_LOCK = threading.Lock()

# Reuse the authoritative lineage, source attribution, identity and stop-proof
# rules. Drop t.* before materializing: spec/input/result JSON does not belong
# in a list's change marker. Query-only columns remain inside SQLite, evaluated
# before the bounded scalar projection is materialized.
THIN_HISTORY_SQL = micro_task.replace_sql_once(
    micro_task.TASK_HISTORY_SQL,
    "t.*,",
    "t.rowid AS task_rowid, t.task_id, t.adapter, t.state, t.selected_attempt_id, t.active_attempt_id,"
    " t.created_at, t.accepted_at, t.revision, t.updated_at,",
)
LIST_CANDIDATE_HISTORY_SQL = micro_task.replace_sql_once(
    THIN_HISTORY_SQL,
    "FROM tasks t\n",
    "FROM candidate_tasks CROSS JOIN tasks t ON t.task_id=candidate_tasks.task_id\n",
)
PAGE_MEMBER_HISTORY_SQL = micro_task.replace_sql_once(
    micro_task.replace_sql_once(THIN_HISTORY_SQL, "t.rowid AS task_rowid,", "page_tasks.group_id, t.rowid AS task_rowid,"),
    "FROM tasks t\n",
    "FROM page_tasks CROSS JOIN tasks t ON t.task_id=page_tasks.task_id\n",
)
MEMBER_COLUMNS = (
    "task_id", "task_rowid", "adapter", "state", "selected_attempt_id", "active_attempt_id",
    "created_at", "accepted_at", "revision", "updated_at", "micro_task_run_id",
    "run_state", "delegated_parent_run_id", "decision_id",
    "route_run_id", "root_run_id", "root_lead_run_id", "project_path", "project_id",
    "project_kind", "project_repository_path", "review_ready",
)


def for_store(store):
    """One cache per store, without a process-global map retaining old boards."""
    with _CREATION_LOCK:
        cache = getattr(store, "_macro_task_summary_cache", None)
        if cache is None:
            cache = store._macro_task_summary_cache = SummaryCache()
        return cache


class SummaryCache:
    """Serialize snapshot generation and bound both markers and owned values.

    Acquire lock before opening the read transaction. A writer may commit during
    compute, but every marker and summary still comes from that same WAL snapshot;
    a subsequent reader cannot publish an older snapshot over a newer one. The
    console's existing before/after data_version guard retries such a generation.
    Returned values are copies: callers cannot poison another read's summary.
    """

    def __init__(self, *, max_entries=MAX_ENTRIES, max_bytes=MAX_BYTES, clock=time.monotonic):
        self.lock = threading.RLock()
        self.max_entries, self.max_bytes, self.clock = max_entries, max_bytes, clock
        self.entries = OrderedDict()
        self.bytes = 0

    def lookup(self, key, marker, *, reusable=True):
        """Probe before batching derivation for the groups that actually miss."""
        with self.lock:
            previous = self.entries.get(key)
            if (previous is not None and reusable and previous[0] == marker
                    and self.clock() - previous[2] < MAX_AGE_SECONDS):
                self.entries.move_to_end(key)
                return copy.deepcopy(previous[1])
            return None

    def get(self, key, marker, compute, *, reusable=True):
        with self.lock:
            cached = self.lookup(key, marker, reusable=reusable)
            if cached is not None:
                return cached
            previous = self.entries.pop(key, None)
            if previous is not None:
                self.bytes -= previous[3]
            now = self.clock()
            value = compute()
            # Byte accounting covers the marker as well as the cached summary.
            size = len(json.dumps([key, marker, value], ensure_ascii=False).encode())
            if reusable and size <= self.max_bytes and self.max_entries > 0:
                self.entries[key] = (marker, copy.deepcopy(value), now, size)
                self.bytes += size
                while len(self.entries) > self.max_entries or self.bytes > self.max_bytes:
                    self.bytes -= self.entries.popitem(last=False)[1][3]
            return value


def _bounded(expression, *, kind=None):
    # JSON scalars and objects can have the same SQLite text representation.
    # Preserve their type too. A long field declines reuse instead of trusting a prefix.
    kind = kind or f"typeof(({expression}))"
    return f"substr(({expression}),1,{TEXT_BOUND}), length(({expression})), {kind}"


def dependencies(connection, members):
    """Small facts for page groups, keyed through their current owned members.

    Derived review_ready includes all owned_executions/unconfirmed_stops, not
    just the selected attempt. Receipt markers below additionally over-invalidate
    on any related stop change. Run/request/turn identities are deliberately
    conservative; their large documents never cross this query boundary.
    """
    groups = {group: [tuple(row[column] for column in (*MEMBER_COLUMNS, "matching"))
                      for row in rows if row["task_id"] is not None] for group, rows in members.items()}
    owners = {}
    for group, rows in members.items():
        for row in rows:
            if row["task_id"] is not None:
                owners.setdefault(row["task_id"], set()).add(group)
    identifiers = sorted(owners)
    for start in range(0, len(identifiers), 400):
        batch = identifiers[start:start + 400]
        placeholders = ",".join("?" for _ in batch)
        statements = (
            ("attempt", "SELECT task_id,attempt_id,generation,execution_state,shutdown_confirmed,"
             " result_json IS NOT NULL FROM attempts WHERE task_id IN ({}) ORDER BY task_id,generation"),
            ("run", "SELECT run_id,macro_task_id,state,active_request_id,current_turn_id,"
             " current_attempt_id,final_artifact_id,final_attempt_id,created_at,activity_seq,activity_at"
             " FROM workflow_runs WHERE run_id IN ({}) ORDER BY run_id"),
            ("turn", "SELECT t.run_id,t.turn_id,t.turn_index,t.state,t.attempt_id,t.generation,"
             " CASE WHEN t.state='returned' THEN json_extract(a.result_json,'$.result.turn.outcome.disposition') END"
             " FROM workflow_turns t LEFT JOIN attempts a ON a.attempt_id=t.attempt_id"
             " WHERE t.run_id IN ({}) ORDER BY t.run_id,t.turn_index"),
            ("cancellation", "SELECT run_id,cancellation_id,execution_status"
             " FROM workflow_cancellations WHERE run_id IN ({}) ORDER BY run_id"),
            ("request", "SELECT run_id,request_id,turn_id,attempt_id,state,response_kind,response_id,decided_at"
             " FROM workflow_requests WHERE run_id IN ({}) ORDER BY run_id,request_id"),
            ("route", "SELECT route.run_id,route.decision_id,decision.task_id,route.state"
             " FROM workflow_routes route JOIN decision_requests decision USING(decision_id)"
             " WHERE route.run_id IN ({}) ORDER BY route.run_id,route.decision_id"),
        )
        for kind, statement in statements:
            for row in connection.execute(statement.format(placeholders), batch):
                for group in owners[row[0]]:
                    groups[group].append((kind, *tuple(row)))
    reusable = dict.fromkeys(groups, True)
    from .work_pauses import TASK_UNITS_SQL
    for group in groups:
        if group.startswith("macro-"):
            pause = connection.execute(
                "SELECT paused_at FROM work_pauses WHERE macro_task_id=?", (group,),
            ).fetchone()
        else:
            pause = connection.execute(
                "SELECT paused_at FROM work_pauses WHERE run_id=?", (group[4:],),
            ).fetchone()
        groups[group].append(("pause", pause["paused_at"] if pause else None))
        if pause is not None:
            # Match paused()'s full work-unit scope, including Router tasks and
            # every attempt. The shared predicate supplies the stop proof.
            for row in connection.execute(
                f"SELECT unit.task_id,task.state,task.active_attempt_id,task.selected_attempt_id,"
                " attempt.attempt_id,attempt.generation,attempt.execution_state,"
                " attempt.shutdown_confirmed,unconfirmed.task_id IS NOT NULL"
                f" FROM ({TASK_UNITS_SQL}) unit JOIN tasks task ON task.task_id=unit.task_id"
                " LEFT JOIN attempts attempt ON attempt.task_id=unit.task_id"
                f" LEFT JOIN ({micro_task.UNCONFIRMED_STOPS_SQL}) unconfirmed"
                " ON unconfirmed.task_id=unit.task_id"
                " WHERE unit.group_id=? ORDER BY unit.task_id,attempt.generation", (group,),
            ):
                groups[group].append(("pause-unit", *tuple(row)))
        if group.startswith("macro-"):
            row = connection.execute(
                "SELECT macro_task_id,title,project_id,project_cwd,repository_path,created_at,activity_seq,activity_at"
                " FROM macro_tasks WHERE macro_task_id=?", (group,),
            ).fetchone()
            groups[group].append(("macro-task", *tuple(row)))
            from .macro_tasks import project
            groups[group].append(("project", *project(connection, group).values()))

        else:
            row = connection.execute(
                "SELECT " + _bounded("r.title") + "," + _bounded("json_extract(t.spec_json,'$.task')",
                    kind="json_type(t.spec_json,'$.task')") +
                " FROM workflow_runs r JOIN tasks t ON t.task_id=r.run_id WHERE r.run_id=?", (group[4:],),
            ).fetchone()
            groups[group].append(("presentation", *tuple(row)))
            reusable[group] = all(length is None or length <= TEXT_BOUND for length in (row[1], row[4]))
    return groups, reusable
