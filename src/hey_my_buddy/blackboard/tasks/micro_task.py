"""Read-only micro task provenance and keyset history for task reads.

This module is a pure derivation over existing authoritative facts. It owns no
state, writes nothing and adds no lifecycle: the C-Two ``task_list``,
The console projection and task views all read the same relation below, and the
ordinary micro-task workflow keeps ``workflow.task_extension``.

Everything here is grounded in durable rows:

* kind and lineage come from ``workflow_runs`` and
  ``router_dispatches``/``workflow_routes`` (internal routing decisions);
* current ownership is derived from Lead lineage, with a nameless Host for
  roots outside that lineage;
* the project is the root Micro task's immutable original ``cwd`` and frozen
  project kind; Git provenance comes from its pinned input manifest when one
  exists. A temporary execution worktree is never the project.

``t.*`` is carried through the relation, so a resolved row is also a valid task row
for :meth:`hey_my_buddy.blackboard.store.store.BoardStore._decorate`.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
from .workspace_bindings import MANIFEST_OWNERS_CTE
from . import projects
from typing import Any, Sequence

from ...errors import BoardError
from ...protocol.schemas import BUDDY_MODEL_FIELDS
from ..store.db import execution_target_view, local_node_id

#: Task kinds derived from durable relations, never from a label.
MICRO_TASK_KINDS = ("micro-task", "decision", "execution")

#: Server-side task history filters. ``all`` adds no predicate.
HISTORY_FILTERS = ("all", "active", "host", "review")

QUERY_MAX_LENGTH = 200
# A task without a recorded repository identity uses its original absolute cwd.
PROJECT_ID_MAX_LENGTH = 4096
CURSOR_MAX_LENGTH = 512
CURSOR_VERSION = 1

TASK_ID_MAX_LENGTH = 128

_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,%d}$" % TASK_ID_MAX_LENGTH)
_CURSOR_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,%d}$" % CURSOR_MAX_LENGTH)
_TIMESTAMP_PATTERN = re.compile(r"^[0-9A-Za-z:.+-]{1,64}$")

#: Columns matched by ``query``. The original project path is part of the
#: contract; execution uses the task's effective
#: adapter and the resolved model.
QUERY_COLUMNS = (
    "task_id",
    "task",
    "workflow_title",
    "route_run_title",
    "route_run_task",
    "project_path",
    "effective_adapter",
    "effective_model",
)

ACTIVE_TASK_STATES = ("queued", "running", "cancelling", "reconciliation-needed")
UNSETTLED_RESULT_STATES = ("failed", "interrupted")
_ACTIVE_TASK_SQL = ",".join(map(repr, ACTIVE_TASK_STATES))
_RESULT_SQL = ",".join(map(repr, UNSETTLED_RESULT_STATES))
_ACTIVE_RUN_STATES_SQL = f"'executing','awaiting-host','waiting-owned',{_RESULT_SQL}"
_REVIEW_RUN_STATE = "delivered"


def active_task_sql(state: str) -> str:
    return f"{state} IN ({_ACTIVE_TASK_SQL})"


def active_run_sql(state: str) -> str:
    return f"{state} IN ({_ACTIVE_RUN_STATES_SQL})"


def list_candidate_run_sql(state: str) -> str:
    return f"{state} IN ({_ACTIVE_RUN_STATES_SQL},{_REVIEW_RUN_STATE!r})"


def host_filter_sql(*, run_state="run_state", task_state="state", root_run_id="root_run_id") -> str:
    """Host waits for history and the slim snapshot, without reading payloads."""
    return (
        f"(({run_state}='awaiting-host' OR"
        f" ({run_state} IN ({_RESULT_SQL}) AND {task_state} NOT IN ({_ACTIVE_TASK_SQL})))"
        " AND NOT EXISTS (SELECT 1 FROM workflow_lead_tasks lead_tree"
        f" WHERE lead_tree.owned_run_id={root_run_id}))"
    )


#: ``filter`` semantics, applied in SQL before any LIMIT:
FILTER_SQL = {
    "all": None,
    # Open work, including Lead-owned runs waiting for the Lead to resume them.
    "active": f"({active_task_sql('state')} OR {active_run_sql('run_state')})",
    # A Lead-owned run is active for its Lead while it has a boundary.
    "host": host_filter_sql(),
    # A terminal result that is still unaccepted: the same condition the console's
    # review gate uses (delivered run or plain task, durable result, confirmed stop).
    # Micro-task review_ready also proves stop for every owned run and Router.
    "review": "review_ready = 1",
}

#: Every immutable Router dispatch and its owning micro task, when routed for one.
#: The request's current task pointer cannot identify replaced Router tasks.
ROUTING_TASKS_SQL = """
SELECT dispatch.task_id, dispatch.decision_id, route.run_id,
       dispatch.harness, dispatch.provider, dispatch.model, dispatch.effort
  FROM router_dispatches dispatch
  LEFT JOIN workflow_routes route ON route.decision_id = dispatch.decision_id
"""

# Equivalent to WorkflowCoordinator._stop_proven for existing tasks. Reuse this
# predicate for every grouped stop proof, including the paused macro view.
_UNCONFIRMED_STOP_SQL = """
       EXISTS (SELECT 1 FROM attempts attempt WHERE attempt.task_id = task.task_id
                AND (attempt.execution_state <> 'finished' OR attempt.shutdown_confirmed <> 1))
    OR (task.active_attempt_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM attempts attempt WHERE attempt.task_id = task.task_id
          AND attempt.attempt_id = task.active_attempt_id))
    OR (task.selected_attempt_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM attempts attempt WHERE attempt.task_id = task.task_id
          AND attempt.attempt_id = task.selected_attempt_id))
    OR (task.state IN ('running','cancelling','reconciliation-needed') AND NOT EXISTS (
        SELECT 1 FROM attempts attempt WHERE attempt.task_id = task.task_id))
"""

UNCONFIRMED_STOPS_SQL = f"SELECT task.task_id FROM tasks task WHERE ({_UNCONFIRMED_STOP_SQL})"

#: One row per task: the full task row plus its derived micro task facts.
#:
#: A routing decision uses the owning run's project and Host. The CASE guards
#: review proof so accepted, active and Router tasks never walk owned runs.
RELATION_SQL = f"""
WITH manifest_owners AS ({MANIFEST_OWNERS_CTE}),
routing_tasks AS ({ROUTING_TASKS_SQL})
SELECT
    t.*,
    r.run_id AS micro_task_run_id,
    r.state AS run_state,
    r.buddy_json AS run_buddy_json,
    n.node_id AS target_node_id,
    COALESCE(n.alias, n.node_name) AS target_node_alias,
    n.is_local AS target_is_local,
    dr.node_id AS router_node_id,
    r.delegation_authority AS run_delegation_authority,
    lead.lead_run_id AS lead_run_id,
    lead.lead_turn_id AS lead_turn_id,
    lead.created_at AS lead_owned_at,
    root_lead.lead_run_id AS root_lead_run_id,
    dr_route.run_id AS delegated_parent_run_id,
    dr.decision_id AS decision_id,
    dr_route.run_id AS route_run_id,
    CASE WHEN r.checkout='none' AND n.is_local=0 THEN replace(r.title, t.cwd, '.')
         ELSE r.title END AS workflow_title,
    CASE WHEN routed_run.checkout='none' AND root_node.is_local=0
         THEN replace(routed_run.title, root_task.cwd, '.') ELSE routed_run.title END AS route_run_title,
    CASE WHEN routed_run.checkout='none' AND root_node.is_local=0
         THEN replace(json_extract(routed_task.spec_json, '$.task'), root_task.cwd, '.')
         ELSE json_extract(routed_task.spec_json, '$.task') END AS route_run_task,
    routed_run.macro_task_id AS route_macro_task_id,
    routed_macro.title AS route_macro_task_title,
    dr.harness AS router_harness,
    dr.provider AS router_provider,
    dr.model AS router_model,
    dr.effort AS router_effort,
    COALESCE(r.run_id, dr_route.run_id) AS root_run_id,
    CASE WHEN root_run.checkout='none' AND root_node.is_local=0 THEN NULL
         WHEN root_run.run_id IS NOT NULL THEN json_extract(root_task.spec_json, '$.cwd')
         WHEN dr.decision_id IS NOT NULL OR t.adapter = 'decision' THEN NULL
         ELSE json_extract(t.spec_json, '$.cwd') END AS project_path,
    CASE WHEN root_run.run_id IS NOT NULL THEN
        COALESCE(root_run.standalone_project_id, root_macro.project_id)
         WHEN dr.decision_id IS NOT NULL OR t.adapter = 'decision' THEN NULL
         ELSE NULL END AS project_id,
    CASE WHEN root_run.run_id IS NOT NULL THEN root_run.project_kind
         WHEN dr.decision_id IS NOT NULL OR t.adapter = 'decision' THEN NULL
         ELSE 'git' END AS project_kind,
    (SELECT owner.repository_path
       FROM workflow_artifacts artifact JOIN manifest_owners owner
         ON owner.workspace_id=artifact.workspace_id
        AND owner.manifest_sha256=artifact.input_manifest_sha256
      WHERE artifact.run_id = root_run.run_id AND artifact.kind = 'input'
      ORDER BY artifact.rowid LIMIT 1) AS project_repository_path,
    CASE WHEN root_run.checkout='none' AND root_node.is_local=0
         THEN replace(json_extract(t.spec_json, '$.task'), root_task.cwd, '.')
         ELSE json_extract(t.spec_json, '$.task') END AS task,
    t.adapter AS effective_adapter,
    COALESCE(json_extract(r.buddy_json, '$.model'), json_extract(t.spec_json, '$.model'))
        AS effective_model,
    CASE WHEN t.accepted_at IS NULL AND t.state IN ('completed','failed','interrupted','cancelled')
          AND dr.decision_id IS NULL AND t.adapter <> 'decision'
          AND (r.run_id IS NULL OR r.state = {_REVIEW_RUN_STATE!r})
          AND EXISTS (
              SELECT 1 FROM attempts attempt
               WHERE attempt.task_id = t.task_id
                 AND attempt.attempt_id = COALESCE(t.active_attempt_id, t.selected_attempt_id)
                 AND attempt.result_json IS NOT NULL
                 AND attempt.execution_state = 'finished'
                 AND attempt.shutdown_confirmed = 1
          )
    THEN NOT EXISTS (
        WITH RECURSIVE owned_runs(run_id) AS (
            SELECT r.run_id WHERE r.run_id IS NOT NULL
            UNION
            SELECT lead.owned_run_id FROM owned_runs owned
              JOIN workflow_lead_tasks lead ON lead.lead_run_id = owned.run_id
        ),
        owned_executions(task_id) AS (
            SELECT run_id FROM owned_runs
            UNION
            SELECT routing.task_id FROM owned_runs owned
              JOIN routing_tasks routing ON routing.run_id = owned.run_id
        )
        SELECT 1 FROM owned_executions owned
          CROSS JOIN tasks task ON task.task_id = owned.task_id
         WHERE ({_UNCONFIRMED_STOP_SQL})
    ) ELSE 0 END AS review_ready
FROM tasks t
LEFT JOIN workflow_runs r ON r.run_id = t.task_id
LEFT JOIN execution_nodes n ON n.node_id = r.target_node_id
LEFT JOIN workflow_lead_tasks lead ON lead.owned_run_id = t.task_id
LEFT JOIN router_dispatches dr ON dr.task_id = t.task_id
LEFT JOIN workflow_routes dr_route ON dr_route.decision_id = dr.decision_id
LEFT JOIN workflow_runs routed_run ON routed_run.run_id = dr_route.run_id
LEFT JOIN tasks routed_task ON routed_task.task_id = routed_run.run_id
LEFT JOIN macro_tasks routed_macro ON routed_macro.macro_task_id = routed_run.macro_task_id
LEFT JOIN tasks root_task ON root_task.task_id = COALESCE(r.run_id, dr_route.run_id)
LEFT JOIN workflow_runs root_run ON root_run.run_id = COALESCE(r.run_id, dr_route.run_id)
LEFT JOIN execution_nodes root_node ON root_node.node_id=root_run.target_node_id
LEFT JOIN macro_tasks root_macro ON root_macro.macro_task_id=root_run.macro_task_id
LEFT JOIN workflow_lead_tasks root_lead
  ON root_lead.owned_run_id = COALESCE(r.run_id, dr_route.run_id)
"""

#: The relation wrapped as a table expression: ``SELECT * FROM (task_history) AS resolved``.
TASK_HISTORY_SQL = f"SELECT * FROM ({RELATION_SQL}) AS resolved"


def replace_sql_once(sql: str, fragment: str, replacement: str) -> str:
    """Fail when a derived SQL projection no longer matches its shared source."""
    count = sql.count(fragment)
    if count != 1:
        raise ValueError(f"Expected exactly one SQL fragment {fragment!r}, found {count}")
    return sql.replace(fragment, replacement)


def buddy_identity(value: dict, node_id: str) -> dict:
    """Read a frozen identity, using its binding for historical four-field records."""
    return {"nodeId": value.get("nodeId", node_id), **{key: value[key] for key in BUDDY_MODEL_FIELDS}}


def buddy_view(connection, identity: dict | None, *, node_id=None) -> dict | None:
    """Project a frozen identity with the current node and buddy aliases."""
    if identity is None:
        return None
    if node_id is None and "nodeId" not in identity:
        # Historical Router actors ran on the local execution node.
        node_id = local_node_id(connection)
    frozen = buddy_identity(identity, node_id)
    node_alias, alias = connection.execute(
        "SELECT COALESCE(n.alias, n.node_name),b.alias FROM execution_nodes n LEFT JOIN buddies b ON b.node_id=n.node_id"
        " AND b.harness=? AND b.provider=? AND b.model=? AND b.effort=? WHERE n.node_id=?",
        (*(frozen[key] for key in BUDDY_MODEL_FIELDS), frozen["nodeId"]),
    ).fetchone()
    return {**frozen, "nodeAlias": node_alias, "alias": alias}


def metadata_from_row(connection: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """Derive one task's micro task metadata from a resolved relation row."""
    micro_task = row["micro_task_run_id"] is not None
    if micro_task:
        kind = "micro-task"
    elif row["decision_id"] is not None or row["adapter"] == "decision":
        kind = "decision"
    else:
        kind = "execution"
    path = row["project_path"] if isinstance(row["project_path"], str) and row["project_path"] else None
    identifier = row["project_id"] if isinstance(row["project_id"], str) and row["project_id"] else None
    parent_run = row["delegated_parent_run_id"] if isinstance(row["delegated_parent_run_id"], str) else None
    root_run = row["root_run_id"] if isinstance(row["root_run_id"], str) else None
    buddy = json.loads(row["run_buddy_json"]) if row["run_buddy_json"] is not None else None
    if row["router_node_id"] is not None:
        buddy = {"nodeId": row["router_node_id"], **{key: row[f"router_{key}"] for key in BUDDY_MODEL_FIELDS}}
    route_title = row["route_run_title"]
    route_task = row["route_run_task"]
    if route_title is None and route_task:
        route_title = route_task.strip().splitlines()[0].strip() or None
    routing_task = ({"runId": row["route_run_id"], "title": route_title,
                     "titleSource": "title" if row["route_run_title"] is not None else
                                    "first-line" if route_title is not None else None,
                     "macroTaskId": row["route_macro_task_id"],
                     "macroTaskTitle": row["route_macro_task_title"]}
                    if row["route_run_id"] is not None else None)
    project = ({"id": identifier, "kind": row["project_kind"], "path": path,
                "label": projects.label(path, row["project_repository_path"], identifier)}
               if identifier or path else None)
    result = {
        "kind": kind,
        "actor": ({"role": "lead", "id": row["root_lead_run_id"]} if row["root_lead_run_id"]
                  else {"role": "host"}) if root_run else None,
        "parentRunId": parent_run,
        "rootRunId": root_run,
        "project": project,
        "buddy": buddy_view(connection, buddy, node_id=row["target_node_id"]),
        **({"executionTarget": execution_target_view({
            "node_id": row["target_node_id"], "alias": row["target_node_alias"], "is_local": row["target_is_local"],
        })} if micro_task else {}),
        "routingTask": routing_task,
        "delegationAuthority": bool(row["run_delegation_authority"]),
        "rootLeadRunId": row["root_lead_run_id"],
        "leadOwnership": ({"leadRunId": row["lead_run_id"], "leadTurnId": row["lead_turn_id"],
                           "createdAt": row["lead_owned_at"]} if row["lead_run_id"] is not None else None),
    }
    return result


def resolve(connection: sqlite3.Connection, task: sqlite3.Row) -> dict:
    """Micro task metadata for one task row, read from the authoritative relations."""
    row = connection.execute(
        f"{TASK_HISTORY_SQL} WHERE task_id = ?", (task["task_id"],)
    ).fetchone()
    if row is None:
        raise BoardError("NOT_FOUND", "The task row no longer resolves to a readable history record")
    return metadata_from_row(connection, row)


def resolve_many(connection: sqlite3.Connection, task_ids: Sequence[str]) -> dict[str, dict]:
    """Micro task metadata for a bounded set of task ids, in one relation query."""
    identifiers = [task_id for task_id in dict.fromkeys(task_ids) if isinstance(task_id, str) and task_id]
    if not identifiers:
        return {}
    placeholders = ",".join("?" for _ in identifiers)
    rows = connection.execute(
        f"{TASK_HISTORY_SQL} WHERE task_id IN ({placeholders})", identifiers
    ).fetchall()
    return {row["task_id"]: metadata_from_row(connection, row) for row in rows}


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def history_where(
    *,
    roots_only: bool = False,
    project_id: str | None = None,
    query: str | None = None,
    filter_name: str = "all",
) -> tuple[list[str], list[Any]]:
    """SQL predicates and values for the history filters, applied before any LIMIT."""
    clauses: list[str] = []
    values: list[Any] = []
    if roots_only:
        clauses.append("micro_task_run_id IS NOT NULL")
    if project_id:
        clauses.append("project_id = ?")
        values.append(project_id)
    if query:
        pattern = f"%{_escape_like(query)}%"
        clauses.append("(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in QUERY_COLUMNS) + ")")
        values.extend([pattern] * len(QUERY_COLUMNS))
    clause = FILTER_SQL.get(filter_name)
    if clause:
        clauses.append(clause)
    return clauses, values


def _invalid_cursor() -> BoardError:
    return BoardError(
        "INVALID_ARGUMENT",
        "before must be the opaque nextCursor returned by task_list; use a fresh read to recover",
    )


def encode_cursor(created_at: str, task_id: str) -> str:
    """Opaque keyset cursor for ``(created_at DESC, task_id DESC)`` paging."""
    payload = json.dumps(
        {"createdAt": created_at, "taskId": task_id, "v": CURSOR_VERSION},
        separators=(",", ":"),
        sort_keys=True,
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> tuple[str, str]:
    """Validate and decode one opaque cursor; malformed input is an argument error."""
    if not isinstance(value, str) or not _CURSOR_PATTERN.match(value):
        raise _invalid_cursor()
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _invalid_cursor() from None
    if not isinstance(payload, dict) or set(payload) != {"v", "createdAt", "taskId"}:
        raise _invalid_cursor()
    if payload["v"] != CURSOR_VERSION or isinstance(payload["v"], bool):
        raise _invalid_cursor()
    created_at, task_id = payload["createdAt"], payload["taskId"]
    if not isinstance(created_at, str) or not _TIMESTAMP_PATTERN.match(created_at) or not any(
        character.isdigit() for character in created_at
    ):
        raise _invalid_cursor()
    if not isinstance(task_id, str) or not _TASK_ID_PATTERN.match(task_id):
        raise _invalid_cursor()
    return created_at, task_id


def keyset_where(created_at: str, task_id: str) -> tuple[str, list[str]]:
    """The strict keyset predicate for the next page in ``DESC`` order.

    A row inserted after the cursor was issued is newer than the cursor and can
    never shift, duplicate or skip the remaining rows; equal ``created_at`` values
    are ordered by ``task_id``.
    """
    return "(created_at < ? OR (created_at = ? AND task_id < ?))", [created_at, created_at, task_id]
