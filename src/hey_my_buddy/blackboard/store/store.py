"""Transactional blackboard store: the only writer of authoritative task facts.

Every state change is one short ``BEGIN IMMEDIATE`` transaction that also appends
its event, so a reader that sees new state also sees the event that explains it and
vice versa. No transaction here spans RPC, a subprocess, an LLM call or a wait.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

from ...paths import is_absolute_path, native_path, resolved_path
from ...private_dirs import session_record_path
from ...protocol import activity as activity_module
from ..tasks.workspace_bindings import historical_remote_cwd, project_historical_paths
from ..tasks import macro_tasks, micro_task
from ..tasks import scheduling
from ...protocol import schemas
from ...protocol.checkout import uses_remote_managed_directory
from ...protocol.remote_redaction import redact_remote_report
from ...protocol.node_control import validate_execution_report
from ...protocol.input_failure import INPUT_REJECTED, input_failure_view, is_input_too_large, normalize_input_failure
from ...protocol.reasons import reason as make_reason, reason_from_json, validate_waiting_reason
from .db import (
    ACTIVE_ATTEMPT_STATES,
    ATTEMPT_STATES,
    MESSAGE_STATES,
    TASK_STATES,
    TERMINAL_TASK_STATES,
    Database,
    board_id, execution_node_view, local_node_id, node_by_alias, ordered_execution_nodes,
    require_same_execution_target,
    utc_now,
)
from ...json_codec import canonical_json, sha256_text
from ...errors import BoardError
from .work import autonomous_tasks

#: Documented task transition table. A transition outside this map is rejected.
TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"queued", "running", "cancelling", "interrupted", "cancelled", "reconciliation-needed"}),
    # ``running -> queued`` is the micro-task yield: a turn returned a structured
    # attention outcome, the attempt stopped with confirmed shutdown and
    # the same logical task waits for the Host instead of pretending to be complete.
    "running": frozenset(
        {"running", "queued", "cancelling", "completed", "failed", "interrupted", "cancelled", "reconciliation-needed"}
    ),
    "cancelling": frozenset({"cancelling", "completed", "failed", "interrupted", "cancelled", "reconciliation-needed"}),
    "reconciliation-needed": frozenset({"reconciliation-needed", "queued", "cancelling", "interrupted", "cancelled", "failed", "completed"}),
    "completed": frozenset({"completed", "cancelled"}),
    "failed": frozenset({"failed", "queued", "cancelled"}),
    "interrupted": frozenset({"interrupted", "queued", "cancelled"}),
    "cancelled": frozenset({"cancelled"}),
}

#: Documented attempt transition table.
ATTEMPT_TRANSITIONS: dict[str, frozenset[str]] = {
    "starting": frozenset({"starting", "executing", "finalizing", "uncertain", "finished"}),
    "executing": frozenset({"executing", "finalizing", "uncertain", "finished"}),
    "finalizing": frozenset({"finished"}),
    "uncertain": frozenset({"uncertain", "executing", "finalizing", "finished"}),
    "finished": frozenset({"finished"}),
}

ACTIVE_ATTEMPT_STATES_SQL = tuple(sorted(ACTIVE_ATTEMPT_STATES))
MAX_EVENT_PAGE = 200

#: Connection observations, never execution progress, clear these waiting reasons.
UNCERTAIN_QUEUE_REASON = "attempt-uncertain-after-restart"
UNKNOWN_QUEUE_REASON = "execution-connection-unknown"


def attempt_queue_reason(attempt) -> str | None:
    """One attempt row's own waiting projection.

    Terminal states and committed results hold none; otherwise the connection
    reason of an uncertain attempt wins over the recorded Router wait, which
    wins over an unknown harness probe. ``result_form`` is bound to
    ``result_json`` by the table's own constraint, so it names a committed
    result as reliably without carrying the report body.
    """
    if (attempt is None or attempt["execution_state"] in ("finalizing", "finished")
            or attempt["result_form"] is not None):
        return None
    return attempt["connection_reason"] or attempt["waiting_reason"] or (
        "harness-probe-unknown" if attempt["probe_unknown"] else None)


def task_queue_reason(connection: sqlite3.Connection, task) -> str | None:
    """One task row's queue reason, read in O(1) from the owning row.

    A task without an active attempt is read through its own ``queue_reason``;
    one with an active attempt is read from that attempt row alone, and a
    dangling ``active_attempt_id`` reads as no reason at all.
    """
    if task["active_attempt_id"] is None:
        return task["queue_reason"]
    return attempt_queue_reason(connection.execute(
        "SELECT execution_state, connection_reason, probe_unknown, waiting_reason, result_form"
        " FROM attempts WHERE attempt_id=?",
        (task["active_attempt_id"],),
    ).fetchone())


def _overlaps(left: str, right: str, path_type=None) -> bool:
    """True when one canonical path is the other or lives inside it."""
    path_type = Path if path_type is None else path_type
    left_path, right_path = path_type(left), path_type(right)
    return left_path.is_relative_to(right_path) or right_path.is_relative_to(left_path)


def _public_result_payload(payload: dict, directory: Path, result_form: str, *, remote=False,
                           checkout_root=None) -> dict:
    """Bound service-owned workspace facts in a reply, leaving the receipt intact."""
    if remote:
        payload = redact_remote_report(payload, checkout_root=checkout_root)
    result = payload.get("result")
    if not isinstance(result, dict):
        return payload
    from ..tasks.workflow import WorkflowCoordinator

    bound = WorkflowCoordinator._bounded_path_fields
    projected = dict(result)
    for key in ("workspaceSeal", "partialWorkspaceSeal"):
        seal = result.get(key)
        if not isinstance(seal, dict):
            continue
        seal_view = bound(seal, ("changedPaths", "includedUntracked", "adoptedPaths", "outsideScope"))
        snapshot = seal.get("snapshot")
        if isinstance(snapshot, dict):
            seal_view["snapshot"] = bound(snapshot, (
                "changedPaths", "excludedChangedPaths", "includedUntracked", "adoptedPaths",
            ))
        cumulative = seal.get("cumulativePatch")
        if isinstance(cumulative, dict):
            seal_view["cumulativePatch"] = bound(cumulative, ("changedPaths",))
        projected[key] = seal_view

    if result_form == "current-report-v2":
        for key in ("workspaceSeal", "partialWorkspaceSeal"):
            seal = projected.get(key)
            if not isinstance(seal, dict) or not isinstance(seal.get("recordFile"), dict):
                continue
            file = seal["recordFile"]
            projected[key] = {**seal, "recordFile": {**file, "path": str(directory / file["path"])}}

    for key in ("workspaceSealError", "partialSealError", "cumulativePatchError"):
        error = result.get(key)
        if not isinstance(error, dict) or not isinstance(error.get("details"), dict):
            continue
        details = bound(error["details"], ("paths", "changedPaths", "blockingPaths", "excludedChangedPaths"))
        evidence = details.get("evidence")
        if isinstance(evidence, dict):
            details["evidence"] = bound(evidence, ("blockingPaths", "changedPaths", "entries", "writeScope"))
        projected[key] = {**error, "details": details}

    # A stopped partial result retains its exact input manifest in the receipt.
    # Its public copy can be as large as the output seal on a busy checkout.
    manifest = result.get("workspaceManifest") if result_form == "archived-report-v1" else None
    if isinstance(manifest, dict):
        manifest_view = bound(manifest, ("writeScope",))
        snapshot = manifest.get("snapshot")
        if isinstance(snapshot, dict):
            snapshot_view = bound(snapshot, (
                "includeSelectors", "executionSelectors", "includedUntracked", "excludedUntracked",
            ))
            excluded = snapshot.get("excludedEntries")
            if isinstance(excluded, dict):
                paths = bound({"excludedEntries": list(excluded)}, ("excludedEntries",))
                snapshot_view["excludedEntries"] = paths["excludedEntries"]
                snapshot_view["excludedEntriesCount"] = paths["excludedEntriesCount"]
                snapshot_view["excludedEntriesTruncated"] = paths["excludedEntriesTruncated"]
                if paths.get("excludedEntriesSamplesShortened"):
                    snapshot_view["excludedEntriesSamplesShortened"] = True
            manifest_view["snapshot"] = snapshot_view
        from ...workspace import manifest_file_reference

        projected["workspaceManifest"] = manifest_view
        projected["workspaceManifestFile"] = manifest_file_reference(directory, manifest)
    return {**payload, "result": projected}


_MODEL_CORRESPONDENCE_DELETE_TRIGGER = """CREATE TRIGGER model_correspondences_delete_latest_only BEFORE DELETE ON model_correspondences
WHEN NOT EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid<OLD.rowid)
    OR EXISTS(SELECT 1 FROM model_correspondences h
                WHERE h.node_id=OLD.node_id AND h.harness=OLD.harness AND h.provider=OLD.provider
                  AND h.model=OLD.model AND h.rowid>OLD.rowid)
BEGIN SELECT RAISE(ABORT, 'model correspondences only delete the latest change of a service'); END"""

_NODE_HISTORY_REFERENCES = (
    "SELECT 1 FROM attempts WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM workflow_runs WHERE target_node_id=? LIMIT 1",
    "SELECT 1 FROM router_dispatches WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM buddies WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM model_services WHERE node_id=? LIMIT 1",
    "SELECT 1 FROM model_correspondences WHERE node_id=? LIMIT 1",
)


def _purge_revoked_node_state(connection: sqlite3.Connection, node_id: str, now: str) -> None:
    """Delete a revoked node's live configuration while retaining referenced history."""
    buddy_ids = tuple(row[0] for row in connection.execute(
        "SELECT buddy_id FROM buddies WHERE node_id=?", (node_id,)))
    if buddy_ids:
        marks = ",".join("?" for _ in buddy_ids)
        connection.execute(
            f"UPDATE router_settings SET profile_buddy_id=NULL WHERE profile_buddy_id IN ({marks})", buddy_ids)
        connection.execute(
            f"UPDATE router_settings SET maintenance_buddy_id=NULL WHERE maintenance_buddy_id IN ({marks})", buddy_ids)
        removed = connection.execute(
            f"DELETE FROM router_buddies WHERE buddy_id IN ({marks})", buddy_ids).rowcount
        if removed:
            remaining = [row[0] for row in connection.execute(
                "SELECT buddy_id FROM router_buddies ORDER BY position")]
            connection.execute("DELETE FROM router_buddies")
            connection.executemany(
                "INSERT INTO router_buddies(position,buddy_id) VALUES(?,?)", enumerate(remaining))
        connection.execute(
            f"DELETE FROM evaluation_preferences WHERE buddy_id IN ({marks})", buddy_ids)
    connection.execute("DELETE FROM harness_health WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM harness_account_reads WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM catalog_current WHERE node_id=?", (node_id,))
    connection.execute("DELETE FROM buddy_infrastructure_failures WHERE node_id=?", (node_id,))
    connection.execute(
        "DELETE FROM buddies WHERE node_id=? AND buddy_id NOT IN ("
        " SELECT buddy_id FROM profile_runs UNION SELECT buddy_id FROM maintenance_runs)", (node_id,))
    connection.execute("UPDATE buddies SET enabled=0, alias=NULL WHERE node_id=?", (node_id,))
    groups = tuple(row[0] for row in connection.execute(
        "SELECT DISTINCT concurrency_group_id FROM model_services WHERE node_id=?", (node_id,)))
    connection.execute(
        "DELETE FROM model_services WHERE node_id=? AND NOT EXISTS ("
        " SELECT 1 FROM buddies b WHERE b.node_id=model_services.node_id"
        " AND b.harness=model_services.harness AND b.provider=model_services.provider"
        " AND b.model=model_services.model)", (node_id,))
    connection.execute(
        "DELETE FROM model_service_cooling WHERE node_id=? AND NOT EXISTS ("
        " SELECT 1 FROM model_services ms WHERE ms.node_id=model_service_cooling.node_id"
        " AND ms.harness=model_service_cooling.harness AND ms.provider=model_service_cooling.provider"
        " AND ms.model=model_service_cooling.model)", (node_id,))
    connection.execute("UPDATE model_services SET cooling_group_id=NULL WHERE node_id=?", (node_id,))
    connection.execute("DROP TRIGGER model_correspondences_delete_latest_only")
    try:
        connection.execute(
            "DELETE FROM model_correspondences WHERE node_id=? AND NOT EXISTS ("
            " SELECT 1 FROM model_services ms WHERE ms.node_id=model_correspondences.node_id"
            " AND ms.harness=model_correspondences.harness AND ms.provider=model_correspondences.provider"
            " AND ms.model=model_correspondences.model)", (node_id,))
    finally:
        connection.execute(_MODEL_CORRESPONDENCE_DELETE_TRIGGER)
    for group_id in groups:
        connection.execute(
            "DELETE FROM concurrency_groups WHERE group_id=?"
            " AND NOT EXISTS (SELECT 1 FROM model_services WHERE concurrency_group_id=?)",
            (group_id, group_id))
    connection.execute(
        "UPDATE execution_nodes SET trust_state='revoked', alias=NULL, relay_route=NULL, peer_board_id=NULL, bridge_id=NULL,"
        " updated_at=? WHERE node_id=?", (now, node_id))
    if all(connection.execute(query, (node_id,)).fetchone() is None for query in _NODE_HISTORY_REFERENCES):
        connection.execute("DELETE FROM execution_nodes WHERE node_id=?", (node_id,))


class BoardStore:
    """Durable facts plus their in-process change notification.

    The notification is only a hint: every consumer can always resume from the
    persisted event cursor, so a missed notification never loses committed state.
    """

    def __init__(
        self,
        directory: str | Path,
        *,
        max_concurrent: int = scheduling.TOTAL_CONCURRENCY_DEFAULT,
        clock: Callable[[], str] = utc_now,
    ):
        self.directory = Path(directory)
        self.db = Database(self.directory)
        self.local_node = None
        self.node_pool = None
        #: The one machine-wide concurrent-attempt ceiling (HMB_MAX_CONCURRENT).
        #: Routing/selection attempts and business attempts share it and the same
        #: per-model-service counters; there is no separate decision lane.
        self.max_concurrent = max_concurrent
        self._clock = clock
        self._condition = threading.Condition()
        self._head = 0
        self._change_seq = 0
        self._wait_stopped = False
        self.on_change = None
        self.on_publish: Callable[[int], None] | None = None
        self.persistence_error: str | None = None
        # Remote catalog mirror guards: one monotonic generation per node and
        # the count of in-flight user-level remote catalog writes.
        self._catalog_lock = threading.RLock()
        self._catalog_generations: dict[str, int] = {}
        self._catalog_pending: dict[str, int] = {}
        # The board is the single composition root for durable evaluation and
        # decision state: both wrap this same store (one SQLite file, one event
        # stream) and neither opens a transaction of its own.
        from ..routing.decision import DecisionCoordinator
        from ..evaluation.evaluation import EvaluationStore
        from ..tasks.workflow import WorkflowCoordinator

        self.evaluation = EvaluationStore(self, clock=self._clock)
        self.decisions = DecisionCoordinator(self, self.evaluation)
        from ..routing.maintenance import Maintenance
        self.maintenance = Maintenance(self)
        from ..routing.profile import Profile
        self.profile = Profile(self)
        # The micro-task workflow layer wraps this same store: it opens no second
        # authority and every one of its mutations is one of these transactions.
        self.workflow = WorkflowCoordinator(self, clock=self._clock)
        self._recovery_lock = threading.Lock()

    def upgrading(self) -> bool:
        return (self.directory / "upgrade.json").exists()

    def catalog_generation(self, node_id: str) -> int:
        with self._catalog_lock:
            return self._catalog_generations.get(node_id, 0)

    def begin_catalog_write(self, node_id: str) -> int:
        with self._catalog_lock:
            generation = self._catalog_generations.get(node_id, 0) + 1
            self._catalog_generations[node_id] = generation
            self._catalog_pending[node_id] = self._catalog_pending.get(node_id, 0) + 1
            return generation

    def end_catalog_write(self, node_id: str) -> None:
        with self._catalog_lock:
            pending = max(0, self._catalog_pending.get(node_id, 0) - 1)
            if pending:
                self._catalog_pending[node_id] = pending
            else:
                self._catalog_pending.pop(node_id, None)

    # -- lifecycle -----------------------------------------------------------
    def initialize(self) -> None:
        self.db.initialize()
        with self.db.read() as connection:
            row = connection.execute("SELECT COALESCE(MAX(seq), 0) AS head FROM events").fetchone()
            self._head = int(row["head"])

    def now(self) -> str:
        return self._clock()

    def _head_of(self, connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT COALESCE(MAX(seq), 0) AS head FROM events").fetchone()
        return int(row["head"])

    def _notify(self, head: int, *, changed_tasks: frozenset[str] = frozenset()) -> None:
        with self._condition:
            changed = head > self._head
            if changed and self.on_change is not None:
                with self.db.read() as connection:
                    changed_tasks = changed_tasks | frozenset(row["task_id"] for row in connection.execute(
                        "SELECT DISTINCT task_id FROM events WHERE seq>? AND seq<=? AND task_id IS NOT NULL",
                        (self._head, head)))
            self._head = max(self._head, head)
            notified = changed or bool(changed_tasks)
            if notified:
                self._change_seq += 1
                self._condition.notify_all()
                publish = self.on_publish
                if publish is not None:
                    try:
                        publish(self._change_seq)
                    except Exception as error:  # noqa: BLE001 - post-commit publish never fails committed writes
                        logging.warning("board_changed publish failed after commit: %s", error)
        if notified and self.on_change is not None:
            self.on_change(changed_tasks)

    def stop_waiters(self) -> None:
        """Release all event waits before shutting down their service transport."""
        with self._condition:
            self._wait_stopped = True
            self._condition.notify_all()

    # -- event helpers -------------------------------------------------------
    def _append_event(
        self,
        connection: sqlite3.Connection,
        kind: str,
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
        revision: int | None = None,
        payload: dict | None = None,
        wake_owned: bool = True,
        activity: bool = True,
    ) -> int:
        at = self.now()
        event_payload = dict(payload or {})
        actor = event_payload.pop("actor", None)
        if actor is not None and actor['role'] == 'lead' and task_id is not None:
            revision = connection.execute('SELECT revision FROM tasks WHERE task_id=?', (task_id,)).fetchone()[0]
        cursor = connection.execute(
            "INSERT INTO events(task_id, attempt_id, revision, kind, payload_json, actor_role, actor_id, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (task_id, attempt_id, revision, kind, canonical_json(event_payload),
             actor["role"] if actor is not None else None, actor.get("id") if actor is not None else None, at),
        )
        seq = int(cursor.lastrowid)
        if kind == "attempt.activity":
            connection.execute(
                "DELETE FROM events WHERE task_id=? AND kind=? AND attempt_id=? AND seq<?",
                (task_id, kind, attempt_id, seq),
            )
        elif kind in ("harness.checked", "harness.probe_unknown", "harness.account_observed"):
            connection.execute(
                "DELETE FROM events WHERE task_id IS NULL AND kind=? AND json_extract(payload_json,'$.harness')=? AND seq<?",
                (kind, event_payload["harness"], seq),
            )
        if activity:
            from ..tasks.macro_tasks import record_activity
            record_activity(connection, task_id, seq, at)
        if wake_owned:
            self.workflow.owned_event(connection, task_id=task_id, kind=kind, seq=seq, now=at)
        return seq

    def head(self) -> int:
        return self._head

    def change_seq(self) -> int:
        with self._condition:
            return self._change_seq

    def wait_change(self, after_seq: int, timeout_seconds: float, *, stop: threading.Event | None = None) -> bool:
        """In-process condition wait for daemon-internal callers (never an RPC)."""
        deadline = self._monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            while True:
                if self._wait_stopped:
                    raise BoardError("SERVICE_STOPPING", "The service is stopping; no task state was changed")
                if stop is not None and stop.is_set():
                    raise BoardError("WAIT_ABANDONED", "The wait was abandoned; no task state was changed")
                if self._change_seq > after_seq:
                    return True
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining if stop is None else min(remaining, 1.0))

    def events_read(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"after", "limit", "runId"}, "events.read")
        after = schemas.optional_int(params, "after", 0, 0, 2**62)
        limit = schemas.optional_int(params, "limit", 100, 1, MAX_EVENT_PAGE)
        task_id = params.get("runId")
        if task_id is not None and not isinstance(task_id, str):
            raise BoardError("INVALID_ARGUMENT", "runId must be a string")
        with self.db.read() as connection:
            if task_id:
                rows = connection.execute(
                    "SELECT * FROM events WHERE seq > ? AND task_id = ? ORDER BY seq LIMIT ?",
                    (after, task_id, limit),
                ).fetchall()
                head_row = connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS head FROM events WHERE task_id = ?", (task_id,)
                ).fetchone()
            else:
                rows = connection.execute(
                    "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (after, limit)
                ).fetchall()
                head_row = connection.execute("SELECT COALESCE(MAX(seq), 0) AS head FROM events").fetchone()
            events = [self._event_view(connection, row) for row in rows]
        cursor = events[-1]["seq"] if events else after
        return {"events": events, "cursor": cursor, "head": int(head_row["head"]), "truncated": len(events) == limit}

    def task_observe(self, params: dict) -> dict:
        """Non-blocking authoritative observation for blocking waits and reminder claims."""
        schemas.reject_unknown(params, {"runId", "reminderWaitId"}, "task.observe")
        schemas.required_string(params, "runId", max_length=128)
        reminder_wait_id = params.get("reminderWaitId")
        if reminder_wait_id is not None:
            schemas.required_string(params, "reminderWaitId", max_length=128)
            from ..tasks import messages
            message = messages.consume(self, {"runId": params["runId"], "reminderWaitId": reminder_wait_id})
            if message:
                return {**self._wait_view(params["runId"], message=message), **message}
        return self._wait_view(params["runId"])

    def _wait_view(self, task_id: str, *, message: dict | None = None) -> dict:
        with self.db.read() as connection:
            task = self._task_row(connection, {'runId': task_id})
            view = self._decorate(connection, task)
            selected = view.get('selectedAttempt')
            view['executionIssues'] = ([{**issue, 'attemptId': selected['attemptId']} for issue in selected['issues']]
                                       if selected is not None else [])
            view['serviceIssues'] = [
                {'stage': row['stage'], 'code': row['code'], 'message': row['message'], 'observedAt': row['observed_at']}
                for row in connection.execute('SELECT * FROM service_issues ORDER BY stage')]
            if message and 'issue' in message:
                issue = message['issue']
                key = 'executionIssues' if issue['kind'] == 'execution' else 'serviceIssues'
                detail = issue['detail']
                # The occurrence's event remains the receipt's evidence after
                # resolution, including a lost reply retried during a recurrence.
                view[key] = [detail, *(item for item in view[key] if
                                      (item['stage'], item.get('attemptId')) !=
                                      (detail['stage'], detail.get('attemptId')))]
            return view

    def _monotonic(self) -> float:
        import time

        return time.monotonic()

    def _event_view(self, connection, row: sqlite3.Row) -> dict:
        payload = project_historical_paths(connection, row["task_id"], json.loads(row["payload_json"]))
        if row["actor_role"] is not None:
            payload["actor"] = {"role": row["actor_role"], **({"id": row["actor_id"]} if row["actor_id"] is not None else {})}
        return {
            "seq": int(row["seq"]),
            "kind": row["kind"],
            "taskId": row["task_id"],
            "attemptId": row["attempt_id"],
            "revision": row["revision"],
            "payload": payload,
            "createdAt": row["created_at"],
        }

    # -- receipts ------------------------------------------------------------
    def _subject(self, nonce: str, attempt_id: str) -> str:
        """Bind a command replay to one execution's nonce verifier."""
        return f"{self.db.nonce_verifier(nonce)}:{attempt_id}"

    def _receipt_entry(
        self,
        connection: sqlite3.Connection,
        command_id: str,
        kind: str,
        request: dict | None,
        subject: str | None = None,
    ) -> sqlite3.Row | None:
        row = connection.execute("SELECT * FROM commands WHERE command_id = ?", (command_id,)).fetchone()
        if row is None:
            return None
        if row["subject"] and subject is not None and not _constant_time_equal(row["subject"], subject):
            raise BoardError(
                "UNAUTHORIZED",
                "This commandId belongs to a different execution identity; it cannot be replayed from here",
                commandId=command_id,
            )
        if row["kind"] != kind or (request is not None
                                   and row["request_hash"] != sha256_text(canonical_json(request))):
            raise BoardError(
                "CONFLICT",
                "This commandId already belongs to a different request; use a new commandId",
                commandId=command_id,
            )
        return row

    def _receipt_response(self, connection: sqlite3.Connection, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return json.loads(row["response_json"])

    def _receipt(
        self,
        connection: sqlite3.Connection,
        command_id: str,
        kind: str,
        request: dict,
        subject: str | None = None,
    ) -> dict | None:
        return self._receipt_response(
            connection, self._receipt_entry(connection, command_id, kind, request, subject)
        )

    def _store_receipt(
        self,
        connection: sqlite3.Connection,
        command_id: str,
        kind: str,
        request: dict,
        response: dict,
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
        subject: str | None = None,
    ) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO commands(command_id, task_id, attempt_id, kind, request_hash, response_json,"
            " subject) VALUES(?,?,?,?,?,?,?)",
            (
                command_id,
                task_id,
                attempt_id,
                kind,
                sha256_text(canonical_json(request)),
                canonical_json(response),
                subject,
            ),
        )

    # -- views ---------------------------------------------------------------
    @staticmethod
    def _task_view(row: sqlite3.Row, *, execution_spec: dict | None = None) -> dict:
        """Mechanical task facts; execution callers supply their admitted specification."""
        spec = json.loads(row["spec_json"]) if execution_spec is None else execution_spec
        view = {
            "runId": row["task_id"],
            "requestId": row["request_id"],
            "adapter": row["adapter"],
            "cwd": row["cwd"],
            "task": spec.get("task"),
            "spec": spec,
            **({"modelResponseWaitSeconds": spec.get("modelResponseWaitSeconds")} if row["adapter"] == "decision"
               else {"expectedSeconds": spec["expectedSeconds"]}),
            "inputFingerprint": row["input_fingerprint"],
            "fingerprintVersion": row["fingerprint_version"],
            "requiredCapabilities": spec.get("requiredCapabilities", []),
            "state": row["state"],
            # An active attempt owns the task's waiting projection; a static
            # view cannot read it, so callers that hold the attempt decorate it.
            "queueReason": None if row["active_attempt_id"] else row["queue_reason"],
            "revision": row["revision"],
            "selectedAttemptId": row["selected_attempt_id"],
            "activeAttemptId": row["active_attempt_id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "acceptedAt": row["accepted_at"],
            "acceptanceNote": row["acceptance_note"],
            "reviewRejectedAt": row["review_rejected_at"],
            "reviewRejectionNote": row["review_rejection_note"],
            "resultAvailable": False,
            "shutdownConfirmed": False,
            "terminationReason": None,
            "stopInitiator": None,
            "graceDeadline": None,
            # The bounded latest native activity of the selected attempt, or null.
            # A task view always carries the field so a reader can distinguish
            # "no observation" from "field not supported".
            "activity": None,
        }
        return view

    def _attempt_view(self, connection, row: sqlite3.Row, *, include_result: bool = True) -> dict:
        """Public attempt record. The claim capability and nonce verifier never appear."""
        recorded = json.loads(row["result_json"]) if row["result_json"] else {}
        remote = row["node_id"] != local_node_id(connection)
        checkout_root = historical_remote_cwd(connection, row["task_id"]) if remote else None
        if include_result and row["result_json"] is not None:
            recorded = _public_result_payload(recorded, self.directory, row["result_form"], remote=remote,
                                              checkout_root=checkout_root)
        elif remote and recorded:
            recorded = redact_remote_report(recorded, checkout_root=checkout_root)
        view = {
            "attemptId": row["attempt_id"],
            "taskId": row["task_id"],
            "generation": row["generation"],
            "nodeId": row["node_id"],
            "adapter": row["adapter"],
            "executionState": row["execution_state"],
            "ownership": row["ownership"],
            "runtimeIdentity": row["runtime_identity"],
            "logPaths": recorded.get("logPaths") or {},
            "resultAvailable": row["result_json"] is not None,
            "resultForm": row["result_form"],
            "tokenUsage": (recorded.get("result") or {}).get("tokenUsage"),
            "shutdownConfirmed": bool(row["shutdown_confirmed"]),
            "cancelRequested": row["cancel_requested_at"] is not None,
            "cancelRequestedAt": row["cancel_requested_at"],
            "stopInitiator": row["stop_initiator"],
            "graceDeadline": row["grace_deadline"],
            "forceReason": row["force_reason"],
            "forceRequestedAt": row["force_requested_at"],
            "exitCode": recorded.get("exitCode"),
            "signal": recorded.get("signal"),
            "error": recorded.get("error"),
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "revision": row["revision"],
        }
        if include_result and row["result_json"] is not None:
            view["result"] = recorded
        return view

    @staticmethod
    def _message_view(row: sqlite3.Row) -> dict:
        return {
            "messageId": row["message_id"],
            "taskId": row["task_id"],
            "attemptId": row["attempt_id"],
            "inquiryId": row["inquiry_id"],
            "direction": row["direction"],
            **({"author": {"role": row["author_role"], "id": row["author_id"]}} if row["author_role"] else {}),
            "question": row["body"],
            "questionBytes": len(row["body"].encode("utf-8")),
            "questionSha256": row["payload_hash"],
            "state": row["state"],
            "reason": reason_from_json(row["reason_code"], row["reason_params_json"]),
            "delivery": json.loads(row["delivery_json"]) if row["delivery_json"] else None,
            "answer": json.loads(row["answer_json"]) if row["answer_json"] else None,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "revision": row["revision"],
        }

    @staticmethod
    def _artifact_view(row: sqlite3.Row) -> dict:
        return {
            "artifactId": row["artifact_id"],
            "taskId": row["task_id"],
            "attemptId": row["attempt_id"],
            "kind": row["kind"],
            "location": row["location"],
            "contentHash": row["content_hash"],
            "sizeBytes": row["size_bytes"],
            "verified": bool(row["verified"]),
            "createdAt": row["created_at"],
        }

    def _task_row(self, connection: sqlite3.Connection, selector: dict) -> sqlite3.Row:
        task_id = selector.get("runId")
        request_id = selector.get("requestId")
        if isinstance(task_id, str) and task_id:
            row = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        elif isinstance(request_id, str) and request_id:
            row = connection.execute("SELECT * FROM tasks WHERE request_id = ?", (request_id,)).fetchone()
        else:
            raise BoardError("INVALID_ARGUMENT", "runId or requestId is required")
        if row is None:
            raise BoardError("NOT_FOUND", "Unknown runId or requestId")
        return row

    def _attempt_row(self, connection: sqlite3.Connection, attempt_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise BoardError("NOT_FOUND", "Unknown attemptId")
        return row

    def _selected_attempt(self, connection: sqlite3.Connection, task: sqlite3.Row) -> sqlite3.Row | None:
        """The one effective attempt of a task.

        ``active_attempt_id`` wins: after an explicit retry the task must be read,
        cancelled and questioned against its newest generation, never against the
        superseded attempt the retry replaced.
        """
        attempt_id = task["active_attempt_id"] or task["selected_attempt_id"]
        if not attempt_id:
            return None
        return connection.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()

    def _decorate(self, connection: sqlite3.Connection, task: sqlite3.Row, *, lineage_result: dict | None = None) -> dict:
        view = self._task_view(task)
        if task["state"] in ("interrupted", "cancelling"):
            from ..tasks.interruption import for_run
            view["interruption"] = for_run(connection, task["task_id"])
        attempt = self._selected_attempt(connection, task)
        view["tokenUsage"] = None
        if attempt is not None:
            if task["active_attempt_id"]:
                # The already-fetched active attempt carries the projection.
                view["queueReason"] = attempt_queue_reason(attempt)
            from ..evaluation.native_observations import provider_rejection_view
            recorded = json.loads(attempt["result_json"]) if attempt["result_json"] else {}
            view["tokenUsage"] = (recorded.get("result") or {}).get("tokenUsage")
            view["providerRejection"] = provider_rejection_view(recorded.get("result"))
            view["inputFailure"] = input_failure_view(recorded)
            release = connection.execute(
                "SELECT payload_json FROM events WHERE task_id=? AND attempt_id=? AND kind='attempt.released'",
                (task["task_id"], attempt["attempt_id"]),
            ).fetchone() if attempt["execution_state"] == "finished" and attempt["result_json"] is None else None
            view["selectedAttempt"] = self._attempt_view(connection, attempt)
            view["selectedAttempt"]["releaseReason"] = json.loads(release["payload_json"])["reason"] if release else None
            view["resultAvailable"] = attempt["result_json"] is not None
            view["shutdownConfirmed"] = bool(attempt["shutdown_confirmed"])
            view["terminationReason"] = recorded.get("terminationReason")
            view["interruptionEvidence"] = (recorded.get("result") or {}).get("interruptionEvidence")
            view["selectedAttempt"]["processIdentity"] = self._process_identity(connection, attempt["attempt_id"])
            evidence = connection.execute("SELECT * FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                          (attempt["attempt_id"],)).fetchone()
            view["selectedAttempt"]["shutdownEvidence"] = ({"kind": evidence["evidence_kind"],
                "detail": json.loads(evidence["detail_json"]), "observedAt": evidence["observed_at"]}
                if evidence is not None else None)
            if evidence is not None and view["terminationReason"] is None:
                view["terminationReason"] = view["selectedAttempt"]["shutdownEvidence"]["detail"].get("terminationReason")
            view["selectedAttempt"]["issues"] = [
                {"stage": row["stage"], "code": row["code"], "message": row["message"],
                 "observedAt": row["observed_at"]}
                for row in connection.execute("SELECT * FROM execution_issues WHERE attempt_id=? ORDER BY stage",
                                              (attempt["attempt_id"],))]
            view["attemptGeneration"] = attempt["generation"]
            view["attemptState"] = attempt["execution_state"]
            view["logPaths"] = view["selectedAttempt"]["logPaths"]
            view["cancelRequested"] = attempt["cancel_requested_at"] is not None
            view["stopInitiator"] = attempt["stop_initiator"]
            view["graceDeadline"] = attempt["grace_deadline"]
            # The projection is looked up by the *selected* attempt, so a replacement
            # generation never inherits the previous attempt's observation.
            view["activity"] = self._activity_latest(connection, attempt["attempt_id"])
            from ..tasks.reminders import status as reminder_status
            view["selectedAttempt"]["reminders"] = reminder_status(connection, attempt, view["activity"])
        artefacts = connection.execute(
            "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at", (task["task_id"],)
        ).fetchall()
        view["artifacts"] = [self._artifact_view(row) for row in artefacts]
        view["artifactCount"] = len(artefacts)
        messages = connection.execute(
            "SELECT state, COUNT(*) AS count FROM messages WHERE task_id = ? GROUP BY state", (task["task_id"],)
        ).fetchall()
        view["inquiries"] = {row["state"]: row["count"] for row in messages}
        # Read-only micro task provenance (source/current Host, lineage and project)
        # derived from existing authoritative rows; a caller that already resolved the
        # page passes it in so one page costs one relation read.
        view["lineage"] = lineage_result if lineage_result is not None else micro_task.resolve(connection, task)
        workflow = self.workflow.task_extension(connection, task)
        view["blockingTask"] = None
        if workflow is not None:
            view["blockingTask"] = self._blocking_task(connection, task, view["queueReason"])
            view["workflowShutdown"] = self.workflow.shutdown_summary(connection, task["task_id"])
            view["workflow"] = workflow
            view["workflowState"] = workflow["state"]
            view["actions"] = workflow["actions"]
            view["workflowActive"] = "await" in workflow["actions"]
            view["awaitingHost"] = workflow["awaitingHost"]
            if workflow["interruption"] is not None:
                view["interruption"] = workflow["interruption"]
        return project_historical_paths(connection, task["task_id"], view)

    # -- admission -----------------------------------------------------------
    #: An attempt still consumes capacity and appears in drain reporting while its
    #: ownership is unresolved: active execution states, or a committed result whose
    #: shutdown is unconfirmed (a survivor may still be writing).
    UNRESOLVED_SQL = (
        "execution_state IN ('starting','executing','finalizing','uncertain')"
        " OR (result_json IS NOT NULL AND shutdown_confirmed = 0)"
    )

    #: One bounded candidate scan. Tasks of model services that are already at their
    #: concurrent-attempt limit are filtered out *before* this LIMIT, so a deep
    #: full-model-service backlog cannot occupy the whole bounded window and hide unrelated
    #: runnable work.
    CLAIM_CANDIDATE_LIMIT = 50

    #: The queued-task model service as one SQL expression. It mirrors
    #: :func:`scheduling.model_service` over the task's effective specification: a
    #: micro-task run's resolved buddy wins over the immutable
    #: original request, and tasks without a complete harness/provider/model triple
    #: have no model service.
    _QUEUED_MODEL_SERVICE_PROVIDER = (
        "COALESCE(json_extract(r.buddy_json,'$.provider'),"
        " json_extract(t.spec_json,'$.provider'))"
    )
    _QUEUED_MODEL_SERVICE_MODEL = (
        "COALESCE(json_extract(r.buddy_json,'$.model'),"
        " json_extract(t.spec_json,'$.model'))"
    )

    def _total_active(self, connection: sqlite3.Connection, node_id: str | None = None) -> int:
        """Unresolved attempts against one execution node's physical ceiling."""
        if node_id is None:
            node_id = local_node_id(connection)
        return connection.execute(
            f"SELECT COUNT(*) FROM attempts WHERE node_id=? AND ({self.UNRESOLVED_SQL})", (node_id,),
        ).fetchone()[0]

    def _model_active_counts(self, connection: sqlite3.Connection) -> dict[str, int]:
        """Every unresolved attempt consumes a slot in its model service's current concurrency group."""
        return dict(connection.execute(
            "SELECT m.concurrency_group_id,COUNT(*) FROM attempts a JOIN model_services m"
            " ON (a.node_id,a.model_harness,a.model_provider,a.model_model)=(m.node_id,m.harness,m.provider,m.model)"
            " JOIN execution_nodes n ON n.node_id=m.node_id AND n.trust_state='active'"
            f" WHERE {self.UNRESOLVED_SQL} GROUP BY m.concurrency_group_id"
        ))

    @staticmethod
    def _model_groups(connection):
        return {
            (row["node_id"], row["harness"], row["provider"], row["model"]): row
            for row in connection.execute(
                "SELECT m.node_id,m.harness,m.provider,m.model,q.group_id,q.name,q.concurrency_limit,"
                " c.group_id AS cooling_group_id,c.name AS cooling_group_name"
                " FROM model_services m JOIN execution_nodes n ON n.node_id=m.node_id AND n.trust_state='active'"
                " JOIN concurrency_groups q ON q.group_id=m.concurrency_group_id"
                " LEFT JOIN cooling_groups c ON c.group_id=m.cooling_group_id"
            )
        }

    def model_capacity_rows(
        self, connection: sqlite3.Connection, model_services: Iterable[tuple[str, str, str, str]] | None = None
    ) -> list[dict]:
        """Capacity for the requested model services, or those relevant to admission."""
        groups = self._model_groups(connection)
        active = self._model_active_counts(connection)
        if model_services is None:
            model_services = self._queued_model_services(connection) | {
                key for key, group in groups.items()
                if group["concurrency_limit"] is not None or group["group_id"] in active
            }
        rows = []
        for node_id, harness, provider, model in sorted(set(model_services) & groups.keys()):
            group = groups[node_id, harness, provider, model]
            rows.append({
                "nodeId": node_id, "harness": harness, "provider": provider, "model": model,
                "limit": group["concurrency_limit"] or scheduling.MODEL_LIMIT_DEFAULT,
                "active": active.get(group["group_id"], 0),
                "concurrencyGroupId": group["group_id"], "concurrencyGroupName": group["name"],
                "coolingGroupId": group["cooling_group_id"], "coolingGroupName": group["cooling_group_name"],
            })
        return rows

    def _queued_model_services(self, connection: sqlite3.Connection) -> set[tuple[str, str, str, str]]:
        rows = connection.execute(
            "SELECT DISTINCT COALESCE(r.target_node_id, ?) AS node_id, t.adapter AS harness,"
            f" {self._QUEUED_MODEL_SERVICE_PROVIDER} AS provider, {self._QUEUED_MODEL_SERVICE_MODEL} AS model"
            " FROM tasks t LEFT JOIN workflow_runs r ON r.run_id = t.task_id WHERE t.state='queued'",
            (local_node_id(connection),),
        ).fetchall()
        model_services = {
            (row["node_id"], row["harness"], row["provider"], row["model"])
            for row in rows
            if row["provider"] and row["model"] and row["harness"] in schemas.CODING_HARNESSES
        }
        for row in connection.execute("SELECT d.node_id,d.harness,d.provider,d.model FROM router_dispatches d"
                                      " JOIN tasks t ON t.task_id=d.task_id WHERE t.state='queued'"):
            model_services.add((row["node_id"], row["harness"], row["provider"], row["model"]))
        for row in connection.execute("SELECT spec_json FROM tasks WHERE state='queued' AND adapter='decision'"
                                      " AND json_extract(spec_json,'$.decision.kind') IN ('maintain','profile')"):
            model_services.add((local_node_id(connection), *self.decisions.selector_model_service(connection, json.loads(row[0]))))
        return model_services

    def _full_concurrency_groups(self, connection: sqlite3.Connection) -> set[str]:
        """Concurrency groups whose unresolved attempts already hold their effective limit."""
        active = self._model_active_counts(connection)
        return {
            row["group_id"] for row in connection.execute("SELECT group_id,concurrency_limit FROM concurrency_groups")
            if active.get(row["group_id"], 0) >= (row["concurrency_limit"] or scheduling.MODEL_LIMIT_DEFAULT)
        }

    def capacity_report(self) -> dict:
        """The machine-wide ceiling and the per-model-service observation rows.

        ``totalLimit`` is the aggregate execution limit the daemon must reserve
        execution slots for; it is deliberately separate from the WAIT admission counts.
        ``models`` observes the model services relevant to pending work, active attempts
        and explicit settings; ``active`` is observation only.
        """
        with self.db.read() as connection:
            models = self.model_capacity_rows(connection)
            total_active = self._total_active(connection)
        return {
            "totalLimit": self.max_concurrent,
            "totalActive": total_active,
            "models": models,
        }

    def _overlapping_claim(self, connection: sqlite3.Connection, cwd: str,
                           *, exclude_task: str | None = None, node_id=None) -> sqlite3.Row | None:
        from pathlib import PurePosixPath, PureWindowsPath
        from ...paths import windows_platform

        if node_id is None:
            row = connection.execute("SELECT target_node_id FROM workflow_runs WHERE run_id=?", (exclude_task,)).fetchone()
            node_id = row[0] if row is not None else local_node_id(connection)
        node = connection.execute("SELECT platform,is_local FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
        path_type = Path if node["is_local"] else PureWindowsPath if windows_platform(node["platform"]) else PurePosixPath
        for claim in connection.execute(
            "SELECT c.task_id,c.resource FROM resource_claims c JOIN attempts a USING(attempt_id)"
            " WHERE c.state IN ('held','retained') AND a.node_id=? ORDER BY c.rowid", (node_id,)
        ):
            if claim["task_id"] != exclude_task and _overlaps(cwd, claim["resource"], path_type):
                return claim
        return None

    def _blocking_task(self, connection: sqlite3.Connection, task: sqlite3.Row,
                       queue_reason: str | None) -> dict | None:
        if task["state"] != "queued" or queue_reason != "cwd-overlap":
            return None
        from ..tasks.workflow import AGENT_KIND, current_scope
        # A holder can belong to a run outside an execution credential's authority.
        if (current_scope() or {}).get("kind") == AGENT_KIND:
            return None
        claim = self._overlapping_claim(connection, task["cwd"], exclude_task=task["task_id"])
        if claim is None:
            return None
        owner = connection.execute(
            "SELECT run.run_id, run.title FROM workflow_runs run WHERE run.run_id=? "
            "UNION ALL "
            "SELECT run.run_id, run.title FROM router_dispatches dispatch "
            "JOIN workflow_routes route USING(decision_id) "
            "JOIN workflow_runs run ON run.run_id=route.run_id "
            "WHERE dispatch.task_id=? LIMIT 1",
            (claim["task_id"], claim["task_id"]),
        ).fetchone()
        run_id = owner["run_id"] if owner else claim["task_id"]
        from ..tasks.macro_tasks import group_for_task
        return {"runId": run_id, "title": owner["title"] if owner else None,
                "macroTaskId": group_for_task(connection, run_id) if owner else None}

    def _admission_blocker(self, connection: sqlite3.Connection, spec: dict, *, exclude_task: str | None = None, node_id=None,
                           checkout: str | None = None) -> str | None:
        """Why this specification cannot start right now, or ``None`` when it can.

        Check the node ceiling, shared concurrency group capacity, and workspace overlap in order.
        """
        if self.upgrading():
            raise BoardError('UPGRADE_IN_PROGRESS', 'Admission is fenced until the coordinated upgrade finishes')
        if node_id is None:
            node_id = local_node_id(connection)
        if not self.node_is_active(node_id, connection=connection):
            return "node-revoked"
        if self._node_at_capacity(connection, node_id):
            return scheduling.REASON_TOTAL_CAPACITY
        model_service = scheduling.model_service(spec)
        if model_service is not None and self._concurrency_group_at_capacity(connection, (node_id, *model_service)):
            return scheduling.REASON_MODEL_CAPACITY
        if uses_remote_managed_directory(checkout):
            return None
        return "cwd-overlap" if self._overlapping_claim(connection, spec["cwd"], exclude_task=exclude_task, node_id=node_id) else None

    def _node_at_capacity(self, connection, node_id):
        # The remote execution node enforces its physical ceiling when it accepts
        # a dispatch. This board currently configures only the local ceiling.
        return node_id == local_node_id(connection) and self._total_active(connection, node_id) >= self.max_concurrent

    def _concurrency_group_at_capacity(self, connection, model_service):
        group = connection.execute(
            "SELECT q.group_id,q.concurrency_limit FROM model_services m"
            " JOIN concurrency_groups q ON q.group_id=m.concurrency_group_id"
            " WHERE (m.node_id,m.harness,m.provider,m.model)=(?,?,?,?)", model_service,
        ).fetchone()
        if group is None:
            raise BoardError("NOT_FOUND", "Unknown model service", modelService=list(model_service))
        limit = group["concurrency_limit"] or scheduling.MODEL_LIMIT_DEFAULT
        return self._model_active_counts(connection).get(group["group_id"], 0) >= limit

    def _model_service_admission_blocker(self, connection: sqlite3.Connection, model_service: tuple[str, str, str, str]) -> str | None:
        """Check the resolved decision model service before committing its claim."""
        if self._node_at_capacity(connection, model_service[0]):
            return scheduling.REASON_TOTAL_CAPACITY
        if self._concurrency_group_at_capacity(connection, model_service):
            return scheduling.REASON_MODEL_CAPACITY
        return None

    def _claim_candidates(
        self, connection: sqlite3.Connection, *, after: dict | None = None, through_rowid: int | None = None, local_stopped=False
    ) -> tuple[list[sqlite3.Row], set[tuple[str, str, str, str]]]:
        """Bounded queued candidates in arrival order, skipping full model services.

        Tasks of a model service already at its concurrent-attempt limit are excluded by the
        SQL predicate *before* the candidate LIMIT, so >100 queued tasks blocked on
        one model service cannot hide a runnable task of another model service behind the bounded
        window. Routing tasks are scanned through their own bounded window: a
        decision task's model service is the mutable fixed selector resolved at claim time,
        so it cannot be pre-filtered, and a backlog of routing work blocked on the
        selector's model service must not hide runnable business work either. The full
        model services are returned so an empty claim can name the limit that is holding
        work instead of pretending the board is idle.
        """
        local = local_node_id(connection)
        full_groups = self._full_concurrency_groups(connection)
        full = {
            service for service, group in self._model_groups(connection).items()
            if group["group_id"] in full_groups and (not local_stopped or service[0] != local)
        } if full_groups else set()
        # SQL equality leaves incomplete service triples unmatched.
        model_service_clause = (
            "NOT EXISTS (SELECT 1 FROM model_services ms WHERE ms.node_id = COALESCE(r.target_node_id,?)"
            f" AND ms.harness = t.adapter AND ms.provider = {self._QUEUED_MODEL_SERVICE_PROVIDER}"
            f" AND ms.model = {self._QUEUED_MODEL_SERVICE_MODEL}"
            " AND ms.concurrency_group_id IN (SELECT value FROM json_each(?)))"
        )
        model_service_values = (local, canonical_json(sorted(full_groups)))
        rows: list[sqlite3.Row] = []
        for class_predicate in ("t.adapter IS NOT ?", "t.adapter IS ?"):
            cursor = (after or {}).get(class_predicate)
            rows.extend(
                connection.execute(
                    "SELECT t.* FROM tasks t LEFT JOIN workflow_runs r ON r.run_id=t.task_id"
                    f" WHERE t.state='queued' AND {class_predicate}"
                    + (" AND r.target_node_id!=?" if local_stopped else "")
                    + f" AND {model_service_clause}"
                    + (" AND t.rowid<=?" if through_rowid is not None else "")
                    + (" AND (t.created_at,t.task_id)>(?,?)" if cursor is not None else "")
                    + " ORDER BY t.created_at, t.task_id LIMIT ?",
                    (scheduling.DECISION_ADAPTER, *((local,) if local_stopped else ()), *model_service_values,
                     *((through_rowid,) if through_rowid is not None else ()),
                     *(cursor if cursor is not None else ()), self.CLAIM_CANDIDATE_LIMIT),
                ).fetchall()
            )
        rows.sort(key=lambda row: (row["created_at"], row["task_id"]))
        return rows, full

    def _remaining_candidates(self, connection, first, through_rowid, *, local_stopped):
        """Scan later windows when early queued work is blocked on resources."""
        rows = first
        cursors = {}
        while rows:
            for task in rows:
                key = "t.adapter IS ?" if task["adapter"] == scheduling.DECISION_ADAPTER else "t.adapter IS NOT ?"
                cursors[key] = (task["created_at"], task["task_id"])
                yield task
            rows, _full = self._claim_candidates(connection, after=cursors, through_rowid=through_rowid, local_stopped=local_stopped)

    def _retain_claims(self, connection: sqlite3.Connection, attempt_id: str) -> None:
        connection.execute(
            "UPDATE resource_claims SET state='retained' WHERE attempt_id = ? AND state='held'", (attempt_id,)
        )

    def _release_claims(self, connection: sqlite3.Connection, attempt_id: str) -> None:
        connection.execute(
            "UPDATE resource_claims SET state='released' WHERE attempt_id = ? AND state IN ('held','retained')",
            (attempt_id,),
        )

    @staticmethod
    def attempt_dispatch(connection, attempt_id: str) -> sqlite3.Row | None:
        return connection.execute("SELECT d.*,a.node_id FROM attempt_dispatches d JOIN attempts a USING(attempt_id) WHERE d.attempt_id=?", (attempt_id,)).fetchone()

    def insert_attempt_dispatch(self, connection, attempt_id: str, request_sha256: str | None, input_ref: dict | None) -> sqlite3.Row:
        """Record dispatch intent under the attempt's frozen node in the caller's transaction."""
        now = self.now()
        return connection.execute(
            "INSERT INTO attempt_dispatches(attempt_id,request_sha256,input_ref_json,dispatch_state,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?) RETURNING *",
            (attempt_id, request_sha256, canonical_json(input_ref) if input_ref is not None else None,
             "preparing-input" if input_ref is None else "pending-unstarted", now, now),
        ).fetchone()

    def update_attempt_dispatch(self, connection, attempt_id: str, *, dispatch_state: str,
                                current_call_id=None, retry_after=None, receipt_sha256=None,
                                archive_sha256=None) -> sqlite3.Row:
        """Update dispatch state while binding each digest once."""
        previous = self.attempt_dispatch(connection, attempt_id)
        if previous is None:
            raise BoardError("NOT_FOUND", "Unknown attempt dispatch", attemptId=attempt_id)
        for field, digest in (("receipt_sha256", receipt_sha256), ("archive_sha256", archive_sha256)):
            if digest is not None and previous[field] is not None and digest != previous[field]:
                raise BoardError("NODE_ARCHIVE_MISMATCH", "Dispatch digest changed", attemptId=attempt_id, field=field)
        return connection.execute(
            "UPDATE attempt_dispatches SET dispatch_state=?,current_call_id=?,retry_after=?,"
            " receipt_sha256=COALESCE(receipt_sha256,?),archive_sha256=COALESCE(archive_sha256,?),updated_at=?"
            " WHERE attempt_id=? RETURNING *",
            (dispatch_state, current_call_id, retry_after, receipt_sha256, archive_sha256, self.now(), attempt_id),
        ).fetchone()

    def _activity_latest(self, connection: sqlite3.Connection, attempt_id: str) -> dict | None:
        """The newest stored activity of exactly this attempt, or ``None``."""
        row = connection.execute(
            "SELECT activity_json FROM attempt_activity WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["activity_json"])

    def _store_activity(self, connection: sqlite3.Connection, attempt: sqlite3.Row, activity: dict) -> bool:
        """Persist one monotone activity receipt.

        ``True`` means the projection advanced; an identical repeat and an older
        receipt are both idempotent no-ops, so a replayed sidecar cannot move the
        task view backwards or append another event.
        """
        previous = self._activity_latest(connection, attempt["attempt_id"])
        if previous is not None and not activity_module.is_newer(activity, previous):
            return False
        now = self.now()
        connection.execute(
            "INSERT INTO attempt_activity(attempt_id, task_id, activity_json, updated_at) VALUES(?,?,?,?)"
            " ON CONFLICT(attempt_id) DO UPDATE SET activity_json=excluded.activity_json,"
            " updated_at=excluded.updated_at",
            (
                attempt["attempt_id"],
                attempt["task_id"],
                canonical_json(activity),
                now,
            ),
        )
        return True

    # -- tasks ---------------------------------------------------------------
    def task_submit(
        self,
        params: dict,
        *,
        command_id: str | None = None,
        task_id: str | None = None,
        micro_task: dict | None = None,
    ) -> dict:
        """Admit one ordinary task.

        ``micro_task`` is the coordinator's hook: when present, the workflow run and its
        workspace reservation commit in the same transaction as the task row, so a
        micro-task task can never exist without its governance record.
        """
        spec = micro_task["spec"] if micro_task is not None else schemas.normalize_spec(params)
        if micro_task is None and spec["adapter"] != "command":
            raise BoardError("MICRO_TASK_REQUIRED", "Coding work requires submit (workflow_submit) so routing, ownership and turn evidence remain micro-task")
        request_id = schemas.required_string(params, "requestId", max_length=schemas.MAX_REQUEST_ID)
        fingerprint = schemas.spec_fingerprint(spec)
        request = {"requestId": request_id, "fingerprint": fingerprint}

        with self.db.write() as connection:
            existing = connection.execute("SELECT * FROM tasks WHERE request_id = ?", (request_id,)).fetchone()
            run = self.workflow._run_optional(connection, existing["task_id"]) if existing is not None else None
            if command_id:
                receipt = self._receipt(connection, command_id, "task.submit", request)
                if receipt is not None:
                    return receipt
            if existing is not None:
                if micro_task is not None:
                    if run is None or run["creation_key"] != micro_task["creationKey"]:
                        raise BoardError("CONFLICT", "The execution admission identity is already in use")
                    lead=micro_task.get("lead")
                    if lead is not None:
                        self.workflow._active_credential(connection,lead)
                        if connection.execute("SELECT 1 FROM workflow_lead_tasks WHERE owned_run_id=? AND lead_run_id=?",
                                              (run["run_id"],lead["runId"])).fetchone() is None:
                            raise BoardError("FORBIDDEN","The creation key belongs to another Lead's micro task")
                    require_same_execution_target(connection, run, micro_task["targetNodeId"])
                    self.workflow.require_same_checkout(run, micro_task["executionWorkspace"]["kind"])
                    return {"task": self._decorate(connection, existing), "duplicate": True}
                if existing["input_fingerprint"] == fingerprint:
                    response = {"task": self._decorate(connection, existing), "duplicate": True}
                else:
                    raise BoardError(
                        "CONFLICT",
                        "requestId already belongs to a different input; use a new requestId",
                        requestId=request_id,
                        existingTaskId=existing["task_id"],
                        existingFingerprint=existing["input_fingerprint"],
                        providedFingerprint=fingerprint,
                    )
                if command_id:
                    self._store_receipt(
                        connection, command_id, "task.submit", request, response, task_id=existing["task_id"]
                    )
                head = self._head_of(connection)
            else:
                task_id = task_id or str(uuid.uuid4())
                now = self.now()
                blocker = self._admission_blocker(
                    connection, spec, node_id=micro_task["targetNodeId"] if micro_task else None,
                    checkout=micro_task["executionWorkspace"]["kind"] if micro_task else None,
                )
                if blocker == "node-revoked":
                    raise BoardError("NODE_REVOKED", "Execution target is not trusted", nodeId=micro_task["targetNodeId"])
                connection.execute(
                    "INSERT INTO tasks(task_id, request_id, spec_json, input_fingerprint,"
                    " fingerprint_version, adapter, cwd,"
                    " state, queue_reason, revision, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id,
                        request_id,
                        canonical_json(spec),
                        fingerprint,
                        schemas.FINGERPRINT_VERSION_CURRENT,
                        spec.get("harness") or spec.get("adapter") or "unresolved",
                        spec["cwd"],
                        "queued",
                        blocker or "awaiting-execution",
                        1,
                        now,
                        now,
                    ),
                )
                self._append_event(
                    connection,
                    "task.submitted",
                    task_id=task_id,
                    revision=1,
                    payload={
                        "requestId": request_id,
                        "adapter": spec.get("harness") or spec.get("adapter"),
                        "cwd": spec["cwd"],
                        "queueReason": blocker or "awaiting-execution",
                        "inputFingerprint": fingerprint,
                        **({"actor": ({"role": "lead", "id": micro_task["lead"]["runId"]}
                                      if micro_task.get("lead") else {"role": "host"})}
                           if micro_task is not None else {}),
                    },
                )
                row = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if micro_task is not None:
                    self.workflow.attach_micro_task(connection, row, now=now, **micro_task)
                    row = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                response = {"task": self._decorate(connection, row), "duplicate": False}
                if command_id:
                    self._store_receipt(connection, command_id, "task.submit", request, response, task_id=task_id)
                head = self._head_of(connection)
        self._notify(head)
        return response

    def task_get(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"runId", "requestId"}, "task.get")
        with self.db.read() as connection:
            row = self._task_row(connection, params)
            from ..tasks.fixes import view as fix_view
            view = {**self._decorate(connection, row), **fix_view(connection, row["task_id"])}
            if "workflow" in view:
                view["resumeRecovery"] = project_historical_paths(
                    connection, row["task_id"], self.workflow._resume_recovery(connection, row["task_id"]),
                )
            return {"task": view}

    def task_list(self, params: dict) -> dict:
        """Bounded task history with explicit filters and stable keyset paging.

        Every filter is one SQL predicate over the read-only micro task relation
        (:mod:`hey_my_buddy.blackboard.tasks.micro_task`), so it applies *before* LIMIT and ``total`` counts
        exactly the filtered set. ``before`` is a keyset cursor over
        ``(created_at DESC, task_id DESC)`` and is mutually exclusive with a nonzero
        ``offset``: a page never loads the board into Python to slice it, and a row
        inserted after the cursor was issued cannot shift, duplicate or skip the
        remaining pages. ``nextCursor`` is non-null exactly while more rows match.
        """
        schemas.reject_unknown(
            params,
            {
                "limit",
                "offset",
                "state",
                "adapter",
                "before",
                "rootsOnly",
                "query",
                "projectId",
                "filter",
            },
            "task.list",
        )
        limit = schemas.optional_int(params, "limit", 20, 1, 100)
        offset = schemas.optional_int(params, "offset", 0, 0, 2**31)
        state = params.get("state")
        if state is not None and state not in TASK_STATES:
            raise BoardError("INVALID_ARGUMENT", "Unknown task state filter")
        adapter = params.get("adapter")
        if adapter is not None and adapter not in schemas.ADAPTERS:
            raise BoardError("INVALID_ARGUMENT", "Unknown adapter filter")
        before_value = schemas.optional_string(params, "before", max_length=micro_task.CURSOR_MAX_LENGTH)
        before = micro_task.decode_cursor(before_value) if before_value is not None else None
        if before is not None and offset:
            raise BoardError(
                "INVALID_ARGUMENT",
                "before and a nonzero offset are mutually exclusive; use one paging mode",
            )
        roots_only = schemas.optional_bool(params, "rootsOnly", False)
        query = schemas.optional_string(params, "query", max_length=micro_task.QUERY_MAX_LENGTH)
        project_id = schemas.optional_string(params, "projectId", max_length=micro_task.PROJECT_ID_MAX_LENGTH)
        filter_name = schemas.optional_string(params, "filter", max_length=16) or "all"
        if filter_name not in micro_task.HISTORY_FILTERS:
            raise BoardError("INVALID_ARGUMENT", "filter must be one of: all, active, host, review")
        clauses, values = [], []
        from ..tasks.workflow import AGENT_KIND, current_scope
        scope = current_scope()
        if scope is not None and scope["kind"] == AGENT_KIND:
            clauses.append("EXISTS (SELECT 1 FROM workflow_lead_tasks owned WHERE owned.owned_run_id=task_id AND owned.lead_run_id=?)")
            values.append(scope["runId"])
        if state:
            clauses.append("state = ?")
            values.append(state)
        if adapter:
            clauses.append("adapter = ?")
            values.append(adapter)
        history_clauses, history_values = micro_task.history_where(
            roots_only=roots_only,
            project_id=project_id,
            query=query,
            filter_name=filter_name,
        )
        clauses.extend(history_clauses)
        values.extend(history_values)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read() as connection:
            total = connection.execute(
                f"SELECT COUNT(*) AS count FROM ({micro_task.TASK_HISTORY_SQL}) AS history {where}", values
            ).fetchone()["count"]
            page_clauses, parameters = list(clauses), list(values)
            if before is not None:
                keyset, keyset_values = micro_task.keyset_where(*before)
                page_clauses.append(keyset)
                parameters.extend(keyset_values)
            page_where = f"WHERE {' AND '.join(page_clauses)}" if page_clauses else ""
            statement = f"{micro_task.TASK_HISTORY_SQL} {page_where} ORDER BY created_at DESC, task_id DESC LIMIT ?"
            parameters.append(limit + 1)
            if before is None:
                statement += " OFFSET ?"
                parameters.append(offset)
            rows = connection.execute(statement, parameters).fetchall()
            # The extra row only proves another page exists; it is never returned and
            # never decorated.
            has_more = len(rows) > limit
            page = rows[:limit]
            tasks = [
                self._decorate(connection, row, lineage_result=micro_task.metadata_from_row(connection, row)) for row in page
            ]
            next_cursor = (
                micro_task.encode_cursor(page[-1]["created_at"], page[-1]["task_id"]) if page and has_more else None
            )
            head = self._head_of(connection)
        return {"runs": tasks, "total": int(total), "cursor": head, "nextCursor": next_cursor}

    def task_result(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"runId", "requestId"}, "task.result")
        with self.db.read() as connection:
            task = self._task_row(connection, params)
            attempt = self._selected_attempt(connection, task)
            if attempt is None:
                raise BoardError("NOT_READY", "This run has no attempt result yet")
            if attempt["result_json"] is None:
                raise BoardError("NOT_READY", "The runner result is not available yet")
            view = self._decorate(connection, task)
            payload = json.loads(attempt["result_json"])
            # Only the current execution receipt is unpacked. Its adapter result is
            # opaque data, even when it contains fields named result or turn.
            remote = attempt["node_id"] != local_node_id(connection)
            payload = _public_result_payload(payload, self.directory, attempt["result_form"], remote=remote,
                                             checkout_root=historical_remote_cwd(connection, task["task_id"]) if remote else None)
            view["result"] = payload["result"]
            view["resultMeta"] = {key: value for key, value in payload.items() if key != "result"}
            view["attemptId"] = attempt["attempt_id"]
            view["resultDelivered"] = view["result"] is not None
            turn = connection.execute('SELECT input_json,access FROM workflow_turns WHERE attempt_id=?',
                                      (attempt['attempt_id'],)).fetchone()
            from ...protocol.turn_input import is_fixed_result_turn
            if turn is not None and is_fixed_result_turn(json.loads(turn['input_json'])['version']):
                view.update(self.workflow._none_notice(turn['access']))
        return view

    def task_cancel(self, params: dict, *, command_id: str | None = None, initiator: str = "unknown") -> dict:
        from ..routing.decision import decision_spec
        from ..tasks.workflow import console_authority_from_scope

        schemas.reject_unknown(
            params,
            {
                "runId",
                "requestId",
                "note",
                "requestedBy",
                schemas.CONSOLE_AUTHORITY_FIELD,
            },
            "task.cancel",
        )
        note = (schemas.bounded_text(params, "note", max_bytes=schemas.MAX_NOTE_BYTES)[0]
                if params.get("note") is not None else None)
        console_authority = console_authority_from_scope()
        if console_authority is not None:
            if "requestedBy" in params:
                raise BoardError("INVALID_ARGUMENT", "requestedBy is not accepted from a console session",
                                 field="requestedBy")
            actor = {"role": "console", "id": console_authority["sessionId"]}
            initiator = "console"
        else:
            actor = {"role": "service" if initiator == "service" else "host",
                     "id": schemas.optional_string(params, "requestedBy") or "cli"}
        request = {"selector": {k: params[k] for k in ("runId", "requestId") if k in params}, "note": note}
        with self.db.write() as connection:
            task = self._task_row(connection, params)
            if console_authority is None:
                self.workflow.guard_task_control(connection, task, initiator=initiator)
            elif (decision_spec(json.loads(task["spec_json"])) or {}).get("kind") not in ("maintain", "profile"):
                raise BoardError("FORBIDDEN", "A console session may cancel only maintenance or profile executions; use macro task stop for Host work",
                                 runId=task["task_id"])
            if command_id:
                receipt = self._receipt(connection, command_id, "task.cancel", request)
                if receipt is not None:
                    return receipt
            now = self.now()
            already = task["state"] in TERMINAL_TASK_STATES
            if not already:
                attempt = self._selected_attempt(connection, task)
                if task["state"] == "queued" and (attempt is None or attempt["execution_state"] == "finished"):
                    self._transition_task(connection, task, "cancelled")
                    connection.execute(
                        "UPDATE tasks SET queue_reason = NULL WHERE task_id = ?", (task["task_id"],)
                    )
                    self._append_event(
                        connection,
                        "task.cancelled",
                        task_id=task["task_id"],
                        revision=task["revision"] + 1,
                        payload={"note": note, "actor": actor, "phase": "queued"},
                    )
                else:
                    if task["state"] not in ("cancelling",):
                        self._transition_task(connection, task, "cancelling")
                    if attempt is not None and attempt["cancel_requested_at"] is None:
                        self.workflow._request_attempt_stop(connection, task["task_id"], now, initiator=initiator,
                                                            wrap_up=False)
                    self._append_event(
                        connection,
                        "task.cancel_requested",
                        task_id=task["task_id"],
                        attempt_id=attempt["attempt_id"] if attempt else None,
                        revision=task["revision"] + 1,
                        payload={"note": note, "actor": actor},
                    )
                task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task["task_id"],)).fetchone()
                # A decision run is an ordinary cancellable task. Cancelling it marks
                # the decision terminal in the same transaction, so a queued selection
                # that is cancelled can never become a current recommendation.
                self.decisions.cancelled(connection, task=task, reason=make_reason("decision-cancelled"), now=now)
            response = {"task": self._decorate(connection, task), "alreadyTerminal": already}
            if command_id:
                self._store_receipt(
                    connection, command_id, "task.cancel", request, response, task_id=task["task_id"]
                )
            head = self._head_of(connection)
        self._notify(head)
        return response



    # -- transitions ---------------------------------------------------------
    def _transition_task(self, connection: sqlite3.Connection, task: sqlite3.Row, state: str) -> None:
        if state not in TASK_STATES:
            raise BoardError("INVALID_ARGUMENT", f"Unknown task state {state!r}")
        allowed = TASK_TRANSITIONS.get(task["state"], frozenset())
        if state not in allowed:
            raise BoardError(
                "ILLEGAL_TRANSITION",
                f"A task in state {task['state']} cannot become {state}",
                fromState=task["state"],
                toState=state,
            )
        now = self.now()
        connection.execute(
            "UPDATE tasks SET state=?, updated_at=?, revision=revision+1 WHERE task_id=? AND revision=?",
            (state, now, task["task_id"], task["revision"]),
        )
        row = connection.execute("SELECT revision FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone()
        if row is None or int(row["revision"]) != int(task["revision"]) + 1:
            raise BoardError(
                "REVISION_CONFLICT",
                "The task changed concurrently; re-read it and retry",
                expectedRevision=task["revision"],
            )

    def _validate_attempt_transition(self, connection: sqlite3.Connection, attempt: sqlite3.Row, state: str) -> None:
        if state not in ATTEMPT_STATES:
            raise BoardError("INVALID_ARGUMENT", f"Unknown attempt state {state!r}")
        if state not in ATTEMPT_TRANSITIONS.get(attempt["execution_state"], frozenset()):
            raise BoardError(
                "ILLEGAL_TRANSITION",
                f"An attempt in state {attempt['execution_state']} cannot become {state}",
                fromState=attempt["execution_state"],
                toState=state,
            )
        if state == "finished" and attempt["execution_state"] != "finished":
            self._settle_attempt_inquiries(connection, attempt)

    def _transition_attempt(
        self, connection: sqlite3.Connection, attempt: sqlite3.Row, state: str, *, connection_reason: str | None = None
    ) -> None:
        self._validate_attempt_transition(connection, attempt, state)
        now = self.now()
        # One statement keeps the row inside its constraints: only an uncertain
        # attempt without a result carries a connection reason, and a receipt-
        # bound state or a committed result settles every wait.
        result_committed = attempt["result_json"] is not None
        cursor = connection.execute(
            "UPDATE attempts SET execution_state=?, connection_reason=?, probe_unknown=?, waiting_reason=?,"
            " updated_at=?, revision=revision+1 WHERE attempt_id=? AND revision=?",
            (state,
             connection_reason if state == "uncertain" and not result_committed else None,
             0 if state in ("finalizing", "finished") or result_committed else attempt["probe_unknown"],
             None if state in ("finalizing", "finished") or result_committed else attempt["waiting_reason"],
             now, attempt["attempt_id"], attempt["revision"]),
        )
        if cursor.rowcount != 1:
            raise BoardError("REVISION_CONFLICT", "The attempt changed concurrently; re-read it and retry")
        if state == "executing":
            turn = connection.execute(
                "UPDATE workflow_turns SET state='running', updated_at=? WHERE attempt_id=? AND state='prepared'",
                (now, attempt["attempt_id"]),
            )
            if turn.rowcount > 0:
                connection.execute(
                    "UPDATE workflow_runs SET updated_at=? WHERE run_id=? AND current_attempt_id=?",
                    (now, attempt["task_id"], attempt["attempt_id"]),
                )

    def _inquiry_journal(self, connection, attempt):
        from ...protocol.inquiry_journal import read_inquiry_journal

        turn = connection.execute("SELECT turn_id FROM workflow_turns WHERE attempt_id=?",
                                  (attempt["attempt_id"],)).fetchone()
        identity = {"taskId": attempt["task_id"], "attemptId": attempt["attempt_id"],
                    "generation": attempt["generation"], "turnId": turn["turn_id"] if turn else None}
        path = self.directory / "attempts" / attempt["task_id"] / attempt["attempt_id"] / "inquiry.results.jsonl"
        return read_inquiry_journal(identity, path)

    def _import_inquiry_journal(self, connection, attempt, *, journal=None):
        from ...protocol.inquiry_journal import merged_inquiry_records, normalize_inquiry_record

        if journal is None:
            journal = self._inquiry_journal(connection, attempt)
        rejections = {item["questionId"]: item["reason"] for item in journal["rejections"]}
        imported = []
        for inquiry_id, record in merged_inquiry_records(journal["records"]).items():
            row = connection.execute("SELECT * FROM messages WHERE task_id=? AND inquiry_id=?",
                                     (attempt["task_id"], inquiry_id)).fetchone()
            if row is None:
                rejections[inquiry_id] = "journal-question-unknown"
            elif row["attempt_id"] != attempt["attempt_id"]:
                rejections[inquiry_id] = "journal-attempt-mismatch"
            elif record.get("questionSha256") != row["payload_hash"]:
                rejections[inquiry_id] = "journal-record-invalid"
            else:
                patch = normalize_inquiry_record(record, was_delivered=row["state"] == "delivered")
                if patch is None:
                    rejections[inquiry_id] = "journal-record-invalid"
                else:
                    self._update_message(connection, row, actor="bridge-journal", **patch)
                    imported.append(inquiry_id)
        return {"imported": imported, "available": journal["available"], "reason": journal["reason"], "entries": journal["entries"],
                **({"rejections": rejections} if rejections else {})}

    def _settle_attempt_inquiries(self, connection, attempt):
        # The journal belongs to this attempt's private directory, not its result
        # payload. Import before settlement in the same result/recovery transaction.
        self._import_inquiry_journal(connection, attempt)
        for row in connection.execute("SELECT * FROM messages WHERE attempt_id=? AND state IN ('queued','claimed','delivered')",
                                      (attempt["attempt_id"],)).fetchall():
            if row["state"] == "delivered":
                reason = make_reason("inquiry-delivered-at-attempt-end")
            else:
                reason = make_reason("inquiry-queued-at-attempt-end")
            self._update_message(connection, row, actor="attempt-finished", state="unavailable", reason=reason)

    # -- service admission ---------------------------------------------------
    def admit_execution(self, nonce: str | None = None, task_id: str | None = None, *,
                        local_stopped=False, dispatch_prepared=False) -> dict:
        """Prepare dispatch outside SQLite, then admit one execution atomically."""
        params = {"taskId": task_id} if task_id is not None else {}
        if not dispatch_prepared:
            self.workflow.prepare_dispatch(params, local_stopped=local_stopped)
        from ..tasks.workflow import ClaimStashCoverageRetry
        retry_selector = task_id
        for coverage_round in range(2):
            stash_facts = self.workflow.collect_claim_stash_facts(params, selector=retry_selector)
            try:
                return self._admit_in_transaction(
                    nonce=nonce, explicit_task=task_id, stash_facts=stash_facts,
                    restrict_to=retry_selector if coverage_round else None, local_stopped=local_stopped,
                )
            except ClaimStashCoverageRetry as retry:
                retry_selector = retry.task_id
        raise BoardError("CONFLICT", "Admission could not collect its chosen workspace's shared-stash observation")

    def _set_queue_reason(self, connection, task, reason: str) -> None:
        if task["queue_reason"] != reason:
            connection.execute("UPDATE tasks SET queue_reason=?,updated_at=? WHERE task_id=?",
                               (reason, self.now(), task["task_id"]))

    def _admit_in_transaction(
        self, *, nonce: str | None, explicit_task: str | None, stash_facts: dict,
        restrict_to: str | None = None, local_stopped=False,
    ) -> dict:
        """The claim's one write transaction; a stash-coverage miss rolls it back.

        Everything admitted here — attempt, resources and turn —
        commits together or not at all, exactly as before; the only new exits
        are the coverage fence below, which fires before anything is written on
        every pass, and ``restrict_to``: the bounded retry transaction admits
        only the one run it re-collected for, so a concurrent change can never
        make it start a different, unobserved run — or the same run whose
        targeted pass found it held and observed nothing.
        """
        from ..tasks.workflow import ClaimStashCoverageRetry
        from ...protocol.capabilities import adapter_capabilities

        with self.db.write() as connection:
            local = local_node_id(connection)
            full_model_services: set[tuple[str, str, str, str]] = set()
            if explicit_task:
                candidates = [
                    connection.execute("SELECT * FROM tasks WHERE task_id=?", (explicit_task,)).fetchone()
                ]
                # An explicit target is examined by ``_admission_blocker`` and the
                # decision model service check below; no candidate pre-filter applies to it.
            elif restrict_to is not None:
                # The coverage retry's own admission boundary: only the run whose
                # repository the retry pass just collected may start here. If that
                # run was legally taken away in between, this transaction observes
                # no admissible work and leaves everything to the next claim.
                candidates = [
                    connection.execute("SELECT * FROM tasks WHERE task_id=?", (restrict_to,)).fetchone()
                ]
            else:
                # Router preparation may enqueue a new dispatch in this same
                # transaction. Only work present at this scan's start belongs to
                # its candidate windows; the next admission sees the new dispatch.
                through_rowid = connection.execute("SELECT COALESCE(MAX(rowid),0) FROM tasks").fetchone()[0]
                candidates, full_model_services = self._claim_candidates(connection, through_rowid=through_rowid, local_stopped=local_stopped)
            had_candidates = bool(candidates)
            if not explicit_task and restrict_to is None:
                candidates = self._remaining_candidates(connection, candidates, through_rowid, local_stopped=local_stopped)
            chosen: sqlite3.Row | None = None
            chosen_generation = 0
            chosen_attempt_id: str | None = None
            chosen_input: dict | None = None
            chosen_model_service: tuple[str, str, str] | None = None
            chosen_node_id: str | None = None
            blocker = "no-queued-work"
            for task in candidates:
                if task is None:
                    raise BoardError("NOT_FOUND", "Unknown taskId")
                run = self.workflow._run_optional(connection, task["task_id"])
                node_id = run["target_node_id"] if run is not None else local
                if local_stopped and node_id == local:
                    blocker = "node-stopping" if explicit_task else blocker
                    continue
                spec = self.workflow.effective_spec(connection, task)
                if task["state"] != "queued":
                    blocker = "not-queued" if explicit_task else blocker
                    continue
                workflow_reason = self.workflow.claim_blocker(connection, task)
                if workflow_reason is not None:
                    blocker = workflow_reason
                    self._set_queue_reason(connection, task, workflow_reason)
                    continue
                supported = set(adapter_capabilities(task["adapter"]))
                if task["adapter"] in schemas.CODING_HARNESSES:
                    supported.update((f"execution:{task['adapter']}", f"effort:{spec['effort']}"))
                if not set(spec.get("requiredCapabilities", [])).issubset(supported):
                    blocker = "capability-mismatch"
                    self._set_queue_reason(connection, task, blocker)
                    continue
                # A micro-task worktree runs in its allocated checkout, so its admission
                # and claims use tasks.cwd (the effective path), never the source cwd
                # recorded in the immutable spec_json.
                effective_spec = {**spec, "cwd": task["cwd"]} if task["cwd"] != spec["cwd"] else spec
                checkout = run["checkout"] if run is not None else None
                reason = self._admission_blocker(connection, effective_spec, exclude_task=task["task_id"],
                                                 node_id=node_id, checkout=checkout)
                if reason is not None:
                    blocker = reason
                    self._set_queue_reason(connection, task, reason)
                    continue
                generation_row = connection.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS generation FROM attempts WHERE task_id=?",
                    (task["task_id"],),
                ).fetchone()
                attempt_id = str(uuid.uuid4())
                generation = int(generation_row["generation"]) + 1
                # Pre-claim Router preparation runs before the selector model service and
                # its capacity check: a superseded, circumstances-changed or
                # before-model-unavailable dispatch is settled or advanced here, so
                # the model service below only ever freezes the current dispatch's tuple.
                # A returned reason keeps the task queued (or records its honest
                # closure) and this claim moves on to the next candidate.
                if task["adapter"] == scheduling.DECISION_ADAPTER:
                    preclaim = self.decisions.prepare_router_claim(connection, task=task, now=self.now())
                    if preclaim is not None:
                        blocker = preclaim
                        still_queued = connection.execute(
                            "SELECT state FROM tasks WHERE task_id=?", (task["task_id"],)
                        ).fetchone()["state"] == "queued"
                        if still_queued and preclaim != "decision-closed":
                            self._set_queue_reason(connection, task, preclaim)
                        continue
                # The model service this attempt is frozen to. A routing task has no
                # model service of its own in its specification: the current dispatch's
                # Router resolves one here, its concurrency limit is checked before the claim
                # commits, and the same tuple is frozen onto the attempt. Business
                # work uses the effective specification's model service, which a micro-task
                # run has already resolved and validated.
                model_service = scheduling.model_service(effective_spec)
                if task["adapter"] == scheduling.DECISION_ADAPTER:
                    model_service = self.decisions.selector_model_service(connection, spec)
                    if model_service is not None:
                        model_service_reason = self._model_service_admission_blocker(connection, (node_id, *model_service))
                        if model_service_reason is not None:
                            blocker = model_service_reason
                            self._set_queue_reason(connection, task, model_service_reason)
                            continue
                # A decision task is admitted *here*, inside the same transaction that
                # claims it: the selection reader is
                # bound to this attempt and the exact bounded model input is persisted
                # before any process exists. A decision that cannot start was already
                # kept queued by the pre-claim preparation above.
                claim_input: dict | None = None
                if task["adapter"] == scheduling.DECISION_ADAPTER:
                    claim_input = self.decisions.claim(
                        connection,
                        task=task,
                        spec=spec,
                        attempt_id=attempt_id,
                        generation=generation,
                        now=self.now(),
                    )
                chosen = task
                chosen_generation = generation
                chosen_attempt_id = attempt_id
                chosen_input = claim_input
                chosen_model_service = model_service
                chosen_node_id = node_id
                break
            if chosen is None:
                if not had_candidates:
                    # Nothing was even scannable. Name the limit that is holding work
                    # instead of reporting that the board is idle.
                    if not local_stopped and self._total_active(connection) >= self.max_concurrent:
                        blocker = scheduling.REASON_TOTAL_CAPACITY
                    elif full_model_services:
                        blocker = scheduling.REASON_MODEL_CAPACITY
                    else:
                        blocker = "no-queued-work"
                head = self._head_of(connection)
                response = {"claim": None, "reason": blocker}
            else:
                # Coverage fence before anything is admitted, on every pass: the
                # chosen run's repository must be a key this claim's own
                # pre-transaction pass observed — the run's identity alone proves
                # nothing, because the targeted pass can legitimately find the run
                # not queued (another worker holds it) and observe no repository for
                # it at all. A miss rolls the whole transaction back for targeted
                # re-collection. Exhausting the bounded retry reports a conflict,
                # never an idle snapshot: another claim must collect fresh facts.
                # Nothing is admitted and no receipt is stored on a miss; a
                # repository whose reading genuinely failed is
                # present as a key and may start with its honest ``unknown``.
                repository = self.workflow.run_repository_path(connection, chosen["task_id"])
                if repository is not None and repository not in stash_facts["repositories"]:
                    raise ClaimStashCoverageRetry(chosen["task_id"])
                spec = self.workflow.effective_spec(connection, chosen)
                generation = chosen_generation
                attempt_id = chosen_attempt_id
                now = self.now()
                from ..evaluation.models import current_model
                session_group_id = (macro_tasks.group_for_task(connection, chosen["task_id"])
                                    if chosen["adapter"] != "command" else None)
                connection.execute(
                    "INSERT INTO attempts(node_id, attempt_id, task_id, generation, nonce_verifier,"
                    " execution_state, ownership, adapter, model_harness, model_provider, model_model, model_id,"
                    " session_group_id, started_at, created_at, updated_at, revision)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                    (
                        chosen_node_id,
                        attempt_id,
                        chosen["task_id"],
                        generation,
                        self.db.nonce_verifier(nonce if nonce is not None else self.db.execution_nonce(attempt_id, generation)),
                        "starting",
                        "owned",
                        chosen["adapter"],
                        # Frozen model service identity: written by this claim transaction and
                        # never updated afterwards, so historical and shutdown-uncertain
                        # attempts cannot change which model service slot they occupy.
                        *(chosen_model_service if chosen_model_service is not None else (None, None, None)),
                        current_model(connection, *chosen_model_service, node_id=chosen_node_id) if chosen_model_service is not None else None,
                        session_group_id,
                        now,
                        now,
                        now,
                    ),
                )
                connection.execute("UPDATE attempts SET cleanup_pending=1 WHERE attempt_id=?", (attempt_id,))
                if not uses_remote_managed_directory(checkout):
                    # A retried task re-holds its own previously released claim.
                    connection.execute(
                        "INSERT INTO resource_claims(claim_id, task_id, attempt_id, resource, kind, state, created_at)"
                        " VALUES(?,?,?,?,'cwd','held',?)"
                        " ON CONFLICT(task_id, resource) DO UPDATE SET attempt_id=excluded.attempt_id,"
                        " state='held', created_at=excluded.created_at",
                        (str(uuid.uuid4()), chosen["task_id"], attempt_id, chosen["cwd"], now),
                    )
                self._transition_task(connection, chosen, "running")
                connection.execute(
                    "UPDATE tasks SET active_attempt_id=?, selected_attempt_id=?, queue_reason=NULL WHERE task_id=?",
                    (attempt_id, attempt_id, chosen["task_id"]),
                )
                self._append_event(
                    connection,
                    "execution.admitted",
                    task_id=chosen["task_id"],
                    attempt_id=attempt_id,
                    revision=chosen["revision"] + 1,
                    payload={"generation": generation, "adapter": chosen["adapter"]},
                )
                task_row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (chosen["task_id"],)).fetchone()
                attempt_row = connection.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                # Execution inputs start from mechanical facts, never the decorated read view.
                claim_task = self._task_view(task_row, execution_spec=spec)
                claim_task["taskId"] = claim_task.pop("runId")
                response = {
                    "claim": {
                        "attempt": self._attempt_view(connection, attempt_row, include_result=False),
                        "task": claim_task,
                        "sessionRecordPath": (str(session_record_path(self.directory, session_group_id, attempt_id))
                                              if session_group_id is not None else None),
                    },
                    "reason": None,
                }
                if chosen_input is not None:
                    # The bounded decision payload the service persisted for this attempt.
                    # It travels only to the claiming worker and is written to the private
                    # attempt directory by the decision adapter; adapters never see the
                    # database, and no credential is part of this document.
                    response["claim"]["decisionInput"] = chosen_input
                turn_claim = self.workflow.begin_turn(
                    connection, task=chosen, attempt_id=attempt_id, generation=generation, spec=spec, now=now,
                    stash_facts=stash_facts,
                )
                if turn_claim is not None:
                    # The service-owned turn identity and bounded context travel to the
                    # execution process, which receives them in its private startup material. The
                    # attempt-scoped credential is handed over next to it and is stored
                    # only as a verifier.
                    response["claim"]["turn"] = {
                        "turnId": turn_claim["turnId"],
                        "turnIndex": turn_claim["turnIndex"],
                        "resumeMode": turn_claim["resumeMode"],
                        "inputSha256": turn_claim["inputSha256"],
                        "input": turn_claim["input"],
                        "priorSessions": turn_claim["priorSessions"],
                    }
                    if turn_claim["credential"] is not None:
                        response["claim"]["agentCredential"] = turn_claim["credential"]
                if nonce is None:
                    if chosen_node_id == local:
                        self._freeze_node_dispatch(connection, response["claim"])
                    else:
                        from ..service.portable_dispatch import freeze_preparation

                        freeze_preparation(self, connection, response["claim"], session_group_id)
                head = self._head_of(connection)
        self._notify(head)
        return response

    def _freeze_node_dispatch(self, connection, claim):
        from ...private_dirs import attempt_root, ensure_private_dir
        from ...private_files import publish_bytes
        from ...protocol.execution import fsync_json, private_adapter
        from ...protocol.node_client import dispatch_input_path
        from ...protocol.node_control import dispatch_request_digest

        attempt = claim["attempt"]
        binding = {"boardId": board_id(connection), "nodeId": attempt["nodeId"],
                   "taskId": claim["task"]["taskId"], "attemptId": attempt["attemptId"],
                   "generation": attempt["generation"]}
        material = {"binding": binding, "stateDir": str(self.directory),
                    "claim": {key: value for key, value in claim.items() if key != "agentCredential"},
                    "sessionRecordPath": claim["sessionRecordPath"]}
        if "agentCredential" in claim:
            directory = ensure_private_dir(attempt_root(self.directory, private_adapter(claim),
                                                        binding["taskId"], binding["attemptId"]))
            path = directory / "agent-credential.json"
            fsync_json(path, {"token": claim["agentCredential"], "taskId": binding["taskId"],
                              "attemptId": binding["attemptId"], "generation": binding["generation"],
                              "turnId": claim["turn"]["turnId"], "stateDir": str(self.directory)}, immutable=True)
            material["credentialFile"] = str(path)
        content = canonical_json(material).encode()
        path = dispatch_input_path(self.directory / "dispatch-inputs", binding)
        ensure_private_dir(path.parent)
        publish_bytes(path, content, immutable=True)
        launch = {"executionInput": {"sizeBytes": len(content), "sha256": hashlib.sha256(content).hexdigest()},
                  "graceSeconds": 8.0}
        self.insert_attempt_dispatch(connection, binding["attemptId"],
                                     dispatch_request_digest(binding | launch), launch)

    def dispatch_snapshots(self, node_id):
        with self.db.read() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT a.*, d.request_sha256, d.input_ref_json, d.dispatch_state, d.retry_after,"
                " d.current_call_id, d.receipt_sha256, d.archive_sha256, t.turn_id, t.workspace_id, t.workspace_manifest_sha256, n.ledger_id"
                " FROM attempt_dispatches d JOIN attempts a USING(attempt_id)"
                " LEFT JOIN workflow_turns t USING(attempt_id)"
                " JOIN execution_nodes n USING(node_id)"
                " WHERE a.node_id=? AND (a.execution_state!='finished' OR a.cleanup_pending=1"
                " OR a.shutdown_confirmed=0) ORDER BY a.created_at,a.attempt_id", (node_id,))]

    def node_is_active(self, node_id, *, connection=None):
        if connection is None:
            with self.db.read() as db:
                return self.node_is_active(node_id, connection=db)
        return connection.execute(
            "SELECT 1 FROM execution_nodes WHERE node_id=? AND trust_state='active'", (node_id,),
        ).fetchone() is not None

    def node_record(self, node_id):
        with self.db.read() as connection:
            row = connection.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
        if row is None:
            raise BoardError("NOT_FOUND", "Unknown execution node", nodeId=node_id)
        return dict(row)

    def list_nodes(self):
        with self.db.read() as connection:
            return [self._node_view(row) for row in ordered_execution_nodes(connection)]

    @staticmethod
    def _node_view(row):
        return execution_node_view(row) | {"ledgerId": row["ledger_id"]}

    def _record_node_change(self, connection, kind, node_id):
        row = connection.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
        node = self._node_view(row)
        payload = {"nodeId": node_id, "nodeAlias": node["alias"], "trustState": node["trustState"],
                   "relayRoute": node["relayRoute"]}
        return node, self._append_event(connection, kind, payload=payload)

    def pair_node(self, params, info):
        from ...protocol.c4_relay import node_credential_path, read_private_json, write_private_json
        node_id = params["nodeId"]
        name = schemas.normalize_node_alias(info["nodeName"], is_local=False)
        if params["nodeName"].strip() != name:
            raise BoardError("INVALID_ARGUMENT", "Pairing credentials name a different execution node", nodeId=node_id)
        path = node_credential_path(self.directory, node_id)
        with self.db.write() as connection:
            now = self.now()
            if node_id == local_node_id(connection):
                raise BoardError("INVALID_ARGUMENT", "The local execution node cannot be paired")
            existing = connection.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
            bridge_id = params['bridgeId']
            if existing is not None and existing['trust_state'] == 'active' and existing['bridge_id'] != bridge_id:
                raise BoardError('PAIRING_CONFLICT', 'The peer node is already bound to another bridge', nodeId=node_id)
            if existing is not None and existing["ledger_id"] not in (None, info["ledgerId"]):
                raise BoardError("NODE_LEDGER_MISMATCH", "Execution node has a different dispatch ledger", nodeId=node_id)
            explicit_alias = "nodeAlias" in params
            if explicit_alias:
                alias = schemas.normalize_optional_node_alias(params["nodeAlias"], is_local=False)
            else:
                alias = existing["alias"] if existing is not None else None
            conflict = node_by_alias(connection, alias or name)
            if conflict is not None and conflict["node_id"] != node_id:
                if explicit_alias or existing is not None:
                    raise BoardError("ALIAS_CONFLICT", "Execution node display names must be unique")
                suffix = f"-{node_id[:4]}"
                alias = name[:schemas.MAX_NODE_ALIAS_LENGTH - len(suffix)] + suffix
                duplicate = 1
                while node_by_alias(connection, alias) is not None:
                    duplicate += 1
                    suffix = f"-{node_id[:4]}-{duplicate}"
                    alias = name[:schemas.MAX_NODE_ALIAS_LENGTH - len(suffix)] + suffix
            account_scope = params.get("accountScope", existing["account_scope"] if existing is not None else "shared")
            peer_board_id = params.get("peerBoardId", existing["peer_board_id"] if existing is not None else None)
            connection.execute(
                "INSERT INTO execution_nodes (node_id,node_name,alias,platform,arch,relay_route,ledger_id,"
                " created_at,updated_at,account_scope,peer_board_id,bridge_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET trust_state='active',"
                " node_name=excluded.node_name,alias=excluded.alias,platform=excluded.platform,arch=excluded.arch,"
                " relay_route=excluded.relay_route,ledger_id=excluded.ledger_id,updated_at=excluded.updated_at,"
                " account_scope=excluded.account_scope,peer_board_id=excluded.peer_board_id,bridge_id=excluded.bridge_id",
                (node_id, name, alias, info["platform"], info["arch"], params["relayRoute"], info["ledgerId"],
                 now, now, account_scope, peer_board_id, bridge_id),
            )
            try:
                previous = read_private_json(path)
            except FileNotFoundError:
                self.db.after_rollback(connection, lambda: path.unlink(missing_ok=True))
            else:
                self.db.after_rollback(connection, lambda: write_private_json(path, previous))
            write_private_json(path, {"nodeId": node_id, "token": params["token"],
                                      "relayRoute": params["relayRoute"], "pairedAt": now})
            node, head = self._record_node_change(connection, "node.paired", node_id)
        self._notify(head)
        return node

    def revoke_node(self, node_id):
        from ...protocol.c4_relay import node_credential_path
        with self.db.write() as connection:
            row = connection.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
            if row is None:
                raise BoardError("NOT_FOUND", "Unknown execution node", nodeId=node_id)
            if row["is_local"]:
                raise BoardError("INVALID_ARGUMENT", "The local execution node cannot be revoked")
            now = self.now()
            _purge_revoked_node_state(connection, node_id, now)
            exact_stages = {f"catalog-sync:{node_id}", f"reconnection:{node_id}", f"node-stop:{node_id}"}
            stage_prefixes = (f"harness-discovery:{node_id}:", f"harness-catalog:{node_id}:")
            for issue in connection.execute("SELECT stage FROM service_issues ORDER BY stage").fetchall():
                stage = issue["stage"]
                if stage in exact_stages or stage.startswith(stage_prefixes):
                    connection.execute("DELETE FROM service_issues WHERE stage=?", (stage,))
                    self._append_event(connection, "service.issue_resolved", payload={"stage": stage})
            revoked = dict(row) | {"trust_state": "revoked", "alias": None, "relay_route": None,
                                   "peer_board_id": None, "bridge_id": None, "updated_at": now}
            node = self._node_view(revoked)
            head = self._append_event(connection, "node.revoked", payload={
                "nodeId": node_id, "nodeAlias": node["alias"], "trustState": node["trustState"],
                "relayRoute": node["relayRoute"]})
        try:
            node_credential_path(self.directory, node_id).unlink(missing_ok=True)
        finally:
            self._notify(head)
        return node

    def rename_node(self, node_id, alias):
        from ..evaluation.user_policy import _rename_nodes
        with self.db.write() as connection:
            _rename_nodes(connection, [{"nodeId": node_id, "alias": alias}], self.now())
            node, head = self._record_node_change(connection, "node.renamed", node_id)
        self._notify(head)
        return node

    def reconcile_node_name(self, node_id, reported_name, ledger_id):
        name = schemas.normalize_node_alias(reported_name, is_local=False)
        with self.db.write() as connection:
            row = connection.execute(
                "SELECT node_name,alias FROM execution_nodes WHERE node_id=? AND trust_state='active' AND ledger_id=?",
                (node_id, ledger_id),
            ).fetchone()
            if row is None or row["node_name"] == name:
                return
            if row["alias"] is None:
                conflict = node_by_alias(connection, name)
                if conflict is not None and conflict["node_id"] != node_id:
                    return
            connection.execute("UPDATE execution_nodes SET node_name=?,updated_at=? WHERE node_id=?",
                               (name, self.now(), node_id))
            _, head = self._record_node_change(connection, "node.name_changed", node_id)
        self._notify(head)

    def node_ledger_id(self, node_id):
        with self.db.read() as connection:
            return connection.execute("SELECT ledger_id FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()[0]

    def bind_node_ledger(self, node_id, ledger_id):
        from ...protocol.node_control import validate_node_identity

        validate_node_identity(node_id, ledger_id)
        with self.db.write() as connection:
            node = connection.execute("SELECT ledger_id FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone()
            if node is None or node["ledger_id"] not in (None, ledger_id):
                raise BoardError("NODE_LEDGER_MISMATCH", "Execution node has a different dispatch ledger", nodeId=node_id)
            if node["ledger_id"] is None:
                if connection.execute(
                        "SELECT 1 FROM attempt_dispatches d JOIN attempts a USING(attempt_id) WHERE a.node_id=?"
                        " AND a.shutdown_confirmed=0 AND d.dispatch_state IN ('inflight-unknown','accepted')",
                        (node_id,)).fetchone() is not None:
                    raise BoardError("NODE_LEDGER_UNBOUND", "An outstanding dispatch has no pinned node ledger")
                connection.execute("UPDATE execution_nodes SET ledger_id=?,updated_at=? WHERE node_id=?",
                                   (ledger_id, self.now(), node_id))

    def authorize_node_input(self, fact, *, bridge_id=None):
        from ...protocol.node_client import dispatch_input_path

        with self.db.read() as connection:
            node = connection.execute('SELECT trust_state,bridge_id FROM execution_nodes WHERE node_id=?',
                                      (fact['nodeId'],)).fetchone()
            if node is None or node['trust_state'] != 'active':
                raise BoardError("NODE_REVOKED", "Execution node is not trusted")
            if bridge_id is not None and node['bridge_id'] != bridge_id:
                raise BoardError('NODE_INPUT_REFUSED', 'Execution node belongs to another bridge')
            attempt = self._attempt_row(connection, fact["attemptId"])
            self._require_effective_attempt(connection, attempt)
            dispatch = self.attempt_dispatch(connection, fact["attemptId"])
            reference = {name: fact[name] for name in ("sha256", "sizeBytes")}
            if (self._node_attempt_binding(connection, attempt) != {k: fact[k] for k in (
                    "boardId", "nodeId", "taskId", "attemptId", "generation")}
                    or dispatch is None or dispatch["dispatch_state"] not in ("inflight-unknown", "accepted")
                    or attempt["execution_state"] not in ("starting", "executing", "uncertain")
                    or attempt["cancel_requested_at"] or attempt["force_requested_at"]
                    or json.loads(dispatch["input_ref_json"]).get("executionInput") != reference):
                raise BoardError("NODE_INPUT_REFUSED", "Input does not belong to an active dispatch")
            return dispatch_input_path(self.directory / "dispatch-inputs", fact,
                                       portable=fact["nodeId"] != local_node_id(connection))

    def discard_node_input(self, binding, *, portable=False):
        from ...protocol.node_client import dispatch_input_path

        path = native_path(dispatch_input_path(self.directory / "dispatch-inputs", binding, portable=portable))
        path.unlink(missing_ok=True)
        path.with_name("preparation.json").unlink(missing_ok=True)
        if path.parent.exists():
            path.parent.rmdir()

    def node_callback(self, params):
        """Reconstitute the attempt verifier after authenticated Node forwarding."""
        node_id = params.pop("nodeId")
        task_id = params.pop("taskId")
        with self.db.read() as connection:
            attempt = self._attempt_row(connection, params["attemptId"])
            if (node_id != local_node_id(connection) or attempt["node_id"] != node_id
                    or attempt["task_id"] != task_id or self.attempt_dispatch(connection, attempt["attempt_id"]) is None):
                raise BoardError("UNAUTHORIZED", "Callback does not belong to this Execution Node")
        params["nonce"] = self.db.execution_nonce(params["attemptId"], params["generation"])
        return params

    def _verify_artifacts(self, artifacts: list, *, archive_members=None) -> list[dict]:
        """Validate and hash claimed artifacts outside any database transaction."""
        verified: list[dict] = []
        for index, entry in enumerate(artifacts):
            if not isinstance(entry, dict):
                raise BoardError("INVALID_ARGUMENT", f"artifacts[{index}] must be an object")
            schemas.reject_unknown(
                entry, {"kind", "location", "contentHash", "sizeBytes", "role"}, f"artifacts[{index}]"
            )
            location = schemas.required_string(entry, "location", max_length=4096)
            content_hash = schemas.optional_sha256(entry, "contentHash")
            size_bytes = entry.get("sizeBytes")
            if size_bytes is not None and (
                isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0
            ):
                raise BoardError("INVALID_ARGUMENT", f"artifacts[{index}].sizeBytes must be a nonnegative integer")
            kind = schemas.optional_string(entry, "kind") or "file"
            if archive_members is not None:
                member = archive_members.get(location)
                if member is None:
                    raise BoardError("ARTIFACT_MISSING", "Execution archive has no member for the claimed artifact",
                                     location=location)
                if content_hash not in (None, member["sha256"]) or size_bytes not in (None, member["sizeBytes"]):
                    raise BoardError("ARTIFACT_MISMATCH", "Claimed artifact does not match the verified archive member",
                                     location=location)
                verified.append({"kind": kind, "location": member["location"], "contentHash": member["sha256"],
                                 "sizeBytes": member["sizeBytes"]})
                continue
            path = Path(location)
            if not is_absolute_path(path):
                raise BoardError(
                    "INVALID_ARGUMENT", f"artifacts[{index}].location must be an absolute path", location=location
                )
            try:
                resolved = resolved_path(path)
                stat = native_path(resolved).stat()
            except OSError as exc:
                raise BoardError(
                    "ARTIFACT_MISSING",
                    "An artifact was claimed but does not exist; no completed result was published",
                    location=location,
                ) from exc
            if not native_path(resolved).is_file():
                raise BoardError(
                    "ARTIFACT_MISSING",
                    "An artifact location is not a regular file; no completed result was published",
                    location=location,
                )
            if size_bytes is not None and stat.st_size != size_bytes:
                raise BoardError(
                    "ARTIFACT_MISMATCH",
                    "Artifact size does not match the claimed size; no completed result was published",
                    location=location,
                    actualSize=stat.st_size,
                    claimedSize=size_bytes,
                )
            actual = _file_sha256(resolved)
            if content_hash is not None and actual != content_hash:
                raise BoardError(
                    "ARTIFACT_MISMATCH",
                    "Artifact content hash does not match; no completed result was published",
                    location=location,
                    actualHash=actual,
                    claimedHash=content_hash,
                )
            verified.append(
                {
                    "kind": kind,
                    "location": str(resolved),
                    "contentHash": actual,
                    "sizeBytes": stat.st_size,
                }
            )
        return verified

    @staticmethod
    def _same_result(previous: dict, request: dict) -> bool:
        """Complete semantic comparison: identical replays only."""
        return (
            previous.get("status") == request["status"]
            and previous.get("result") == request["result"]
            and previous.get("exitCode") == request["exitCode"]
            and previous.get("signal") == request["signal"]
            and previous.get("error") == request["error"]
            and bool(previous.get("shutdownConfirmed")) == bool(request["shutdownConfirmed"])
            and previous.get("artifacts", []) == request["artifacts"]
            and previous.get("logPaths") == request["logPaths"]
            and previous.get("runtimeIdentity") == request["runtimeIdentity"]
            and previous.get("terminationReason") == request.get("terminationReason")
        )

    def _verify_attempt_actor(self, connection: sqlite3.Connection, params: dict) -> sqlite3.Row:
        """Authenticate one execution by its generation and nonce."""
        attempt_id = schemas.required_string(params, "attemptId", max_length=128)
        attempt = self._attempt_row(connection, attempt_id)
        generation = schemas.optional_int(params, "generation", None, 0, 2**63-1)
        if generation != attempt["generation"]:
            raise BoardError(
                "STALE_GENERATION",
                "This attempt was replaced by a newer generation; the older execution may not mutate state",
                attemptId=attempt_id,
                currentGeneration=attempt["generation"],
                providedGeneration=generation,
            )
        nonce = schemas.required_string(params, "nonce", max_length=256)
        if not _constant_time_equal(self.db.nonce_verifier(nonce), attempt["nonce_verifier"]):
            raise BoardError("UNAUTHORIZED", "Invalid attempt capability", attemptId=attempt_id)
        # Identity and generation are not enough: a released-then-retried task has a
        # newer attempt, and the superseded execution must not mutate the task even
        # though its nonce still verifies against its own immutable attempt row.
        self._require_effective_attempt(connection, attempt)
        if connection.execute("SELECT 1 FROM attempt_interruptions WHERE attempt_id=? AND state='sealing'",
                              (attempt_id,)).fetchone() is not None:
            raise BoardError('ATTEMPT_FINISHED', 'Proven stop has fenced this attempt for interruption settlement',
                             attemptId=attempt_id)
        return attempt

    def _require_effective_attempt(self, connection: sqlite3.Connection, attempt: sqlite3.Row) -> None:
        task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
        current = task["active_attempt_id"]
        if current is not None:
            if current == attempt["attempt_id"]:
                return
        else:
            latest = connection.execute(
                "SELECT attempt_id FROM attempts WHERE task_id=? ORDER BY generation DESC LIMIT 1",
                (attempt["task_id"],),
            ).fetchone()
            if latest is not None and latest["attempt_id"] == attempt["attempt_id"]:
                return
        raise BoardError(
            "STALE_GENERATION",
            "This attempt was superseded by a newer generation; the older execution may not mutate task state",
            attemptId=attempt["attempt_id"],
            taskId=attempt["task_id"],
            effectiveAttemptId=current,
        )

    def execution_progress(self, params: dict) -> dict:
        schemas.reject_unknown(
            params, {"attemptId", "generation", "nonce", "message", "phase", "data", "processIdentity"}, "execution.progress"
        )
        message = schemas.optional_string(params, "message")
        phase = schemas.optional_string(params, "phase")
        if phase == "finalizing":
            raise BoardError("INVALID_ARGUMENT", "Only receipt reception can start finalization")
        process_identity = params.get("processIdentity")
        if process_identity is not None:
            from ...protocol.process_identity import validate_process_identity
            validate_process_identity(process_identity)
        # ``data`` carries bounded native activity and the control waiting reason;
        # unknown keys cannot smuggle tool arguments into either projection.
        # Activity is stored only when
        # a caller actually publishes one - a routine heartbeat is never
        # turned into fake native progress.
        activity = None
        waiting_reason = None
        waiting_seq = None
        data = params.get("data")
        if data is not None:
            if not isinstance(data, dict):
                raise BoardError("INVALID_ARGUMENT", "data must be an object")
            schemas.reject_unknown(data, {"activity", "waitingReason", "waitingReasonSeq"},
                                   "execution.progress.data")
            if data.get("activity") is not None:
                activity = activity_module.normalize_activity(data["activity"])
                if 'waitingReason' in activity:
                    validate_waiting_reason(activity['waitingReason'], activity=True)
            if 'waitingReason' in data:
                waiting_seq = data.get('waitingReasonSeq')
                if ('waitingReasonSeq' not in data
                        or isinstance(waiting_seq, bool) or not isinstance(waiting_seq, int)
                        or waiting_seq < 1 or waiting_seq > (1 << 63) - 1):
                    raise BoardError("INVALID_ARGUMENT",
                                     "data.waitingReason travels with data.waitingReasonSeq, "
                                     "a positive integer that orders the attempt's waiting hints",
                                     field="data.waitingReasonSeq")
                if data['waitingReason'] is not None:
                    waiting_reason = validate_waiting_reason(data['waitingReason'])
            elif 'waitingReasonSeq' in data:
                raise BoardError("INVALID_ARGUMENT",
                                 "data.waitingReasonSeq is only sent beside data.waitingReason",
                                 field="data.waitingReasonSeq")
        with self.db.write() as connection:
            attempt = self._verify_attempt_actor(connection, params)
            if attempt["execution_state"] == "finished":
                raise BoardError("ATTEMPT_FINISHED", "This attempt is already finished; progress is not accepted")
            identity_changed = False
            if process_identity is not None:
                previous_identity = self._process_identity(connection, attempt["attempt_id"])
                if previous_identity != process_identity:
                    self._record_process_identity(connection, attempt["attempt_id"], process_identity)
                    identity_changed = True
                if attempt["identity_confirmed_at"] is None:
                    connection.execute("UPDATE attempts SET identity_confirmed_at=? WHERE attempt_id=?",
                                       (self.now(), attempt["attempt_id"]))
                    identity_changed = True
            transitioned = (phase in ("starting", "executing")
                            and attempt["execution_state"] not in (phase, "uncertain", "finalizing"))
            if transitioned:
                self._transition_attempt(connection, attempt, phase)
            startup_replay = (process_identity is not None and message is None
                              and phase in ("starting", "executing")
                              and not identity_changed and not transitioned)
            has_progress = (message is not None or phase is not None) and not startup_replay
            changed = identity_changed or has_progress or (data is None and process_identity is None)
            if (data is not None and 'waitingReason' in data
                    and attempt['execution_state'] not in ('finalizing', 'finished')
                    and attempt['result_json'] is None):
                waiting_code = waiting_reason['code'] if waiting_reason is not None else None
                if waiting_seq > attempt['waiting_hint_seq']:
                    # The wait is recorded on the attempt row even while its
                    # connection is unresolved: it reappears unaided after a
                    # reconnect and never overwrites the connection reason.
                    # The sequence is the monotone barrier: only a newer hint
                    # rewrites the reason, so a late replay of an older
                    # dispatch cannot revive an already-cleared wait, and an
                    # unchanged confirmation still advances the barrier.
                    connection.execute(
                        "UPDATE attempts SET waiting_hint_seq=?, waiting_reason=? WHERE attempt_id=?",
                        (waiting_seq, waiting_code, attempt['attempt_id']))
                    if attempt['waiting_reason'] != waiting_code:
                        self._append_event(connection, 'attempt.waiting', task_id=attempt['task_id'],
                                           attempt_id=attempt['attempt_id'], payload={'reason': waiting_reason})
                    changed = True
            activity_state = None
            if activity is not None:
                # Monotone and idempotent: an identical or older receipt changes
                # nothing and appends no event.
                activity_state = "recorded" if self._store_activity(connection, attempt, activity) else "unchanged"
            if activity_state == "recorded":
                changed = True
                self._append_event(
                    connection,
                    "attempt.activity",
                    task_id=attempt["task_id"],
                    attempt_id=attempt["attempt_id"],
                )
            if has_progress:
                self._append_event(
                    connection,
                    "attempt.progress",
                    task_id=attempt["task_id"],
                    attempt_id=attempt["attempt_id"],
                    payload={"message": (message or "")[:2000], "phase": phase},
                )
            if changed and not transitioned:
                connection.execute("UPDATE attempts SET updated_at=?, revision=revision+1 WHERE attempt_id=?",
                                   (self.now(), attempt["attempt_id"]))
            head = self._head_of(connection)
        self._notify(head)
        return {"recorded": True, "head": head, "activity": activity_state}

    def project_node_progress(self, binding, *, identity, data, endpoint, probe_unknown, harness_probe_unknown=False):
        attempt_id = binding["attemptId"]
        with self.db.read() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            self._require_effective_attempt(connection, attempt)
            if attempt["execution_state"] in ("finished", "finalizing"):
                return
        if identity is not None or data:
            # Native session ownership is consumed by the node. The Board's
            # activity projection carries only the execution progress fields.
            if data is not None:
                data = {key: value for key, value in data.items() if key not in ("sessionId", "nativeSession")}
            self.execution_progress({"attemptId": attempt_id, "generation": binding["generation"],
                                     "nonce": self.db.execution_nonce(attempt_id, binding["generation"]),
                                     "phase": "executing" if identity is not None else None,
                                     "processIdentity": identity, "data": data})
        if probe_unknown or endpoint is not None or identity is not None:
            self.execution_connection(attempt_id, connected=not probe_unknown)
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            if attempt["execution_state"] not in ("finished", "finalizing") and bool(attempt["probe_unknown"]) != harness_probe_unknown:
                connection.execute("UPDATE attempts SET probe_unknown=?,updated_at=?,revision=revision+1 WHERE attempt_id=?",
                                   (int(harness_probe_unknown), self.now(), attempt_id))
                self._append_event(connection, "execution.harness_probe", task_id=attempt["task_id"],
                                   attempt_id=attempt_id, payload={"probeUnknown": harness_probe_unknown})
                head = self._head_of(connection)
            else:
                return
        self._notify(head)

    @staticmethod
    def _node_attempt_binding(connection, attempt):
        return {"boardId": board_id(connection), "nodeId": attempt["node_id"], "taskId": attempt["task_id"],
                "attemptId": attempt["attempt_id"], "generation": attempt["generation"]}

    def require_archive_attempt(self, binding, request_sha256):
        with self.db.read() as connection:
            attempt = self._attempt_row(connection, binding["attemptId"])
            dispatch = self.attempt_dispatch(connection, attempt["attempt_id"])
            self._require_effective_attempt(connection, attempt)
            if (binding != self._node_attempt_binding(connection, attempt)
                    or dispatch is None or dispatch["request_sha256"] != request_sha256):
                raise BoardError("NODE_ARCHIVE_BINDING", "Archive does not bind the authoritative attempt")

    def execution_result_reference(self, params: dict) -> dict:
        """Read an authenticated attempt's fixed private receipt at the RPC boundary."""
        from ...private_dirs import attempt_root
        from ...protocol.execution import RECEIPT, read_execution_receipt
        from ..tasks.interruption import attempt_private_adapter

        schemas.reject_unknown(params, {"attemptId", "generation", "nonce", "receipt"}, "execution.result")
        reference = params.get("receipt")
        if not isinstance(reference, dict):
            raise BoardError("INVALID_ARGUMENT", "receipt must be a file reference")
        schemas.reject_unknown(reference, {"path", "sha256"}, "execution.result.receipt")
        path = schemas.required_string(reference, "path", max_length=4096)
        digest = schemas.optional_sha256(reference, "sha256")
        if digest is None:
            raise BoardError("INVALID_ARGUMENT", "receipt.sha256 is required")
        with self.db.read() as connection:
            attempt = self._verify_attempt_actor(connection, params)
            directory = attempt_root(self.directory, attempt_private_adapter(attempt),
                                     attempt["task_id"], attempt["attempt_id"])
            binding = {"taskId": attempt["task_id"], "attemptId": attempt["attempt_id"],
                       "generation": attempt["generation"]}
        if path != str(directory / RECEIPT):
            raise BoardError("INVALID_ARGUMENT", "Receipt path differs from the attempt's private record")
        try:
            receipt = read_execution_receipt(directory, binding=binding, sha256=digest)
        except (ValueError, RecursionError) as error:
            raise BoardError("INVALID_ARGUMENT", "Execution receipt is not valid JSON") from error
        if receipt is None:
            raise BoardError("RECEIPT_MISSING", "Execution receipt is missing")
        validate_execution_report(receipt["report"])
        return self._receive_execution_receipt(attempt["attempt_id"], digest, actor=params)

    def _receive_execution_receipt(self, attempt_id: str, digest: str, *, actor: dict | None = None,
                                   node_archive: dict | None = None) -> dict:
        """Receive validated immutable bytes, without importing their result."""
        with self.db.write() as connection:
            attempt = (self._verify_attempt_actor(connection, actor) if actor is not None
                       else self._attempt_row(connection, attempt_id))
            if actor is None:
                self._require_effective_attempt(connection, attempt)
            if node_archive is not None:
                dispatch = self._require_node_binding(connection, attempt, node_archive)
                if (dispatch["receipt_sha256"], dispatch["archive_sha256"]) != (digest, node_archive["archiveSha256"]):
                    self.update_attempt_dispatch(connection, attempt_id, dispatch_state="accepted",
                                                 current_call_id=dispatch["current_call_id"], receipt_sha256=digest,
                                                 archive_sha256=node_archive["archiveSha256"])
            if attempt["execution_state"] == "finished":
                raise BoardError("ATTEMPT_FINISHED", "This attempt is already finished")
            received = connection.execute(
                "SELECT sha256 FROM attempt_received_receipts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if received is not None:
                if received["sha256"] != digest:
                    raise BoardError("CONFLICT", "This attempt already received a different receipt")
                return {"received": True}
            connection.execute("INSERT INTO attempt_received_receipts VALUES(?,?)", (attempt_id, digest))
            # The transition settles the connection reason, probe flag and wait
            # in the same statement that starts finalization.
            self._transition_attempt(connection, attempt, "finalizing")
            connection.execute("DELETE FROM execution_issues WHERE attempt_id=? AND stage='connection'", (attempt_id,))
            self._append_event(connection, "execution.received", task_id=attempt["task_id"], attempt_id=attempt_id)
            head = self._head_of(connection)
        self._notify(head)
        return {"received": True}

    def finalize_execution_receipt(self, attempt_id: str, receipt: dict, evidence: dict, *, archive_members=None, projected_report=None) -> dict:
        """The caller proved the execution root and native boundary stopped."""
        from ...protocol.execution import REFUSED

        report = receipt["report"]
        params = {**(projected_report if projected_report is not None else report),
                  "attemptId": attempt_id, "shutdownConfirmed": True}
        evidence = {**evidence, "receiptShutdownConfirmed": report.get("shutdownConfirmed", False)}
        node_archive = "archiveSha256" in evidence or archive_members is not None
        if node_archive:
            if evidence.get("kind") != "execution-node" or archive_members is None:
                raise BoardError("NODE_ARCHIVE_BINDING", "Finalization requires verified node archive members and proof")
            if tuple(receipt[key] for key in ("taskId", "attemptId", "generation")) != (
                    evidence["taskId"], attempt_id, evidence["generation"]):
                raise BoardError("NODE_ARCHIVE_BINDING", "Receipt does not name the finalizing attempt")
            params["logPaths"] = {
                name: archive_members[source]["location"]
                for name, source in (report.get("logPaths") or {}).items()
                if isinstance(source, str) and source in archive_members
            } if isinstance(report.get("logPaths"), dict) else {}
        try:
            if node_archive:
                validate_execution_report(report, interrupted=evidence["archiveKind"] == "interrupted")
                facts = (report.get("result") or {}).get("interruptionEvidence")
                if evidence["archiveKind"] == "interrupted" and (
                        facts != {"kind": evidence["execution"]}
                        or report["status"] != ("cancelled" if evidence["cancelRequested"] else "failed")):
                    raise BoardError("NODE_STOP_BINDING", "Interrupted receipt disagrees with the node stop observation")
            return self.execution_result(params, stop_evidence=evidence, archive_members=archive_members)
        except BoardError as error:
            if error.code not in REFUSED:
                raise
            # Keep the report's diagnostic facts, but publish no artifact from
            # an import that failed. The receipt remains unchanged on disk.
            request = {key: params.get(key) for key in (
                "result", "exitCode", "signal", "logPaths", "runtimeIdentity", "terminationReason")}
            result = params.get("result")
            request.update(attemptId=attempt_id, status="failed", shutdownConfirmed=True, artifacts=[],
                result={**(result if isinstance(result, dict) else {}),
                        "microTaskError": {"code": error.code, "message": error.message}},
                error=f"Execution result refused: {error.code}: {error.message}")
            if error.code == "INVALID_ARGUMENT":
                request["terminationReason"] = None
            elif request["terminationReason"] == "wrap-up":
                request["terminationReason"] = "forced-stop"
            return self._commit_execution_result(request,
                seal_stash=self.workflow.collect_result_stash_facts(params), completion_evidence=evidence)

    def execution_result(self, params: dict, *, stop_evidence: dict, archive_members=None) -> dict:
        """Import a service-owned report after receipt validation or interruption."""
        status = params["status"]
        result = params.get("result")
        artifacts = params.get("artifacts", [])
        shutdown_confirmed = params.get("shutdownConfirmed", False)
        exit_code, signal_name = params.get("exitCode"), params.get("signal")
        termination_reason = params.get("terminationReason")
        error_text, log_paths = params.get("error"), params.get("logPaths")
        attempt_id_param = params["attemptId"]
        # Hashing a large artifact inside BEGIN IMMEDIATE would block progress, cancel
        # and other result writers for its whole duration, so the files are
        # validated and hashed first, outside any transaction.
        verified_artifacts = self._verify_artifacts(artifacts, archive_members=archive_members)
        # A micro-task turn's sealed output manifest is verified outside the transaction
        # too; a manifest that cannot be verified fails the attempt honestly instead
        # of publishing an unverified success.
        output_record = self.workflow.precheck_result(params)
        # The seal-side shared-stash observation of this attempt's repository is
        # read here, outside the result transaction; the turn's pinned fact binds
        # it below. A failed or partial seal keeps the same honest collection.
        seal_stash = self.workflow.collect_result_stash_facts(params)
        request = {
            "attemptId": attempt_id_param,
            "status": status,
            "result": result,
            "artifacts": verified_artifacts,
            "shutdownConfirmed": shutdown_confirmed,
            "exitCode": exit_code,
            "signal": signal_name,
            "error": error_text,
            "logPaths": log_paths,
            "runtimeIdentity": params.get("runtimeIdentity"),
            "terminationReason": termination_reason,
        }
        return self._commit_execution_result(
            request, seal_stash=seal_stash,
            completion_evidence=stop_evidence, output_record=output_record)

    def _require_node_binding(self, connection, attempt, fact):
        binding = self._node_attempt_binding(connection, attempt)
        dispatch = self.attempt_dispatch(connection, attempt["attempt_id"])
        ledger = connection.execute("SELECT ledger_id FROM execution_nodes WHERE node_id=?", (binding["nodeId"],)).fetchone()
        if (any(fact.get(key) != value for key, value in binding.items())
                or ledger["ledger_id"] is None or fact.get("ledgerId") != ledger["ledger_id"]
                or dispatch is None or fact.get("requestSha256") != dispatch["request_sha256"]):
            raise BoardError("NODE_ARCHIVE_BINDING", "Execution node facts do not bind the authoritative dispatch")
        return dispatch

    def _require_node_settlement(self, connection, attempt, evidence):
        dispatch = self._require_node_binding(connection, attempt, evidence)
        if (evidence.get("kind") != "execution-node" or evidence.get("stopped") is not True
                or dispatch["dispatch_state"] != "accepted"):
            raise BoardError("NODE_STOP_BINDING", "Settlement requires an accepted dispatch with proven stop")
        if "archiveSha256" not in evidence:
            if (evidence.get("status") != "tombstoned" or evidence.get("execution") not in ("tombstoned", "spawn-not-started")
                    or dispatch["archive_sha256"] is not None or dispatch["receipt_sha256"] is not None
                    or attempt["identity_confirmed_at"] is not None):
                raise BoardError("NODE_STOP_BINDING", "Unstarted cancellation requires an empty dispatch tombstone")
            if ((evidence.get("stopInitiator") == "node-owner")
                    != (evidence.get("terminationReason") == "node-owner-stop")):
                raise BoardError("NODE_STOP_BINDING", "Node owner tombstone has inconsistent stop facts")
            return
        received = connection.execute("SELECT sha256 FROM attempt_received_receipts WHERE attempt_id=?",
                                      (attempt["attempt_id"],)).fetchone()
        if (attempt["execution_state"] != "finalizing" or received is None
                or evidence.get("receiptSha256") != received["sha256"]
                or evidence.get("receiptSha256") != dispatch["receipt_sha256"]
                or evidence["archiveSha256"] != dispatch["archive_sha256"]):
            raise BoardError("NODE_ARCHIVE_BINDING", "Finalization no longer matches the received receipt and archive")
        if (evidence.get("archiveKind") not in ("normal", "interrupted")
                or evidence.get("execution") not in ("identity-absent", "boot-changed", "job-empty",
                                                     "spawn-unpublished", "spawn-failed", "launch-material-invalid")):
            raise BoardError("NODE_STOP_BINDING", "Archive does not carry usable execution stop evidence")
        owner = evidence.get("stopInitiator") == "node-owner"
        owner_reason = evidence.get("terminationReason") == "node-owner-stop"
        if owner_reason != (owner and evidence["archiveKind"] == "interrupted"):
            raise BoardError("NODE_STOP_BINDING", "Node owner stop does not match the interrupted archive")

    def require_archive_cleanup(self, binding, archive_sha256):
        with self.db.read() as connection:
            attempt = self._attempt_row(connection, binding["attemptId"])
            row = connection.execute("SELECT detail_json FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                     (attempt["attempt_id"],)).fetchone()
            if row is None or not attempt["shutdown_confirmed"] or attempt["execution_state"] != "finished":
                raise BoardError("NODE_STOP_BINDING", "Archive cleanup requires committed execution shutdown")
            evidence = json.loads(row["detail_json"])
            dispatch = self._require_node_binding(connection, attempt, evidence)
            if (binding != self._node_attempt_binding(connection, attempt) or evidence.get("stopped") is not True
                    or archive_sha256 != evidence.get("archiveSha256") or archive_sha256 != dispatch["archive_sha256"]
                    or evidence.get("receiptSha256") != dispatch["receipt_sha256"]):
                raise BoardError("NODE_ARCHIVE_BINDING", "Cleanup archive does not match the committed settlement")

    def shutdown_needs_settlement(self, connection: sqlite3.Connection, attempt: sqlite3.Row) -> bool:
        """Only the effective attempt of an unsettled task may settle the task."""
        return bool(connection.execute(
            "SELECT 1 FROM tasks t LEFT JOIN workflow_runs r ON r.run_id=t.task_id"
            " WHERE t.task_id=? AND t.state NOT IN ('queued','completed','interrupted','cancelled')"
            " AND (r.state IS NULL OR r.state NOT IN ('accepted','cancelled'))"
            " AND COALESCE(t.active_attempt_id,(SELECT attempt_id FROM attempts"
            " WHERE task_id=t.task_id ORDER BY generation DESC LIMIT 1))=?",
            (attempt["task_id"], attempt["attempt_id"]),
        ).fetchone())

    def _record_execution_shutdown(self, connection, attempt, evidence, *, receipt_confirmed, now, historical=False):
        attempt_id = attempt["attempt_id"]
        proof = {"receiptShutdownConfirmed": receipt_confirmed, **evidence}
        if historical:
            proof["historicalAttempt"] = True
        connection.execute("INSERT INTO attempt_shutdown_evidence VALUES(?,?,?,?)",
                           (attempt_id, proof["kind"], canonical_json(proof), now))
        self._append_event(connection, "execution.shutdown_confirmed", task_id=attempt["task_id"],
                           attempt_id=attempt_id, payload={"evidence": proof},
                           activity=not historical, wake_owned=not historical)

    def _clear_execution_receipt_and_issues(self, connection, attempt_id):
        connection.execute("DELETE FROM attempt_received_receipts WHERE attempt_id=?", (attempt_id,))
        connection.execute("DELETE FROM execution_issues WHERE attempt_id=? AND stage IN ('connection','shutdown','recovery')",
                           (attempt_id,))

    def confirm_execution_shutdown(self, attempt_id: str, evidence: dict) -> dict:
        """Supplement a committed result with its later native-stop proof."""
        from ..evaluation.native_observations import persist

        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            payload = json.loads(attempt["result_json"])
            if not self.shutdown_needs_settlement(connection, attempt):
                task = self._task_row(connection, {"runId": attempt["task_id"]})
                duplicate = bool(attempt["shutdown_confirmed"])
                if not duplicate:
                    now = self.now()
                    self._record_execution_shutdown(connection, attempt, evidence,
                                                    receipt_confirmed=payload["shutdownConfirmed"], now=now,
                                                    historical=True)
                    connection.execute(
                        "UPDATE attempts SET execution_state='finished',shutdown_confirmed=1,result_json=?,"
                        " finished_at=COALESCE(finished_at,?),cleanup_pending=1,connection_reason=NULL,"
                        " probe_unknown=0,waiting_reason=NULL,updated_at=?,revision=revision+1"
                        " WHERE attempt_id=?",
                        (canonical_json({**payload, "shutdownConfirmed": True}), now, now, attempt_id),
                    )
                    self._clear_execution_receipt_and_issues(connection, attempt_id)
                    self._release_claims(connection, attempt_id)
                    connection.execute("UPDATE attempt_interruptions SET state='settled',seal_error=NULL WHERE attempt_id=?",
                                       (attempt_id,))
                    # The original result already contributed any provider rejection.
                    # Only a newly confirmed success can change the native observation.
                    if payload["status"] == "ok":
                        persist(connection, attempt, None, status="ok", shutdown_confirmed=True, now=now)
                    attempt = self._attempt_row(connection, attempt_id)
                response = {"attempt": self._attempt_view(connection, attempt), "task": self._decorate(connection, task),
                            "duplicate": duplicate, "committed": True}
                head = self._head_of(connection)
            else:
                response = None
        if response is not None:
            self._notify(head)
            return response
        # Interruption settlement built this report inside the service. The new
        # native-stop proof can now bind its safely sealed partial output.
        params = {**payload, "shutdownConfirmed": True, "attemptId": attempt_id}
        stop_output = {key: evidence[key] for key in ("partialWorkspaceSeal", "workspaceSealError") if key in evidence}
        output_record = self.workflow.precheck_result({**params, "result": {**(payload["result"] or {}), **stop_output}})
        request = {key: params[key] for key in (
            "attemptId", "status", "result", "artifacts", "shutdownConfirmed", "exitCode", "signal",
            "error", "logPaths", "runtimeIdentity", "terminationReason")}
        return self._commit_execution_result(
            request,
            seal_stash=self.workflow.collect_result_stash_facts(params), shutdown_evidence=evidence,
            output_record=output_record)

    def _commit_execution_result(self, request: dict, *, seal_stash, shutdown_evidence: dict | None = None,
                                 completion_evidence: dict | None = None, output_record: dict | None = None) -> dict:
        # Normalize the imported projection once for every entry path and replay.
        from ...protocol.usage import normalize_token_usage
        imported = request["result"]
        if isinstance(imported, dict):
            normalized = dict(imported)
            if "tokenUsage" in imported:
                normalized["tokenUsage"] = normalize_token_usage(imported["tokenUsage"])
            if "inputFailure" in imported:
                failure = normalize_input_failure(imported["inputFailure"])
                if failure is None:
                    raise BoardError("INVALID_ARGUMENT", "The inputFailure facts are invalid")
                normalized["inputFailure"] = failure
            if normalized.get("code") == INPUT_REJECTED and "inputFailure" not in normalized:
                raise BoardError("INVALID_ARGUMENT", "An input rejection requires inputFailure")
            if normalized.get("code") == INPUT_REJECTED:
                failure = normalized["inputFailure"]
                if (request["status"] != "failed" or failure["stage"] == "native-admission"
                        and (not is_input_too_large(failure) or failure["nativeRequestSent"] is not True)):
                    raise BoardError("INVALID_ARGUMENT", "An input rejection requires failed admission evidence")
            request = {**request, "result": normalized}
        status, result = request["status"], request["result"]
        verified_artifacts = request["artifacts"]
        shutdown_confirmed = request["shutdownConfirmed"]
        exit_code, signal_name = request["exitCode"], request["signal"]
        error_text, log_paths = request["error"], request["logPaths"]
        termination_reason = request["terminationReason"]
        attempt_id_param = request["attemptId"]
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id_param)
            if (completion_evidence or {}).get("kind") == "execution-node":
                self._require_node_settlement(connection, attempt, completion_evidence)
            node_owner_stop = termination_reason == "node-owner-stop"
            if node_owner_stop:
                proof = completion_evidence or {}
                interrupted = proof.get("archiveKind") == "interrupted" or proof.get("status") == "tombstoned"
                if (status != "cancelled" or completion_evidence is None
                        or not interrupted or proof.get("stopInitiator") != "node-owner"
                        or proof.get("terminationReason") != "node-owner-stop"
                        or proof.get("cancelRequested") is not True):
                    raise BoardError("NODE_STOP_BINDING", "Node owner stop requires a bound interrupted cancellation")
            elif ((completion_evidence or {}).get("stopInitiator") == "node-owner"
                  and ((completion_evidence or {}).get("archiveKind") == "interrupted"
                       or (completion_evidence or {}).get("status") == "tombstoned")):
                raise BoardError("NODE_STOP_BINDING", "Interrupted node owner stop requires its cancelled receipt")
            if isinstance(result, dict) and isinstance(result.get("inputFailure"), dict):
                harness = attempt["model_harness"] or attempt["adapter"]
                if result["inputFailure"]["harness"]["name"] != harness:
                    raise BoardError("INVALID_ARGUMENT", "inputFailure harness does not match the execution")
            self._require_effective_attempt(connection, attempt)
            if attempt["execution_state"] == "finished" and attempt["result_json"] is None:
                raise BoardError("ATTEMPT_FINISHED", "This execution was released before process creation")
            if termination_reason == "deadline" and attempt["adapter"] != "decision":
                raise BoardError("INVALID_ARGUMENT", "deadline is reserved for a Router model response wait", field="terminationReason")
            if termination_reason in ("wrap-up", "grace-expired") and attempt["grace_deadline"] is None:
                raise BoardError("INVALID_ARGUMENT", "Wrap-up requires a durable grace deadline",
                                 field="terminationReason")
            if termination_reason == "pause":
                if attempt["stop_purpose"] != "pause":
                    raise BoardError("INVALID_ARGUMENT", "pause requires a durable console pause", field="terminationReason")
            if termination_reason == "console-stop" and attempt["stop_initiator"] != "console":
                raise BoardError("INVALID_ARGUMENT", "console-stop requires a durable console stop",
                                 field="terminationReason")
            if attempt["result_json"] is not None and shutdown_evidence is None:
                previous = json.loads(attempt["result_json"])
                if self._same_result(previous, request):
                    task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
                    return {
                        "attempt": self._attempt_view(connection, attempt),
                        "task": self._decorate(connection, task),
                        "duplicate": True,
                        "committed": True,
                    }
                raise BoardError(
                    "CONFLICT",
                    "This attempt already committed a different result; a terminal attempt is immutable. A replay "
                    "must repeat the identical status, result, artifacts, shutdown evidence, exit code and error.",
                    attemptId=attempt["attempt_id"],
                )
            if shutdown_evidence is not None:
                if attempt["shutdown_confirmed"]:
                    task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
                    return {"attempt": self._attempt_view(connection, attempt), "task": self._decorate(connection, task),
                            "duplicate": True, "committed": True}
                # Neither a new command nor a new result is submitted here. This
                # transaction supplements the original committed receipt only.
                previous = json.loads(attempt["result_json"])
                if not self._same_result(previous, {**request, "shutdownConfirmed": False}):
                    raise BoardError("CONFLICT", "Shutdown proof may not change the committed result")
            now = self.now()
            for artifact in verified_artifacts:
                connection.execute(
                    "INSERT OR IGNORE INTO artifacts(artifact_id, task_id, attempt_id, kind, location, content_hash,"
                    " size_bytes, verified, created_at) VALUES(?,?,?,?,?,?,?,1,?)",
                    (
                        str(uuid.uuid4()),
                        attempt["task_id"],
                        attempt["attempt_id"],
                        artifact["kind"],
                        artifact["location"],
                        artifact["contentHash"],
                        artifact["sizeBytes"],
                        now,
                    ),
                )
            payload = {
                "status": status,
                "result": result,
                "error": error_text,
                "exitCode": exit_code,
                "signal": signal_name,
                "shutdownConfirmed": shutdown_confirmed,
                "logPaths": log_paths,
                "runtimeIdentity": request["runtimeIdentity"],
                "terminationReason": termination_reason,
                "artifacts": verified_artifacts,
                "completedAt": now,
            }
            if shutdown_evidence is not None:
                payload = {**previous, "shutdownConfirmed": True}
            proof = shutdown_evidence or completion_evidence
            if proof is not None and shutdown_confirmed:
                receipt_confirmed = previous["shutdownConfirmed"] if shutdown_evidence is not None else request["shutdownConfirmed"]
                self._record_execution_shutdown(connection, attempt, proof, receipt_confirmed=receipt_confirmed, now=now)
            self._validate_attempt_transition(
                connection, attempt, "finished" if shutdown_confirmed else "uncertain")
            if shutdown_confirmed:
                self._clear_execution_receipt_and_issues(connection, attempt_id_param)
                if shutdown_evidence is not None and attempt["execution_state"] == "finished":
                    connection.execute("UPDATE attempts SET cleanup_pending=1 WHERE attempt_id=?", (attempt_id_param,))
            task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
            micro_task = self.workflow._run_optional(connection, task["task_id"])
            cancel_requested = attempt["cancel_requested_at"] is not None or task["state"] == "cancelling"
            if not shutdown_confirmed and (cancel_requested or attempt["stop_initiator"] is not None or status == "cancelled"):
                task_state = "reconciliation-needed"
            elif status == "cancelled" and shutdown_confirmed:
                task_state = "interrupted" if micro_task is not None else "cancelled"
            elif status == "ok" and shutdown_confirmed:
                # A completion that beat a cancel request is the one legal durable
                # outcome; the race is recorded rather than re-labelled. A micro-task
                # yield with a validated structured outcome requeues the same logical
                # task instead of pretending the original micro task completed.
                micro_task_yield = (
                    micro_task is not None
                    and self.workflow.yield_disposition(result) is not None
                )
                # A normal yielded turn is not a completed micro task that can beat a
                # cancellation. Preserve its raw receipt, but do not requeue it.
                task_state = ("interrupted" if cancel_requested else "queued") if micro_task_yield else "completed"
            elif status == "ok" and not shutdown_confirmed:
                task_state = "reconciliation-needed"
            else:
                task_state = "failed"
            # The state and the committed result land in one constrained
            # statement: an unconfirmed result leaves the attempt uncertain
            # naming no connection reason and holding no probe flag or wait,
            # exactly like a finished one.
            cursor = connection.execute(
                "UPDATE attempts SET execution_state=?, result_json=?, result_form=COALESCE(result_form,'current-report-v2'),"
                " shutdown_confirmed=?, runtime_identity=COALESCE(?, runtime_identity),"
                " stop_initiator=CASE WHEN ? THEN 'node-owner' ELSE COALESCE(stop_initiator,?) END,"
                " stop_purpose=CASE WHEN ? THEN 'end' ELSE stop_purpose END,"
                " cancel_requested_at=CASE WHEN ? THEN COALESCE(cancel_requested_at,?) ELSE cancel_requested_at END,"
                " finished_at=?, connection_reason=NULL,"
                " probe_unknown=0, waiting_reason=NULL, updated_at=?, revision=revision+1"
                " WHERE attempt_id=? AND revision=?",
                (
                    "finished" if shutdown_confirmed else "uncertain",
                    canonical_json(payload),
                    1 if shutdown_confirmed else 0,
                    request["runtimeIdentity"],
                    int(node_owner_stop),
                    "unknown" if (termination_reason == "unknown-stop"
                                  or (shutdown_evidence or {}).get("terminationReason") == "unknown-stop") else None,
                    int(node_owner_stop),
                    int(node_owner_stop),
                    now,
                    now,
                    now,
                    attempt["attempt_id"],
                    attempt["revision"],
                ),
            )
            if cursor.rowcount != 1:
                raise BoardError("REVISION_CONFLICT", "The attempt changed concurrently; re-read it and retry")
            from ..evaluation.native_observations import persist
            persist_result = ({**result, "providerRejection": None}
                              if isinstance(result, dict) and result.get("code") == INPUT_REJECTED
                              else result)
            persist(connection, attempt, persist_result, status=status,
                    shutdown_confirmed=shutdown_confirmed, now=now)
            self._transition_task(connection, task, task_state)
            connection.execute(
                "UPDATE tasks SET active_attempt_id=NULL, queue_reason=NULL WHERE task_id=?",
                (attempt["task_id"],),
            )
            if shutdown_confirmed:
                # Resources are released only when the owned process session is
                # confirmed gone. A cancelled or failed attempt whose shutdown is
                # unconfirmed keeps its claims retained: a replacement must not
                # touch resources a survivor may still be writing.
                self._release_claims(connection, attempt["attempt_id"])
            else:
                self._retain_claims(connection, attempt["attempt_id"])
            self._append_event(
                connection,
                "task.completed" if task_state == "completed" else f"task.{task_state}",
                task_id=attempt["task_id"],
                attempt_id=attempt["attempt_id"],
                revision=task["revision"] + 1,
                payload={
                    "status": status,
                    "taskState": task_state,
                    "shutdownConfirmed": shutdown_confirmed,
                    "artifacts": verified_artifacts,
                    "cancelRaced": bool(cancel_requested and task_state == "completed"),
                },
            )
            attempt_row = connection.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
            task_row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
            response = {
                "attempt": self._attempt_view(connection, attempt_row),
                "duplicate": False,
                "committed": True,
            }
            # Completion-to-decision publication happens *inside this transaction*: a
            # recommendation, its retained proposal and the evaluation revision it may
            # publish commit with the attempt result, never as a side effect of a read.
            if (completion_evidence or {}).get("archiveKind") == "interrupted" or (completion_evidence or {}).get("status") == "tombstoned":
                self.decisions.fence_attempt(connection, attempt=attempt_row,
                    reason=make_reason("interrupted-before-delivery"), now=now)
            decision = self.decisions.complete(
                connection,
                task=task_row,
                attempt=attempt_row,
                status=status,
                result=result,
                shutdown_confirmed=shutdown_confirmed,
                error=error_text,
                now=now,
            )
            if decision is not None:
                response["decision"] = decision
                if decision.get("preflightFallback"):
                    task_row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone()
            # The turn outcome, boundary request and workspace seal commit with
            # the attempt that produced them.
            settlement_payload = payload
            if shutdown_evidence is not None:
                stop_output = {key: shutdown_evidence[key] for key in ("partialWorkspaceSeal", "workspaceSealError")
                               if key in shutdown_evidence}
                if stop_output:
                    settlement_payload = {**payload, "result": {**(payload["result"] or {}), **stop_output}}
            micro_task = self.workflow.settle_turn(
                connection,
                task=task_row,
                attempt=attempt_row,
                payload=settlement_payload,
                task_state=task_state,
                now=now,
                seal_stash=seal_stash,
                output_record=output_record,
            )
            if micro_task is not None:
                response["workflow"] = micro_task
                task_row = self._task_row(connection, {"runId": task["task_id"]})
            response.update(task=self._decorate(connection, task_row), taskState=task_row["state"])
            if shutdown_confirmed:
                connection.execute("UPDATE attempt_interruptions SET state='settled',seal_error=NULL WHERE attempt_id=?",
                                   (attempt_id_param,))
            head = self._head_of(connection)
        self._notify(head)
        return response

    def record_execution_deadline(self, attempt_id: str, reason: str) -> dict:
        """Persist the external force deadline independently of endpoint delivery."""
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            if attempt["force_requested_at"] is not None or attempt["execution_state"] == "finished":
                return {"forceRequestedAt": attempt["force_requested_at"], "forceReason": attempt["force_reason"]}
            now = self.now()
            connection.execute("UPDATE attempts SET cancel_requested_at=COALESCE(cancel_requested_at,?),"
                               "force_requested_at=?,force_reason=?,stop_initiator=COALESCE(stop_initiator,'service'),"
                               "updated_at=?,revision=revision+1 WHERE attempt_id=?", (now, now, reason, now, attempt_id))
            self._append_event(connection, "execution.deadline", task_id=attempt["task_id"],
                               attempt_id=attempt_id, payload={"reason": reason})
            head = self._head_of(connection)
        self._notify(head)
        return {"forceRequestedAt": now, "forceReason": reason}

    def record_execution_issue(self, attempt_id: str, stage: str, error) -> None:
        """Retain a visible failure on one execution, deduplicated by stage and cause."""
        self._record_runtime_issue(stage, error, attempt_id=attempt_id)

    def execution_finished(self, attempt_id: str) -> bool:
        with self.db.read() as connection:
            return self._attempt_row(connection, attempt_id)["execution_state"] == "finished"

    @staticmethod
    def _cleanup_updates_activity(connection, attempt_id: str) -> bool:
        # Confirmation records whether this cleanup belongs to historical work.
        # The proof survives a restart between confirmation and material removal.
        return connection.execute(
            "SELECT 1 FROM attempt_shutdown_evidence WHERE attempt_id=?"
            " AND json_extract(detail_json,'$.historicalAttempt')=1", (attempt_id,),
        ).fetchone() is None

    def complete_execution_cleanup(self, attempt_id: str) -> None:
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            if not attempt["cleanup_pending"]:
                return
            connection.execute("UPDATE attempts SET cleanup_pending=0 WHERE attempt_id=?", (attempt_id,))
            for stage in ("node-stop", "node-reconciliation"):
                self._clear_execution_issue(connection, attempt_id, stage)
            activity = self._cleanup_updates_activity(connection, attempt_id)
            self._append_event(connection, "execution.materials_cleaned", task_id=attempt["task_id"],
                               attempt_id=attempt_id, payload={}, activity=activity, wake_owned=activity)
            head = self._head_of(connection)
        self._notify(head)

    def has_pending_cleanup(self, node_id: str) -> bool:
        with self.db.read() as connection:
            return connection.execute(
                "SELECT 1 FROM attempts WHERE node_id=? AND cleanup_pending=1 LIMIT 1",
                (node_id,),
            ).fetchone() is not None

    def record_service_issue(self, stage: str, error) -> None:
        self._record_runtime_issue(stage, error)

    def service_issues(self) -> list[dict]:
        with self.db.read() as connection:
            return [{"stage": row["stage"], "code": row["code"], "message": row["message"],
                     "observedAt": row["observed_at"]}
                    for row in connection.execute("SELECT * FROM service_issues ORDER BY stage")]

    def clear_service_issue(self, stage: str) -> None:
        with self.db.read() as connection:
            if connection.execute("SELECT 1 FROM service_issues WHERE stage=?", (stage,)).fetchone() is None:
                return
        with self.db.write() as connection:
            removed = connection.execute("DELETE FROM service_issues WHERE stage=?", (stage,)).rowcount
            if not removed:
                return
            self._append_event(connection, "service.issue_resolved", payload={"stage": stage})
            head = self._head_of(connection)
        self._notify(head)

    def clear_execution_issue(self, attempt_id: str, stage: str) -> None:
        with self.db.write() as connection:
            if not self._clear_execution_issue(connection, attempt_id, stage):
                return
            head = self._head_of(connection)
        self._notify(head)

    def _clear_execution_issue(self, connection, attempt_id: str, stage: str) -> bool:
        removed = connection.execute("DELETE FROM execution_issues WHERE attempt_id=? AND stage=?",
                                     (attempt_id, stage)).rowcount
        if not removed:
            return False
        task_id = self._attempt_row(connection, attempt_id)["task_id"]
        activity = (stage not in ('endpoint-cleanup', 'credential-cleanup')
                    or self._cleanup_updates_activity(connection, attempt_id))
        self._append_event(connection, "execution.issue_resolved", task_id=task_id, attempt_id=attempt_id,
                           payload={"stage": stage}, activity=activity, wake_owned=activity)
        return True

    def _record_runtime_issue(self, stage: str, error, *, attempt_id: str | None = None) -> None:
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id) if attempt_id is not None else None
            if not self._write_runtime_issue(connection, stage, error, attempt=attempt, now=self.now()):
                return
            head = self._head_of(connection)
        self._notify(head)

    def _write_runtime_issue(self, connection, stage: str, error, *, attempt, now: str) -> bool:
        code = error.code if isinstance(error, BoardError) else type(error).__name__
        message = (error.message if isinstance(error, BoardError) else str(error))[:4000]
        attempt_id = attempt['attempt_id'] if attempt is not None else None
        if attempt is not None:
            state = attempt['execution_state']
            if (stage == 'connection' and state in ('finalizing', 'finished')
                    or stage == 'node-stop' and state == 'finished'):
                return False
        table = 'execution_issues' if attempt is not None else 'service_issues'
        selector = 'attempt_id=? AND stage=?' if attempt is not None else 'stage=?'
        keys = (attempt_id, stage) if attempt is not None else (stage,)
        previous = connection.execute(f'SELECT * FROM {table} WHERE {selector}', keys).fetchone()
        if previous is not None:
            if (previous['code'], previous['message']) == (code, message):
                return False
            transient = ("NODE_RECONNECT_BACKOFF", "NODE_CONNECT_PENDING")
            if (code in transient and previous['code'] not in transient
                    and (stage in ("node-reconciliation", "node-stop")
                         or stage.startswith(("reconnection", "catalog-sync", "node-stop:")))):
                return False
        task_id = attempt['task_id'] if attempt is not None else None
        kind = 'execution.issue' if attempt is not None else 'service.issue'
        activity = (attempt_id is None or stage not in ('endpoint-cleanup', 'credential-cleanup')
                    or self._cleanup_updates_activity(connection, attempt_id))
        seq = self._append_event(connection, kind if previous is None else kind + '_updated',
                                 task_id=task_id, attempt_id=attempt_id, wake_owned=False, activity=activity,
                                 payload={'stage': stage, 'code': code, 'message': message})
        occurrence = seq if previous is None else previous['occurrence_seq']
        if attempt is not None:
            connection.execute('INSERT INTO execution_issues VALUES(?,?,?,?,?,?) ON CONFLICT(attempt_id,stage)'
                               ' DO UPDATE SET code=excluded.code,message=excluded.message,observed_at=excluded.observed_at',
                               (attempt_id, stage, code, message, now, occurrence))
        else:
            connection.execute('INSERT INTO service_issues VALUES(?,?,?,?,?) ON CONFLICT(stage)'
                               ' DO UPDATE SET code=excluded.code,message=excluded.message,observed_at=excluded.observed_at',
                               (stage, code, message, now, occurrence))
        if previous is None and activity:
            self.workflow.owned_event(connection, task_id=task_id, kind=kind, seq=seq, now=now)
        return True

    def release_execution(self, attempt_id: str, *, reason: str, stop_evidence=None) -> dict:
        """Release a dispatch with evidence that its execution never started."""
        release_reason = {"code": reason, "params": {}}
        seal_stash = self.workflow.collect_result_stash_facts({"attemptId": attempt_id})
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            self._require_effective_attempt(connection, attempt)
            if attempt["execution_state"] == "finished":
                task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
                return {"task": self._task_view(task), "released": True}
            if attempt["identity_confirmed_at"] is not None:
                raise BoardError("CONFLICT", "An acknowledged execution must be settled from process evidence")
            if (stop_evidence or {}).get("kind") == "execution-node":
                self._require_node_settlement(connection, attempt, stop_evidence)
            node_owner_stop = (stop_evidence or {}).get("terminationReason") == "node-owner-stop"
            now = self.now()
            if (stop_evidence or {}).get("kind") == "board-input-not-dispatched":
                dispatch = self.attempt_dispatch(connection, attempt_id)
                if reason == "workspace-retired":
                    if dispatch is None or dispatch["dispatch_state"] != "inflight-unknown":
                        raise BoardError("CONFLICT", "A workspace retirement must answer an in-flight dispatch")
                    self.update_attempt_dispatch(connection, attempt_id, dispatch_state="pending-unstarted")
                    allocation = json.loads(dispatch["input_ref_json"]).get("allocationId")
                    connection.execute(
                        "UPDATE remote_managed_workspaces SET state='cleaned',cleared_at=?"
                        " WHERE workspace_id=? AND node_id=? AND state!='cleaned'"
                        " AND (node_ledger_id IS NULL OR node_ledger_id=?)",
                        (now, allocation, attempt["node_id"], stop_evidence["ledgerId"]),
                    )
                elif (dispatch is None or dispatch["dispatch_state"] not in ("preparing-input", "pending-unstarted")
                      or not (attempt["cancel_requested_at"] or attempt["force_requested_at"])):
                    raise BoardError("CONFLICT", "Only a cancelled, unsent dispatch can be released locally")
            self._transition_attempt(connection, attempt, "finished")
            connection.execute(
                "UPDATE attempts SET finished_at=?, updated_at=?, shutdown_confirmed=1,"
                " stop_initiator=CASE WHEN ? THEN 'node-owner' ELSE stop_initiator END,"
                " stop_purpose=CASE WHEN ? THEN 'end' ELSE stop_purpose END,"
                " cancel_requested_at=CASE WHEN ? THEN COALESCE(cancel_requested_at,?) ELSE cancel_requested_at END,"
                " revision=revision+1 WHERE attempt_id=?",
                (now, now, int(node_owner_stop), int(node_owner_stop), int(node_owner_stop), now,
                 attempt["attempt_id"]),
            )
            proof = stop_evidence or {"kind": "process-not-created"}
            connection.execute("INSERT INTO attempt_shutdown_evidence VALUES(?,?,?,?)",
                (attempt_id, proof["kind"], canonical_json({**proof, "receiptShutdownConfirmed": None}), now))
            task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
            micro_task = self.workflow._run_optional(connection, task["task_id"])
            cancelled = (task["state"] == "cancelling" or attempt["cancel_requested_at"] is not None
                         or attempt["force_requested_at"] is not None or node_owner_stop
                         or micro_task is not None and micro_task["state"] == "interrupted")
            stopped_state = "interrupted" if micro_task is not None else "cancelled"
            self._transition_task(connection, task, stopped_state if cancelled else "failed")
            connection.execute(
                "UPDATE tasks SET active_attempt_id=NULL, queue_reason=NULL, updated_at=? WHERE task_id=?",
                (now, attempt["task_id"]),
            )
            self._release_claims(connection, attempt["attempt_id"])
            self._append_event(
                connection,
                "attempt.released",
                task_id=attempt["task_id"],
                attempt_id=attempt["attempt_id"],
                revision=task["revision"] + 1,
                payload={
                    "reason": release_reason,
                    "releaseEvidence": "processCreated=false",
                    "previousState": attempt["execution_state"],
                },
            )
            task_row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
            # An attempt released before its adapter ran means the decision never
            # reached a model: it fails honestly and releases its reader or writer.
            self.decisions.released(connection, task=task_row, reason=release_reason, now=now)
            released_attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt["attempt_id"],)
            ).fetchone()
            self.workflow.attempt_released(
                connection, task=task_row, attempt=released_attempt, now=now,
                seal_stash=seal_stash,
            )
            task_row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
            head = self._head_of(connection)
        self._notify(head)
        if stop_evidence is None:
            self.complete_execution_cleanup(attempt_id)
        return {"task": self._task_view(task_row), "released": True}

    # -- messages ------------------------------------------------------------
    def _message_post(self, task_id: str, inquiry_id: str, question: str) -> dict:
        """Retain the validated question admitted by inquire."""
        from ..tasks.workflow import current_scope

        scope = current_scope() or {}
        author_role = author_id = None
        if scope.get("kind") == "console":
            author_role, author_id = "console", scope["sessionId"]
        elif scope.get("kind") == "agent" and scope["delegationAuthority"]:
            author_role, author_id = "lead", scope["credentialId"]
        payload_hash = sha256_text(question)
        question_bytes = len(question.encode("utf-8"))
        with self.db.write() as connection:
            task = connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            existing = connection.execute(
                "SELECT * FROM messages WHERE task_id=? AND inquiry_id=?", (task["task_id"], inquiry_id)
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise BoardError(
                        "CONFLICT",
                        "inquiryId already belongs to a different question; repeat the identical text to read it back",
                        inquiryId=inquiry_id,
                    )
                response = {"message": self._message_view(existing), "duplicate": True}
                head = self._head_of(connection)
            else:
                count = connection.execute(
                    "SELECT COUNT(*) AS count FROM messages WHERE task_id=?", (task["task_id"],)
                ).fetchone()["count"]
                if int(count) >= schemas.MAX_INQUIRIES_PER_RUN:
                    raise BoardError(
                        "TOO_MANY_INQUIRIES",
                        f"At most {schemas.MAX_INQUIRIES_PER_RUN} inquiries are retained per run",
                        inquiryId=inquiry_id,
                    )
                attempt = self._selected_attempt(connection, task)
                now = self.now()
                active = task["state"] in ("running", "cancelling") and attempt is not None and attempt["execution_state"] != "finished"
                state = "queued" if active else "unavailable"
                reason_code = (None if active else "inquiry-root-turn-ended"
                               if attempt is not None and attempt["execution_state"] == "finished"
                               else "inquiry-no-live-agent")
                message_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO messages(message_id, task_id, attempt_id, inquiry_id, direction, author_role, author_id,"
                    " body, payload_hash, state, reason_code, reason_params_json, created_at, updated_at, revision)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                    (
                        message_id,
                        task["task_id"],
                        attempt["attempt_id"] if attempt else None,
                        inquiry_id,
                        "question",
                        author_role,
                        author_id,
                        question,
                        payload_hash,
                        state,
                        reason_code,
                        "{}" if reason_code else None,
                        now,
                        now,
                    ),
                )
                self._append_event(
                    connection,
                    "message.posted",
                    task_id=task["task_id"],
                    attempt_id=attempt["attempt_id"] if attempt else None,
                    revision=task["revision"],
                    payload={"inquiryId": inquiry_id, "state": state, "questionBytes": question_bytes},
                )
                row = connection.execute("SELECT * FROM messages WHERE message_id=?", (message_id,)).fetchone()
                response = {"message": self._message_view(row), "duplicate": False}
                head = self._head_of(connection)
        self._notify(head)
        return response

    def _message_update(self, task_id: str, inquiry_id: str, *, actor: str,
                        state: str | None = None, reason: dict | None = None,
                        delivery: dict | None = None, answer: dict | None = None) -> dict:
        """Apply the service's normalized delivery and answer facts."""
        with self.db.write() as connection:
            row = connection.execute("SELECT * FROM messages WHERE task_id=? AND inquiry_id=?",
                                     (task_id, inquiry_id)).fetchone()
            updated = self._update_message(connection, row, actor=actor, state=state, reason=reason,
                                           delivery=delivery, answer=answer)
            head = self._head_of(connection)
        self._notify(head)
        return {"message": self._message_view(updated)}

    def _update_message(self, connection, row, *, actor: str, state: str | None = None,
                        reason: dict | None = None, delivery: dict | None = None, answer: dict | None = None):
        """Write a changed value once, inside its caller's business transaction."""
        current = self._message_view(row)
        candidate = dict(current)
        answered = current["answer"] is not None
        terminal = current["state"] in ("answered", "discarded", "unavailable")
        if state is not None and not terminal:
            candidate["state"] = state
        if reason is not None and current["state"] != "answered":
            candidate["reason"] = reason
        if delivery is not None:
            candidate["delivery"] = {**(current["delivery"] or {}), **delivery}
        if answer is not None and not answered:
            candidate["answer"] = answer
            candidate["state"] = "answered"
        if candidate["state"] not in ("delivered", "unavailable"):
            candidate["reason"] = None
        if candidate == current:
            return row
        now = self.now()
        connection.execute(
            "UPDATE messages SET state=?, reason_code=?, reason_params_json=?, delivery_json=?, answer_json=?,"
            " updated_at=?, revision=revision+1 WHERE message_id=?",
            (candidate["state"], candidate["reason"]["code"] if candidate["reason"] else None,
             canonical_json(candidate["reason"]["params"]) if candidate["reason"] else None,
             canonical_json(candidate["delivery"]) if candidate["delivery"] else None,
             canonical_json(candidate["answer"]) if candidate["answer"] else None, now, row["message_id"]),
        )
        task = connection.execute("SELECT revision FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        self._append_event(connection, "message.updated", task_id=row["task_id"], attempt_id=row["attempt_id"],
            revision=task["revision"], payload={"inquiryId": row["inquiry_id"], "state": candidate["state"],
                "actor": {"role": "service" if actor == "attempt-finished" else "bridge", "id": actor}})
        return connection.execute("SELECT * FROM messages WHERE message_id=?", (row["message_id"],)).fetchone()

    def message_get(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"runId", "requestId", "inquiryId", "messageId"}, "message.get")
        with self.db.read() as connection:
            if params.get("inquiryId"):
                task = self._task_row(connection, params)
                row = connection.execute(
                    "SELECT * FROM messages WHERE task_id=? AND inquiry_id=?", (task["task_id"], params["inquiryId"])
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM messages WHERE message_id=?", (schemas.required_string(params, "messageId", max_length=128),)
                ).fetchone()
            if row is None:
                raise BoardError("NOT_FOUND", "Unknown inquiryId or messageId")
            return {"message": self._message_view(row)}

    def message_list(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"runId", "state", "limit"}, "message.list")
        limit = schemas.optional_int(params, "limit", 50, 1, 200)
        clauses, values = [], []
        if params.get("runId"):
            task = None
            with self.db.read() as connection:
                task = self._task_row(connection, params)
            clauses.append("task_id = ?")
            values.append(task["task_id"])
        state = params.get("state")
        if state is not None:
            if state not in MESSAGE_STATES:
                raise BoardError("INVALID_ARGUMENT", "Unknown message state filter")
            clauses.append("state = ?")
            values.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read() as connection:
            rows = connection.execute(
                f"SELECT * FROM messages {where} ORDER BY created_at DESC LIMIT ?", (*values, limit)
            ).fetchall()
            head = self._head_of(connection)
        return {"messages": [self._message_view(row) for row in rows], "cursor": head}

    # -- artifacts -----------------------------------------------------------
    def artifact_list(self, params: dict) -> dict:
        schemas.reject_unknown(params, {"runId", "attemptId"}, "artifact.list")
        with self.db.read() as connection:
            if params.get("attemptId"):
                rows = connection.execute(
                    "SELECT * FROM artifacts WHERE attempt_id=? ORDER BY created_at", (params["attemptId"],)
                ).fetchall()
            else:
                task = self._task_row(connection, params)
                rows = connection.execute(
                    "SELECT * FROM artifacts WHERE task_id=? ORDER BY created_at", (task["task_id"],)
                ).fetchall()
            results = connection.execute(
                "SELECT * FROM workflow_artifacts WHERE kind='result' AND "
                + ('attempt_id=?' if params.get('attemptId') else 'run_id=?') + ' ORDER BY rowid',
                (params.get('attemptId') or task['task_id'],)).fetchall()
            return {"artifacts": [self._artifact_view(row) for row in rows]
                    + [self.workflow._artifact_view(row, connection=connection) for row in results]}

    # -- recovery ------------------------------------------------------------
    @staticmethod
    def _process_identity(connection, attempt_id: str) -> dict | None:
        from ..tasks.interruption import read_identity
        return read_identity(connection, attempt_id)

    @staticmethod
    def _record_process_identity(connection, attempt_id: str, record: dict) -> None:
        from ..tasks.interruption import record_identity
        record_identity(connection, attempt_id, record)

    def recover_executions(self, attempt_id: str, *, stopped_evidence: dict) -> list[dict]:
        from ..tasks.interruption import recover

        with self._recovery_lock:
            return recover(self, attempt_id=attempt_id, stopped_evidence=stopped_evidence)

    def execution_connection(self, attempt_id: str, *, connected: bool) -> bool:
        """Project an authenticated long call, or the absence of one, without settling work."""
        head = 0
        with self.db.write() as connection:
            attempt = self._attempt_row(connection, attempt_id)
            if attempt["execution_state"] in ("finalizing", "finished") or attempt["result_json"] is not None:
                return False
            self._require_effective_attempt(connection, attempt)
            now = self.now()
            if connected:
                if attempt["execution_state"] != "uncertain":
                    return True
                self._transition_attempt(connection, attempt, "executing")
                connection.execute("UPDATE attempts SET ownership='owned' WHERE attempt_id=?", (attempt_id,))
                connection.execute(
                    "UPDATE resource_claims SET state='held' WHERE attempt_id=? AND state IN ('held','retained')",
                    (attempt_id,))
                connection.execute(
                    "UPDATE tasks SET updated_at=? WHERE task_id=? AND state IN ('running','cancelling')",
                    (now, attempt["task_id"]))
                self._append_event(connection, "execution.connected",
                                   task_id=attempt["task_id"], attempt_id=attempt_id)
            elif (attempt["execution_state"], attempt["ownership"], attempt["connection_reason"]) != (
                    "uncertain", "uncertain", UNKNOWN_QUEUE_REASON):
                if attempt["execution_state"] == "uncertain":
                    # The first failed probe of an attempt the restart already
                    # marked uncertain: the connection itself is now the unknown
                    # fact, advanced under the same optimistic lock.
                    cursor = connection.execute(
                        "UPDATE attempts SET connection_reason=?, ownership='uncertain', updated_at=?,"
                        " revision=revision+1 WHERE attempt_id=? AND revision=?",
                        (UNKNOWN_QUEUE_REASON, now, attempt_id, attempt["revision"]))
                    if cursor.rowcount != 1:
                        raise BoardError("REVISION_CONFLICT", "The attempt changed concurrently; re-read it and retry")
                else:
                    self._transition_attempt(connection, attempt, "uncertain", connection_reason=UNKNOWN_QUEUE_REASON)
                    connection.execute("UPDATE attempts SET ownership='uncertain' WHERE attempt_id=?", (attempt_id,))
                connection.execute(
                    "UPDATE resource_claims SET state='retained' WHERE attempt_id=? AND state IN ('held','retained')",
                    (attempt_id,))
                connection.execute(
                    "UPDATE tasks SET updated_at=? WHERE task_id=? AND state IN ('running','cancelling')",
                    (now, attempt["task_id"]))
                self._append_event(connection, "execution.unknown",
                                   task_id=attempt["task_id"], attempt_id=attempt_id)
            else:
                return True
            head = self._head_of(connection)
        self._notify(head)
        return True

    def reconcile_startup(self) -> dict:
        """Make pre-restart in-flight attempts uncertain.

        It keeps resource claims until the scheduler authenticates a new long call
        or identity recovery proves shutdown. The execution may still submit its result.
        """
        summary = {"uncertain": 0, "retained": 0}
        with self.db.write() as connection:
            now = self.now()
            rows = connection.execute(
                "SELECT * FROM attempts WHERE execution_state IN ('starting','executing')"
            ).fetchall()
            for attempt in rows:
                self._transition_attempt(connection, attempt, "uncertain",
                                         connection_reason=UNCERTAIN_QUEUE_REASON)
                connection.execute("UPDATE attempts SET ownership='uncertain' WHERE attempt_id=?",
                                   (attempt["attempt_id"],))
                self._retain_claims(connection, attempt["attempt_id"])
                summary["uncertain"] += 1
                task = connection.execute("SELECT revision FROM tasks WHERE task_id=?", (attempt["task_id"],)).fetchone()
                connection.execute(
                    "UPDATE tasks SET updated_at=? WHERE task_id=? AND state IN ('running','cancelling')",
                    (now, attempt["task_id"]))
                self._append_event(
                    connection,
                    "attempt.uncertain",
                    task_id=attempt["task_id"],
                    attempt_id=attempt["attempt_id"],
                    revision=task["revision"],
                )
            summary["retained"] = int(
                connection.execute(
                    "SELECT COUNT(*) AS count FROM resource_claims WHERE state='retained'"
                ).fetchone()["count"]
            )
            head = self._head_of(connection)
        if summary["uncertain"] or head:
            self._notify(head)
        summary["interrupted"] = 0
        return summary

    def resource_claims(self, *, states: tuple[str, ...] = ("held", "retained")) -> list[dict]:
        """Public view of the reservations that block a replacement attempt."""
        markers = ",".join("?" for _ in states)
        with self.db.read() as connection:
            rows = connection.execute(
                f"SELECT * FROM resource_claims WHERE state IN ({markers}) ORDER BY created_at", states
            ).fetchall()
        return [
            {
                "claimId": row["claim_id"],
                "taskId": row["task_id"],
                "attemptId": row["attempt_id"],
                "resource": row["resource"],
                "kind": row["kind"],
                "state": row["state"],
                "createdAt": row["created_at"],
            }
            for row in rows
        ]

    def autonomous_tasks(self) -> list[dict[str, str]]:
        with self.db.read() as connection:
            return autonomous_tasks(connection)

    def active_work(self) -> dict:
        with self.db.read() as connection:
            attempts = connection.execute(
                "SELECT a.*, t.state AS task_state, t.cwd AS cwd, t.request_id AS request_id FROM attempts a"
                f" JOIN tasks t ON t.task_id = a.task_id WHERE {self.UNRESOLVED_SQL.replace('execution_state', 'a.execution_state').replace('result_json', 'a.result_json').replace('shutdown_confirmed', 'a.shutdown_confirmed')}"
                " ORDER BY a.created_at"
            ).fetchall()
            queued = connection.execute("SELECT * FROM tasks WHERE state='queued' ORDER BY created_at").fetchall()
            return {
                "attempts": [
                    project_historical_paths(connection, row["task_id"], {
                        **self._attempt_view(connection, row, include_result=False),
                        "taskState": row["task_state"],
                        "cwd": row["cwd"],
                        "requestId": row["request_id"],
                    })
                    for row in attempts
                ],
                "queuedTasks": [project_historical_paths(connection, row["task_id"], self._task_view(row))
                                for row in queued],
            }

    def count_tasks(self) -> int:
        with self.db.read() as connection:
            return int(connection.execute("SELECT COUNT(*) AS count FROM tasks").fetchone()["count"])

    def integrity(self) -> dict:
        with self.db.read() as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
            version = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        return {
            "integrity": integrity,
            "foreignKeyViolations": len(foreign_keys),
            "schemaVersion": int(version),
        }


def _constant_time_equal(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(left or "", right or "")


def _file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with native_path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
