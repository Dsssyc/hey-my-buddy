"""Reconcile Blackboard admission and result facts with their owning Execution Nodes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import tarfile
import threading
import time
import uuid

from c_two import error as rpc_error

from ..tasks.workspace_bindings import historical_remote_cwd
from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...private_dirs import attempt_root, ensure_private_dir, cleanup_attempt_credentials, session_record_path
from ...private_files import open_read, read_bytes
from ...protocol.execution import RECEIPT, fsync_json, read_execution_receipt
from ...protocol.node_control import node_transport_failed
from ...protocol.remote_redaction import redact_remote_report
from ...protocol.node_client import (
    private_node_path, publish_node_artifact, stream_transfer_timeout, unpack_execution_archive,
)
from ..tasks.interruption import attempt_private_adapter


_UNSENT_DISPATCH_STATES = ("preparing-input", "pending-unstarted")


def _auth_denied(error):
    if isinstance(error, rpc_error.AdmissionDenied):
        return True
    if isinstance(error, BoardError):
        return (error.code in {"NODE_AUTH_FAILED", "FORBIDDEN"}
                or str(error.details.get("transportCode")) == "724")
    return isinstance(error, rpc_error.CCBaseError) and str(getattr(error, "code", "")) == "724"


class NodeScheduler:
    """Maintain independent reconciliation, hint and stop loops for each node."""

    REMOTE_JOIN_SECONDS = 2

    def __init__(self, service, nodes, *, live_registry):
        self.service = service
        self.nodes = nodes
        self.live_registry = live_registry
        self._workers = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="execution-node-pool", daemon=True)

    def start(self):
        self._thread.start()

    def wake(self, task_ids=None):
        self._wake.set()
        with self._lock:
            workers = tuple(self._workers.values())
        for worker in workers:
            worker.wake()
            worker.request_stops()

    def _run(self):
        while not self._stopping.is_set():
            self._wake.clear()
            desired = {}
            for node_id in self.nodes.active_ids():
                try:
                    desired[node_id] = self.nodes.get(node_id, require_relay=False)
                except BoardError:
                    continue
            detaching = []
            with self._lock:
                for node_id, worker in list(self._workers.items()):
                    if desired.get(node_id) is not worker.node and not worker.detached:
                        detaching.append(worker)
                    if worker.detached and not worker.reconciling:
                        del self._workers[node_id]
                for node_id, handle in desired.items():
                    if node_id not in self._workers:
                        worker = ExecutionScheduler(self.service, handle, live_registry=self.live_registry)
                        self._workers[node_id] = worker
                        worker.start()
            for worker in detaching:
                worker.detach()
            if detaching:
                self._wake.set()
            self._wake.wait(ExecutionScheduler.TICK_SECONDS)

    def request_catalog_sync(self, node_id=None):
        self._wake.set()
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            if node_id is None or worker.node.node_id == node_id:
                worker._auth_revoked.clear()
                worker._next_catalog_sync = 0.0
                worker._catalog_check.set()
                worker.wake()

    def auth_revoked_node_ids(self):
        with self._lock:
            return sorted(node_id for node_id, worker in self._workers.items()
                          if not worker.detached and worker._auth_revoked.is_set())

    def send_pending_stops(self):
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            worker.request_stops()
        # Even a zero-drain service stop offers the local Node its committed
        # cancellation intent. Remote forwarding runs independently of this wait.
        for worker in workers:
            if worker.node.is_local:
                worker.stops_forwarded.wait(timeout=3)

    def stop(self):
        self._stopping.set()
        self._wake.set()
        if self._thread.ident is not None:
            self._thread.join()
        with self._lock:
            workers = tuple(self._workers.values())
        for worker in workers:
            worker.detach(clear_issue=False)
        # Workers can publish Board changes while leaving a tick. Joining
        # outside the pool lock lets those callbacks finish before teardown.
        for worker in workers:
            if worker.node.is_local:
                worker.join()
        deadline = time.monotonic() + self.REMOTE_JOIN_SECONDS
        for worker in workers:
            if not worker.node.is_local:
                worker.join(timeout=max(0, deadline - time.monotonic()))


class ExecutionScheduler:
    TICK_SECONDS = 0.5
    STOP_GRACE_SECONDS = 8.0
    NODE_INFO_SECONDS = 60.0
    CATALOG_SYNC_SECONDS = 30.0

    def __init__(self, service, node, *, live_registry):
        self.service = service
        self.store = service.store
        self.node = node
        self.client = node.client
        self.live_registry = live_registry
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._stop_wake = threading.Event()
        self.stops_forwarded = threading.Event()
        self._next_node_info = 0.0
        self._catalog_check = threading.Event()
        self._last_catalog_digest = None
        self._next_catalog_sync = 0.0
        self._auth_revoked = threading.Event()
        self._channels = {}
        self._stops_sent = {}
        self._thread = threading.Thread(target=self._run, name=f"execution-reconcile:{node.node_id}", daemon=True)
        self._hints = threading.Thread(target=self._listen, name=f"execution-hints:{node.node_id}", daemon=True)
        self._stops = threading.Thread(target=self._forward_stops, name=f"execution-stops:{node.node_id}",
                                       daemon=True)

    def start(self):
        self._hints.start()
        self._stops.start()
        self._thread.start()

    def wake(self):
        self._wake.set()

    def request_stops(self):
        self.stops_forwarded.clear()
        self._stop_wake.set()

    @property
    def detached(self):
        return self._stopping.is_set()

    @property
    def reconciling(self):
        return self._thread.is_alive() or self._stops.is_alive()

    def detach(self, *, clear_issue: bool = True):
        self._auth_revoked.clear()
        self._stopping.set()
        self.wake()
        self._stop_wake.set()
        if clear_issue:
            self.store.clear_service_issue(f"catalog-sync:{self.node.node_id}")

    def join(self, *, timeout=None):
        """Wait for Board work to finish. The client owns hint-stream closure."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in (self._thread, self._stops):
            if thread.ident is not None:
                thread.join(None if deadline is None else max(0, deadline - time.monotonic()))

    def _listen(self):
        while not self._stopping.is_set():
            try:
                self.client.next_change(self.node.node_id)
            except (BoardError, rpc_error.CCBaseError) as error:
                if not self.node.is_local and _auth_denied(error):
                    self._mark_auth_revoked()
                self._stopping.wait(self.CATALOG_SYNC_SECONDS if self._auth_revoked.is_set() else self.TICK_SECONDS)
            else:
                self._catalog_check.set()
                self.wake()

    def _run(self):
        stage = "reconnection" if self.node.is_local else f"reconnection:{self.node.node_id}"
        try:
            while not self._stopping.is_set():
                self._wake.clear()
                try:
                    self._reconcile()
                    if self._stopping.is_set():
                        break
                    self.store.clear_service_issue(stage)
                except (BoardError, rpc_error.CCBaseError, OSError, sqlite3.OperationalError) as error:
                    if not self._stopping.is_set():
                        if not self.node.is_local and _auth_denied(error):
                            self._mark_auth_revoked()
                            self.store.clear_service_issue(stage)
                        else:
                            self._issue(stage, error)
                if self._stopping.is_set():
                    break
                if not self.node.is_local:
                    try:
                        self._sync_catalog()
                    except (BoardError, rpc_error.CCBaseError, OSError, sqlite3.OperationalError,
                            ValueError, KeyError, tarfile.TarError) as error:
                        self._last_catalog_digest = None
                        if _auth_denied(error):
                            self._mark_auth_revoked()
                        else:
                            self._next_catalog_sync = time.monotonic() + (
                                self.CATALOG_SYNC_SECONDS if self._auth_revoked.is_set() else 1.0)
                        if not self._stopping.is_set() and not _auth_denied(error) and not self._lost_contact(error):
                            self._issue(f"catalog-sync:{self.node.node_id}", error)
                if self.node.is_local and self._admitting():
                    try:
                        self._admit_available()
                        self.store.clear_service_issue("admission")
                    except Exception as error:
                        self._issue("admission", error)
                self._wake.wait(self.TICK_SECONDS)
        finally:
            for attempt_id in tuple(self._channels):
                self._unbind(attempt_id)

    def _sync_catalog(self, *, force=False):
        """Compare the target's catalogDigest and pull its committed snapshot on drift."""
        from ..catalog import catalog_store
        if self.store.upgrading():
            return
        now = time.monotonic()
        forced = self._catalog_check.is_set()
        if not force and now < self._next_catalog_sync and (not forced or self._auth_revoked.is_set()):
            return
        self._next_catalog_sync = now + self.CATALOG_SYNC_SECONDS
        if forced:
            self._catalog_check.clear()
        try:
            info = self._node_info()
        except (BoardError, rpc_error.CCBaseError) as error:
            if not _auth_denied(error):
                raise
            self._mark_auth_revoked()
            return
        if not isinstance(info, dict):
            return
        self.store.clear_service_issue(f"catalog-sync:{self.node.node_id}")
        digest = info.get("catalogDigest")
        if not isinstance(digest, str):
            return
        if digest == self._last_catalog_digest:
            return
        generation = self.store.catalog_generation(self.node.node_id)
        try:
            snapshot = self.client.get_catalog_snapshot(self.node.binding)
        except (BoardError, rpc_error.CCBaseError) as error:
            if not _auth_denied(error):
                raise
            self._mark_auth_revoked()
            return
        applied = catalog_store.apply_remote_catalog_snapshot(
            self.store, self.node.node_id, snapshot, generation=generation)
        if applied:
            self._last_catalog_digest = snapshot["catalogDigest"]
        else:
            self._next_catalog_sync = now + self.TICK_SECONDS

    def _mark_auth_revoked(self):
        if not self._auth_revoked.is_set():
            self._auth_revoked.set()
            self._next_catalog_sync = time.monotonic() + self.CATALOG_SYNC_SECONDS
        self.store.clear_service_issue(f"catalog-sync:{self.node.node_id}")

    def _node_info(self):
        info = self.client.call("node_info", self.node.binding)
        self._auth_revoked.clear()
        return info

    def _issue(self, stage, error, *, attempt_id=None):
        try:
            if attempt_id is None:
                self.store.record_service_issue(stage, error)
            else:
                self.store.record_execution_issue(attempt_id, stage, error)
        except (BoardError, OSError, sqlite3.OperationalError):
            logging.exception("Could not record %s for execution %s: %s", stage, attempt_id, error)

    def _admitting(self):
        return not (self._stopping.is_set() or self.service.control.get("stopping")
                    or self.service.control.get("restart_requested")
                    or self.store.upgrading())

    def _admit_available(self):
        while self._admitting():
            try:
                result = self.service.admit_execution()
            except BoardError as error:
                if error.code == "CONFLICT":
                    return
                raise
            if result["claim"] is None:
                return
            # Admission commits before either this dispatch or a reattachment.
            if result["claim"]["attempt"]["nodeId"] == self.node.node_id:
                self._reconcile()

    def _forward_stops(self):
        # This thread can forward cancellation while reconciliation is pulling a
        # long archive stream. Reconciliation alone applies stop observations.
        while not self._stopping.is_set():
            self._stop_wake.clear()
            try:
                if not self.store.upgrading():
                    for row in self.store.dispatch_snapshots(self.node.node_id):
                        if self._stopping.is_set():
                            break
                        if row["dispatch_state"] in _UNSENT_DISPATCH_STATES:
                            continue
                        try:
                            reply = self._send_stop(row, self._binding(row), node_requested=True)
                            if reply is not None:
                                self.store.clear_execution_issue(row["attempt_id"], "node-stop")
                        except (BoardError, rpc_error.CCBaseError, OSError) as error:
                            self._issue("node-stop", error, attempt_id=row["attempt_id"])
            except (BoardError, OSError, sqlite3.OperationalError) as error:
                self._issue(f"node-stop:{self.node.node_id}", error)
            finally:
                if not self._stop_wake.is_set():
                    self.stops_forwarded.set()
            self._stop_wake.wait(self.TICK_SECONDS)

    def _binding(self, row):
        return self.node.binding | {"taskId": row["task_id"], "attemptId": row["attempt_id"],
                                    "generation": row["generation"]}

    def _update(self, attempt_id, state, **fields):
        with self.store.db.write() as connection:
            return self.store.update_attempt_dispatch(connection, attempt_id, dispatch_state=state, **fields)

    def _accept_dispatch(self, row, *, call_id):
        with self.store.db.write() as connection:
            if not self.node.is_local:
                allocation = json.loads(row["input_ref_json"])["allocationId"]
                ledger_id = self._pinned_ledger(row)
                connection.execute(
                    "UPDATE remote_managed_workspaces SET node_ledger_id=?"
                    " WHERE workspace_id=? AND node_id=? AND node_ledger_id IS NULL",
                    (ledger_id, allocation, row["node_id"]),
                )
                owner = connection.execute("SELECT node_ledger_id FROM remote_managed_workspaces WHERE workspace_id=?",
                                           (allocation,)).fetchone()
                if owner is not None and owner["node_ledger_id"] != ledger_id:
                    raise BoardError("NODE_LEDGER_MISMATCH", "Workspace dispatch belongs to another node ledger")
            self.store.update_attempt_dispatch(connection, row["attempt_id"], dispatch_state="accepted",
                                               current_call_id=call_id)

    def _reconcile(self):
        if self.store.upgrading():
            # The Node keeps accepting progress and results while the installer
            # fences the Blackboard. Import them after the fence is released.
            return
        node_id = self.node.node_id
        snapshots = self.store.dispatch_snapshots(node_id)
        dispatches = []
        for row in snapshots:
            if self._stopping.is_set() or self.service.control.get("restart_requested"):
                return
            if row["dispatch_state"] in _UNSENT_DISPATCH_STATES and (
                    row["cancel_requested_at"] or row["force_requested_at"] or row["execution_state"] == "finished"):
                self._reconcile_attempt(row)
            else:
                dispatches.append(row)
        if snapshots and not dispatches:
            return
        ledger_id = self.store.node_ledger_id(node_id)
        if ledger_id is None:
            if self._auth_revoked.is_set() and time.monotonic() < self._next_catalog_sync:
                return
            info = self._node_info()
            ledger_id = info["ledgerId"]
            self.store.bind_node_ledger(node_id, ledger_id)
            if not self.node.is_local:
                self.store.reconcile_node_name(node_id, info["nodeName"], ledger_id)
                self._next_node_info = time.monotonic() + self.NODE_INFO_SECONDS
        elif (dispatches and not self.node.is_local
                and (now := time.monotonic()) >= self._next_node_info):
            self._next_node_info = now + self.NODE_INFO_SECONDS
            try:
                info = self._node_info()
            except (BoardError, rpc_error.CCBaseError, OSError) as error:
                # Each dispatch's observation below owns its connection state.
                if not (self._lost_contact(error)
                        or isinstance(error, OSError)
                        or isinstance(error, rpc_error.CoreError) and error.category == "transport"
                        or isinstance(error, BoardError) and error.code in {"NODE_CONNECT_PENDING", "NODE_CALL_CAPACITY"}):
                    raise
            else:
                self.store.reconcile_node_name(node_id, info["nodeName"], info["ledgerId"])
        for row in dispatches:
            if self._stopping.is_set() or self.service.control.get("restart_requested"):
                return
            self._reconcile_attempt(row | {"ledger_id": ledger_id})

    def _reconcile_attempt(self, row):
        attempt_id = row["attempt_id"]
        try:
            self._observe(row)
            self.store.clear_execution_issue(attempt_id, "node-reconciliation")
        except (BoardError, rpc_error.CCBaseError, OSError, ValueError, KeyError,
                sqlite3.OperationalError, tarfile.TarError) as error:
            if self._stopping.is_set():
                return
            if not self.node.is_local and _auth_denied(error):
                self._mark_auth_revoked()
            elif not self.node.is_local and self._lost_contact(error):
                # A failed reply can follow a committed send from an unsent
                # snapshot. Use the current dispatch state to project the loss.
                with self.store.db.read() as connection:
                    dispatch = self.store.attempt_dispatch(connection, attempt_id)
                if dispatch is not None and dispatch["dispatch_state"] not in _UNSENT_DISPATCH_STATES:
                    self.store.execution_connection(attempt_id, connected=False)
            self._issue("node-reconciliation", error, attempt_id=attempt_id)

    @staticmethod
    def _lost_contact(error):
        if isinstance(error, rpc_error.CCBaseError):
            return node_transport_failed(error)
        return isinstance(error, BoardError) and error.code in {
            "C4_UNAVAILABLE", "NODE_CONTROL_UNAVAILABLE", "NODE_RECONNECT_BACKOFF", "NODE_CLIENT_CLOSED",
        }

    def _send_stop(self, row, binding, *, node_requested=False):
        if not row["cancel_requested_at"] and not row["force_requested_at"]:
            return None
        if row["execution_state"] == "finished":
            return None
        if node_requested and row["force_reason"] == "deadline":
            return None
        grace = row["grace_deadline"]
        now = datetime.now(timezone.utc)
        remaining = (datetime.fromisoformat(grace) - now).total_seconds() if grace else self.STOP_GRACE_SECONDS
        force = bool(row["force_requested_at"]) or remaining <= 0
        reason = row["force_reason"] or ("grace-expired" if force else "blackboard-cancel")
        initiator = row["stop_initiator"] or "service"
        if force and not row["force_requested_at"]:
            if row["stop_purpose"] == "pause":
                reason = "pause"
            self.store.record_execution_deadline(row["attempt_id"], reason)
        command = (force, grace, initiator, row["stop_purpose"])
        if node_requested and self._stops_sent.get(row["attempt_id"]) == command:
            return None
        fact = binding | {"ledgerId": self._pinned_ledger(row),
                          "force": force, "graceSeconds": max(0.0, remaining), "reason": reason,
                          "stopInitiator": initiator}
        if row["stop_purpose"] is not None:
            fact["stopPurpose"] = row["stop_purpose"]
        reply = self.client.call("cancel_attempt", fact)
        self._require_same_ledger(row, reply)
        if not reply["accepted"]:
            raise BoardError("NODE_STOP_REFUSED", "Execution Node did not accept cancellation")
        self._stops_sent[row["attempt_id"]] = command
        return reply

    def _observe(self, row):
        binding = self._binding(row)
        attempt_id = row["attempt_id"]
        state = row["dispatch_state"]
        if row["execution_state"] == "finished" and row["shutdown_confirmed"]:
            self._cleanup(row, binding)
            return

        if state in _UNSENT_DISPATCH_STATES and (row["cancel_requested_at"] or row["force_requested_at"]):
            self._release_unsent(row, binding)
            return

        if state == "preparing-input":
            self._prepare(row, binding)
            return

        if state in ("pending-unstarted", "busy-backoff"):
            cancelled = self._send_stop(row, binding) if state == "busy-backoff" else None
            if cancelled and cancelled.get("stopped"):
                self._settle_stop(row, binding, cancelled)
                return
            if not self._admitting() or cancelled:
                return
            if not self.node.is_local and self._auth_revoked.is_set():
                return
            if row["retry_after"] is None or datetime.fromisoformat(row["retry_after"]) <= datetime.now(timezone.utc):
                self._dispatch(row, binding)
            return

        if state == "inflight-unknown" and not self.node.is_local and self._auth_revoked.is_set() and time.monotonic() < self._next_catalog_sync:
            return
        observation = self.client.query_attempt(binding)
        self._require_same_ledger(row, observation)
        if any(observation.get(field) != value for field, value in binding.items()):
            raise BoardError("NODE_RESPONSE_BINDING", "Execution Node observation belongs to a different attempt")
        status = observation["status"]
        if status == "unknown":
            if state == "inflight-unknown":
                cancelled = self._send_stop(row, binding)
                if cancelled and cancelled.get("stopped"):
                    self._settle_stop(row, binding, cancelled)
                elif self._admitting() and not cancelled:
                    self._dispatch(row, binding)
                return
            raise BoardError("NODE_ATTEMPT_MISSING", "Execution Node lost an accepted attempt")
        digest = observation.get("requestSha256")
        if status != "tombstoned" and digest != row["request_sha256"]:
            raise BoardError("NODE_RESPONSE_BINDING", "Execution Node observation changed the request digest")
        if state != "accepted":
            if status == "tombstoned" and not digest:
                self._update(attempt_id, "accepted", current_call_id=row["current_call_id"])
            else:
                self._accept_dispatch(row, call_id=row["current_call_id"])
        if not row["force_requested_at"]:
            if observation.get("stopInitiator") == "deadline":
                self.store.record_execution_deadline(attempt_id, "deadline")
            elif observation.get("force"):
                initiator = row["stop_initiator"]
                reason = ("pause" if row["stop_purpose"] == "pause" else
                          "grace-expired" if row["grace_deadline"] else
                          f"{initiator}-stop" if initiator in ("console", "service") else "forced-stop")
                self.store.record_execution_deadline(attempt_id, reason)
        if row["execution_state"] not in ("finished", "finalizing"):
            self._project(row, binding, observation)
        if status == "archived":
            try:
                if not observation["stopped"]:
                    self._send_stop(row, binding, node_requested=observation.get("cancelRequested", False))
            finally:
                self._archive(row, binding, observation)
        elif status == "sealing":
            # Closing the native endpoint leaves committed inquiry facts on the
            # node until the archive has been imported.
            return
        elif observation["stopped"]:
            self._settle_stop(row, binding, observation)
        else:
            self._send_stop(row, binding, node_requested=observation.get("cancelRequested", False))

    @staticmethod
    def _pinned_ledger(row):
        if not row.get("ledger_id"):
            raise BoardError("NODE_LEDGER_UNBOUND", "Dispatch has no pinned execution node ledger")
        return row["ledger_id"]

    def _require_same_ledger(self, row, response):
        if response.get("ledgerId") != self._pinned_ledger(row):
            raise BoardError("NODE_LEDGER_MISMATCH", "Attempt observation has a different or missing node ledger identity")

    def _release_unsent(self, row, binding):
        self.store.release_execution(row["attempt_id"], reason="execution-process-not-created",
                                     stop_evidence={"kind": "board-input-not-dispatched"})
        self._cleanup(row, binding)
        self.wake()

    def _prepare(self, row, binding):
        from .portable_dispatch import package

        attempt_id = row["attempt_id"]
        if not self._admitting() or not self.store.node_is_active(row["node_id"]):
            return
        request, launch = package(self.store, self.client, binding)
        with self.store.db.write() as connection:
            attempt = self.store._attempt_row(connection, attempt_id)
            if attempt["cancel_requested_at"] or attempt["force_requested_at"]:
                self.wake()
                return
            if not self.store.node_is_active(row["node_id"], connection=connection):
                return
            connection.execute(
                "UPDATE attempt_dispatches SET request_sha256=?,input_ref_json=?,"
                " dispatch_state='pending-unstarted',updated_at=? WHERE attempt_id=? AND dispatch_state='preparing-input'",
                (request, canonical_json(launch), self.store.now(), attempt_id),
            )
        self.wake()

    def _dispatch(self, row, binding):
        node_id = row["node_id"]
        if not self.store.node_is_active(node_id):
            raise BoardError("NODE_REVOKED", "Execution node is not trusted", nodeId=node_id)
        attempt_id = row["attempt_id"]
        suffix = uuid.uuid4().hex
        call_id = f"{self.node.board_id}_{suffix}"
        ledger_id = self._pinned_ledger(row)
        launch = json.loads(row["input_ref_json"])
        fact = binding | launch | {
            "requestSha256": row["request_sha256"], "ledgerId": ledger_id}

        def commit():
            # Once this commits, loss of the reply or the service leaves the
            # same node responsible for answering whether the attempt started.
            with self.store.db.write() as connection:
                attempt = self.store._attempt_row(connection, attempt_id)
                if not self.store.node_is_active(attempt["node_id"], connection=connection):
                    raise BoardError("NODE_REVOKED", "Execution node is not trusted", nodeId=attempt["node_id"])
                dispatch = self.store.attempt_dispatch(connection, attempt_id)
                if (not self._admitting() or attempt["execution_state"] == "finished"
                        or dispatch["dispatch_state"] not in ("pending-unstarted", "busy-backoff", "inflight-unknown")):
                    return False
                if attempt["cancel_requested_at"] or attempt["force_requested_at"]:
                    self.wake()
                    return False
                if not self.node.is_local:
                    owner = connection.execute(
                        "SELECT node_ledger_id,state FROM remote_managed_workspaces WHERE workspace_id=? AND node_id=?",
                        (launch["allocationId"], node_id),
                    ).fetchone()
                    if owner is not None and (owner["state"] != "active"
                                              or owner["node_ledger_id"] not in (None, ledger_id)):
                        raise BoardError("NODE_WORKSPACE_UNAVAILABLE", "Workspace dispatch is fenced by its original allocation")
                self.store.update_attempt_dispatch(connection, attempt_id, dispatch_state="inflight-unknown",
                                                   current_call_id=call_id)
            return True

        reply = self.client.dispatch_attempt(fact, suffix=suffix, on_sending=commit)
        if reply is None:
            return
        if reply.get("errorCode") == "NODE_CAPACITY_BUSY":
            retry_after = datetime.now(timezone.utc) + timedelta(milliseconds=reply.get("retryAfterMs", 250))
            self._update(attempt_id, "busy-backoff", current_call_id=call_id, retry_after=retry_after.isoformat())
        elif reply.get("errorCode") == "NODE_WORKSPACE_RETIRED":
            # NodeControl checks the pinned ledger before admitting dispatch.
            self.store.release_execution(
                attempt_id, reason="workspace-retired",
                stop_evidence={"kind": "board-input-not-dispatched", "ledgerId": ledger_id},
            )
            self._cleanup(row, binding)
            self.wake()
        elif reply.get("errorCode") == "NODE_CANCEL_TOMBSTONE":
            self._update(attempt_id, "accepted", current_call_id=call_id)
        elif reply["status"] in ("accepted", "running", "archived", "sealing", "tombstoned"):
            self._accept_dispatch(row, call_id=call_id)
        else:
            raise BoardError(reply.get("errorCode", "NODE_DISPATCH_REFUSED"), "Execution Node refused dispatch")

    def _project(self, row, binding, observation):
        identity = observation["processIdentity"] if observation.get("identityConfirmed") else None
        data = observation.get("progress")
        endpoint = observation.get("liveEndpoint")
        unknown = observation.get("probeUnknown", False)
        self.store.project_node_progress(binding, identity=identity, data=data, endpoint=endpoint, probe_unknown=unknown,
                                         harness_probe_unknown=observation.get("harnessProbeUnknown", False))
        if endpoint and not unknown and not observation["stopped"] and row["attempt_id"] not in self._channels:
            from ..tasks.inquiry import NodeInquiryChannel

            channel = NodeInquiryChannel(self.node, binding, row["turn_id"])
            self._channels[row["attempt_id"]] = channel
            self.live_registry.bind(row["attempt_id"], channel)
        elif unknown:
            self._unbind(row["attempt_id"])

    def _unbind(self, attempt_id):
        channel = self._channels.pop(attempt_id, None)
        if channel is not None:
            self.live_registry.unbind(attempt_id, channel)

    def _archive(self, row, binding, observation):
        attempt_id = row["attempt_id"]
        archive_sha = observation["archiveSha256"]
        receipt_sha = observation["receiptSha256"]
        self.store.require_archive_attempt(binding, observation["requestSha256"])
        if row["archive_sha256"] not in (None, archive_sha) or row["receipt_sha256"] not in (None, receipt_sha):
            raise BoardError("NODE_ARCHIVE_MISMATCH", "Archive digest changed for this attempt")
        evidence = self.store.directory / "attempts" / row["task_id"] / attempt_id
        retained = ensure_private_dir(evidence / "node-result")
        receipt_directory = ensure_private_dir(attempt_root(self.store.directory, attempt_private_adapter(row),
                                                            row["task_id"], attempt_id))
        archive = binding | {key: observation[key] for key in (
            "requestSha256", "receiptSha256", "archiveSha256", "archiveKind", "ledgerId")}
        manifest = retained / "members.json"
        if row["archive_sha256"] is None:
            download = retained / "result.tar"
            self.client.pull_archive(
                binding | {"archiveSha256": archive_sha}, download,
                timeout=stream_transfer_timeout(observation.get("archiveBytes"), base_seconds=60.0),
            )
            try:
                members = unpack_execution_archive(download, retained, binding=binding,
                                                   request_sha256=row["request_sha256"], receipt_sha256=receipt_sha,
                                                   archive_kind=archive["archiveKind"], remote=not self.node.is_local)
                self._restore_evidence(row, retained, members)
                with open_read(retained / RECEIPT) as stream:
                    publish_node_artifact(stream, receipt_directory / RECEIPT, sha256=receipt_sha)
                fsync_json(manifest, {"archive": archive, "members": members}, immutable=True)
            finally:
                download.unlink(missing_ok=True)
        receipt = read_execution_receipt(receipt_directory, binding=binding, sha256=receipt_sha)
        local_manifest = decode_strict_json(read_bytes(manifest))
        if local_manifest["archive"] != archive:
            raise BoardError("NODE_ARCHIVE_BINDING", "Retained archive members belong to a different observation")
        self.store._receive_execution_receipt(attempt_id, receipt_sha, node_archive=archive)
        self._unbind(attempt_id)
        if observation["stopped"]:
            proof = archive | self._stop_evidence(binding, observation)
            members = {member["source"]: member | {"location": str(retained / member["path"])}
                       for member in local_manifest["members"] if member["source"] is not None}
            projected = None
            if not self.node.is_local:
                report = receipt["report"]
                if row["workspace_manifest_sha256"] is not None:
                    report = self._portable_result(row, binding, retained, report)
                with self.store.db.read() as connection:
                    cwd = historical_remote_cwd(connection, row["task_id"])
                projected = redact_remote_report(report, checkout_root=cwd)
            self.store.finalize_execution_receipt(attempt_id, receipt, proof, archive_members=members,
                                                  projected_report=projected)
            self._cleanup(row | {"archive_sha256": archive_sha}, binding)

    def _portable_result(self, row, binding, retained, report):
        from ...protocol.workspace_manifest import turn_manifest
        from .portable_result import project_report

        with self.store.db.read() as connection:
            turn = connection.execute("SELECT input_json FROM workflow_turns WHERE attempt_id=?",
                                      (row["attempt_id"],)).fetchone()
        turn_input = decode_strict_json(turn["input_json"])
        manifest = turn_manifest(self.store.directory, turn_input)
        return project_report(self.store.directory, manifest, binding, retained, report,
                              original_commit=turn_input["context"]["microTaskInputCommit"])

    def _restore_evidence(self, row, retained, members):
        directory = self.store.directory
        task_id, attempt_id = row["task_id"], row["attempt_id"]
        attempt = directory / "attempts" / task_id / attempt_id
        allowed = {attempt / name for name in ("inquiry.results.jsonl", "turn-output.json")}
        if row["session_group_id"] is not None:
            allowed.add(session_record_path(directory, row["session_group_id"], attempt_id))
        outputs = None
        if self.node.is_local and row["workspace_manifest_sha256"] is not None:
            output_id = hashlib.sha256(canonical_json([task_id, attempt_id]).encode()).hexdigest()
            outputs = directory / "workspaces" / row["workspace_id"] / "outputs" / output_id
        for member in members:
            relative = Path(member["path"])
            if relative.parts[0] != "board":
                continue
            destination = private_node_path(directory, str(Path(*relative.parts[1:])))
            if (destination in allowed or outputs is not None and destination.parent == outputs
                    and (destination.name == "output.json" or destination.suffix == ".patch")):
                with open_read(retained / relative) as stream:
                    publish_node_artifact(stream, destination, sha256=member["sha256"])

    @staticmethod
    def _stop_evidence(binding, observation):
        return binding | {"kind": "execution-node", "ledgerId": observation["ledgerId"],
                          "stopped": observation["stopped"], "cancelRequested": observation.get("cancelRequested", False),
                          "execution": observation.get("stopReason"), "exitCode": observation.get("exitCode"),
                          "stopInitiator": observation.get("stopInitiator"),
                          "terminationReason": observation.get("terminationReason")}

    def _settle_stop(self, row, binding, observation):
        status = observation["status"]
        if status != "tombstoned":
            raise BoardError("NODE_STOP_UNVERIFIED", "Execution Node did not supply usable stop evidence")
        if row["dispatch_state"] != "accepted":
            self._update(row["attempt_id"], "accepted", current_call_id=row["current_call_id"])
        settled = self.store.recover_executions(row["attempt_id"], stopped_evidence={
            **self._stop_evidence(binding, observation), "status": status, "requestSha256": row["request_sha256"]})
        if settled:
            self._cleanup(row, binding, tombstone=True)

    def _cleanup(self, row, binding, *, tombstone=False):
        attempt_id = row["attempt_id"]
        if row["archive_sha256"] is not None:
            self.store.require_archive_cleanup(binding, row["archive_sha256"])
            reply = self.client.call("cleanup_archive", binding | {"archiveSha256": row["archive_sha256"]})
            if not reply["accepted"]:
                raise BoardError("NODE_CLEANUP_REFUSED", "Execution Node did not confirm archive cleanup")
        elif tombstone or row["dispatch_state"] == "accepted" and row["execution_state"] == "finished":
            reply = self.client.call("cleanup_archive", binding)
            if not reply["accepted"]:
                raise BoardError("NODE_CLEANUP_REFUSED", "Execution Node did not confirm tombstone cleanup")
        cleanup_attempt_credentials(self.store.directory, attempt_private_adapter(row), row["task_id"], attempt_id)
        self.store.discard_node_input(binding, portable=not self.node.is_local)
        self._unbind(attempt_id)
        self._stops_sent.pop(attempt_id, None)
        if not self.node.is_local:
            self.client.forget_attempt(binding)
        self.store.complete_execution_cleanup(attempt_id)
