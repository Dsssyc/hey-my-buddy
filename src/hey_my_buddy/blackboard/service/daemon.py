"""Blackboard lifecycle and its connection to the local Execution Node."""
from __future__ import annotations

from ... import locking
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
import uuid

import c_two as cc
from c_two import error as rpc_error

from ...protocol import rpc_config
from ...install import launcher, runtime
from ..tasks import scheduling
from ...console.server import Console
from ...protocol.c4_relay import node_credential_path, read_private_json
from ...protocol.contracts import CONTROL_NAME, CONTRACT_VERSION, BuddyControl
from ...protocol.node_control import (
    BOARD_ID_METADATA, INPUT_BINDING_METADATA, MAX_CHUNK_BYTES, NODE_ID_METADATA, BoardInput,
    decode_envelope, encode_chunk, validate_input_binding, validate_node_identity,
)
from ..store.db import SCHEMA_VERSION, board_id, local_node, utc_now
from ...json_codec import canonical_json, decode_strict_json
from ...private_files import open_read, publish_bytes, read_text
from ...errors import BoardError
from .service import BoardService
from .execution_scheduler import NodeScheduler
from .live_registry import LiveRegistry
from .node_pool import NodePool
from .bridge_manager import BridgeManager
from ..store.store import BoardStore
from ...protocol.transport import LIFETIME_LOCKS, ServiceError, owner_held_message
from ...state_root import check_state_root, get_state_dir

DRAIN_SECONDS_DEFAULT = 10


def atomic_json(path: Path, value: dict) -> None:
    publish_bytes(path, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


class _BoardInput:
    def __init__(self, store, board_id, *, bridge_id):
        self.store = store
        self.board_id = board_id
        self.bridge_id = bridge_id

    def admit(self, context):
        metadata = context.metadata
        node_id = metadata.get(NODE_ID_METADATA)
        if metadata.get(BOARD_ID_METADATA) != self.board_id:
            return cc.AdmissionDecision.deny("board input credential refused")
        try:
            validate_node_identity(self.board_id, node_id)
            expected = read_private_json(node_credential_path(self.store.directory, node_id))["token"]
            supplied = metadata.get("token", "")
            if expected is None or not hmac.compare_digest(expected.encode(), supplied.encode()):
                return cc.AdmissionDecision.deny("board input credential refused")
            raw = metadata[INPUT_BINDING_METADATA]
            if len(raw) > 1024:
                raise ValueError("input binding exceeds its bound")
            fact = decode_strict_json(raw)
            validate_input_binding(fact, board_id=self.board_id, node_id=node_id)
            path = self.store.authorize_node_input(fact, bridge_id=self.bridge_id)
        except (KeyError, ValueError, OSError, BoardError):
            return cc.AdmissionDecision.deny("board input binding refused")
        return cc.AdmissionDecision.allow(extension=(fact, path))

    def pull_input(self, request):
        fact, path = cc.current_call_context().extension
        with request:
            if canonical_json(decode_envelope(request)) != canonical_json(fact):
                raise ValueError("input request differs from the admitted binding")
        with open_read(path) as stream:
            if os.fstat(stream.fileno()).st_size != fact["sizeBytes"]:
                raise BoardError("NODE_INPUT_MISMATCH", "Frozen input changed size")
            for seq, data in enumerate(iter(lambda: stream.read(MAX_CHUNK_BYTES), b"")):
                yield encode_chunk(seq, data)


class Daemon:
    def __init__(self, directory: Path, *, start_node, register_pairing_relay=None):
        self.directory = get_state_dir(directory)
        self.stopping = threading.Event()
        self._maintenance: threading.Thread | None = None
        self._reclamation = None
        self.started_at = utc_now()
        self.service_id = str(uuid.uuid4())
        self.token = secrets.token_urlsafe(32)
        self._admission_lock = threading.RLock()
        max_concurrent = _env_int("HMB_MAX_CONCURRENT", scheduling.TOTAL_CONCURRENCY_DEFAULT)
        minimum, maximum = launcher.LAUNCH_KEYS["HMB_MAX_CONCURRENT"]
        if not minimum <= max_concurrent <= maximum:
            raise BoardError("INVALID_ARGUMENT", f"HMB_MAX_CONCURRENT must be between {minimum} and {maximum}")
        self.store = BoardStore(self.directory, max_concurrent=max_concurrent)
        self.live_registry = LiveRegistry()
        try:
            runtime_identity = runtime.runtime_identity()
        except (OSError, ValueError) as error:
            raise BoardError('RUNTIME_IDENTITY_INVALID', 'Runtime identity could not be read', reason=str(error)) from error
        self.control = {
            "service_id": self.service_id,
            "contract_version": CONTRACT_VERSION,
            "protocol": 2,
            "schema_version": SCHEMA_VERSION,
            "stopping": False,
            "restart_requested": False,
            "runtime": runtime_identity,
        }
        self.console: Console | None = None
        self.lock_fds: list[int] = []
        self.endpoint_path = self.directory / "control.json"
        self.resume_path = self.directory / "restart.resume.json"
        self.stop_path = self.directory / "stop.request.json"
        self.scheduler: NodeScheduler | None = None
        self.node = None
        self.nodes = None
        self.start_node = start_node
        self.register_pairing_relay = register_pairing_relay
        self.bridges = None
        self.mesh = None
        self._network_lock = threading.RLock()

    def acquire_exclusive(self) -> None:
        for name in LIFETIME_LOCKS:
            from ...private_dirs import open_regular_fd
            fd = open_regular_fd(self.directory / name, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                locking.lock(fd, blocking=False)
            except BlockingIOError:
                os.close(fd)
                raise ServiceError("ALREADY_RUNNING", owner_held_message(), lock=name)
            self.lock_fds.append(fd)

    def _reclaim_storage(self) -> None:
        if self.store.upgrading():
            return
        from ..tasks.reclamation import Reclamation
        if self._reclamation is None:
            self._reclamation = Reclamation(self.store)
        self._reclamation.run(stopping=self.stopping.is_set)

    def _board_changed(self, task_ids) -> None:
        if self.scheduler is not None:
            self.scheduler.wake(task_ids)
        if self._reclamation is not None:
            self._reclamation.changed(task_ids)

    def service(self) -> BoardService:
        return BoardService(
            self.store, live_registry=self.live_registry, token=self.token, control=self.control,
            on_stop=self.on_stop, on_restart=self.on_restart,
            console_factory=self.on_console,
            automatic_discovery=True,
            admission_lock=self._admission_lock,
            node=self.node, nodes=self.nodes, network=self,
        )

    def run(self) -> int:
        self.directory = check_state_root(self.directory, create=True)
        self.control["rpc_profile"] = rpc_config.configure_server(self.directory)
        self.acquire_exclusive()
        try:
            self.store.initialize()
            with self.store.db.read() as connection:
                identity = board_id(connection)
                local = local_node(connection)
            self.node = self.start_node(self, identity, local)
            self.bridges = BridgeManager(self.directory, node_id=self.node.node_id, board_id=self.node.board_id,
                                         register_routes=self._register_relay_runtimes,
                                         retire_clients=lambda bridge_id: self.nodes.retire_bridge(bridge_id),
                                         references=self._bridge_references)
            self.nodes = NodePool(self.store, self.node, bridges=self.bridges)
            self.store.node_pool = self.nodes
            self.store.local_node = self.node
            from .mesh_pairing import MeshPairing
            self.mesh = MeshPairing(
                self.directory, node_id=self.node.node_id, board_id=self.node.board_id,
                node_name=lambda: self.node.runtime.name,
                local_info=lambda: self.node.call("node_info"),
                bridges=self.bridges,
                grant_inbound=self._grant_pairing_inbound,
                revoke_inbound=self.node.revoke_inbound,
                list_inbound=self.node.list_inbound_peers,
                verify_node=self._verify_pairing_node,
                commit_outbound=self._commit_pairing_node,
                conflict=self._pairing_conflict,
                upgrading=self.store.upgrading,
            )
            self.register_pairing_relay = self.mesh.register_relay
            service = self.service()
            self.node.bind_service(service)
            self.harnesses = service.harnesses
            self.bridges.start_all()
            self.scheduler = NodeScheduler(service, self.nodes, live_registry=self.live_registry)
            self.store.on_change = self._board_changed
            self.console = Console(self.store, service, runtime_identity=self.control["runtime"])
            self.console.start(issue_ticket=False)
            registration = cc.register(BuddyControl, service, name=CONTROL_NAME,
                                       concurrency=cc.ConcurrencyConfig(mode="parallel"))
            publisher = registration.publisher("board_changed")
            self.store.on_publish = publisher.publish
            self.control["active_subscribers"] = lambda: registration.active_subscribers
            self.resume_path.unlink(missing_ok=True)
            self.stop_path.unlink(missing_ok=True)
            atomic_json(self.endpoint_path, {
                "address": cc.server_address(), "token": self.token,
                "pid": os.getpid(), "protocol": 2,
                "contractVersion": CONTRACT_VERSION, "schemaVersion": SCHEMA_VERSION,
                "serviceId": self.service_id, "startedAt": self.started_at,
                "runtimeIdentity": self.control["runtime"],
            })
            self.scheduler.start()
            from ..tasks.reminders import Scheduler
            self._reminders = Scheduler(self.store)
            self._reminders.thread.start()
            from ..routing.maintenance import Scheduler as MaintenanceScheduler
            self.store.profile.recover_files()
            self._router_maintenance = MaintenanceScheduler(self.store)
            self._router_maintenance.thread.start()
            self._maintenance = threading.Thread(target=self._maintain, name="workspace-maintenance", daemon=True)
            self._maintenance.start()
            self.stopping.wait()
            return 0
        finally:
            self.cleanup()

    def _register_relay_input(self, url, ipc_root, *, bridge_id):
        relay_runtime = cc.Runtime(inherit_env=False)
        try:
            if ipc_root is not None:
                relay_runtime.set_local_endpoint(root=ipc_root)
            relay_runtime.set_relay_anchor(url)
            resource = _BoardInput(self.store, self.node.board_id, bridge_id=bridge_id)
            input_route = f"hmb-board-input-{self.node.board_id}"

            relay_runtime.set_server(admission_hook=resource.admit, max_payload_size=2 * MAX_CHUNK_BYTES,
                                     outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
            relay_runtime.register(BoardInput, resource, name=input_route,
                                   concurrency=cc.ConcurrencyConfig(mode="parallel"))
        except BaseException:
            relay_runtime.shutdown(timeout=5)
            raise
        return relay_runtime

    def _verify_pairing_node(self, node_id, token, expected_board_id, bridge_id):
        self.bridges.relay_action(bridge_id, 'allow_peer', f"hmb-node-{node_id}")
        candidate = self.nodes.candidate(node_id, f"hmb-node-{node_id}", token, bridge_id=bridge_id)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    info = candidate.call("node_info", timeout=min(2, max(0.1, deadline - time.monotonic())))
                    break
                except BoardError as error:
                    # Admission failures are never evidence that a route is still joining.
                    if isinstance(error.__cause__, rpc_error.AdmissionDenied) or str(error.details.get("transportCode")) == "724":
                        raise BoardError("NODE_AUTH_FAILED", "Peer rejected pairing credentials") from error
                    if isinstance(error.__cause__, rpc_error.IdentityMismatch):
                        raise BoardError("NODE_IDENTITY_MISMATCH", "Peer identity did not match") from error
                    if error.code not in {"C4_UNAVAILABLE", "NODE_CONTROL_UNAVAILABLE", "NODE_CONNECT_PENDING", "NODE_RECONNECT_BACKOFF"}:
                        raise
                    if time.monotonic() >= deadline:
                        raise BoardError("C4_UNAVAILABLE", "Peer node did not become reachable") from error
                except OSError as error:
                    if time.monotonic() >= deadline:
                        raise BoardError("C4_UNAVAILABLE", "Peer node did not become reachable") from error
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        finally:
            candidate.client.close()
        if info["nodeId"] != node_id or info["nodeBoardId"] != expected_board_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Paired node identity differs from the preview")
        return info

    def _commit_pairing_node(self, params, info):
        with self._network_lock:
            result = self.store.pair_node(params, info)
            if self.nodes is not None:
                self.nodes.forget(params["nodeId"])
            self.bridges.relay_action(params['bridgeId'], 'allow_peer', params["relayRoute"])
        if self.scheduler is not None:
            self.scheduler.request_catalog_sync(params["nodeId"])
            self.scheduler.wake()
        return result

    def _grant_pairing_inbound(self, record):
        with self._network_lock:
            result = self.node.grant_inbound(record)
            self.bridges.relay_action(record['bridgeId'], 'allow_peer', f"hmb-node-{record['peerNodeId']}")
            return result

    def _register_relay_runtimes(self, bridge_id, url, ipc_root):
        runtimes = []
        try:
            if self.register_pairing_relay is None:
                raise RuntimeError("Pairing registration is unavailable")
            runtimes.append(self.register_pairing_relay(bridge_id, url, ipc_root))
            runtimes.append(self.node.register_relay(url, ipc_root, bridge_id=bridge_id))
            runtimes.append(self._register_relay_input(url, ipc_root, bridge_id=bridge_id))
        except BaseException:
            for runtime in reversed(runtimes):
                runtime.shutdown(timeout=5)
            raise
        return runtimes

    def _bridge_references(self, bridge_id):
        with self.store.db.read() as connection:
            outbound = [dict(row) for row in connection.execute(
                "SELECT node_id AS nodeId,node_name AS nodeName FROM execution_nodes"
                " WHERE is_local=0 AND trust_state='active' AND bridge_id=?", (bridge_id,))]
        inbound = [peer for peer in self.node.list_inbound_peers() if peer.get("bridgeId") == bridge_id
                   and peer.get("state") in ("active", "draining-revoked")]
        return {"outbound": outbound, "inbound": inbound} if outbound or inbound else {}

    def _pairing_conflict(self, node_id, peer_board_id, bridge_id):
        with self.store.db.read() as connection:
            row = connection.execute(
                "SELECT bridge_id FROM execution_nodes WHERE node_id=? AND trust_state='active'", (node_id,),
            ).fetchone()
        if row is not None and row["bridge_id"] != bridge_id:
            raise BoardError("PAIRING_CONFLICT", "The peer node is already bound to another bridge")
        for peer in self.node.list_inbound_peers():
            if (peer.get("peerNodeId") == node_id or peer.get("boardId") == peer_board_id) and (
                    peer.get("state") in ("active", "draining-revoked") and peer.get("bridgeId") != bridge_id):
                raise BoardError("PAIRING_CONFLICT", "The peer board is already bound to another bridge")

    def network_status(self):
        return {"boardId": self.node.board_id, "bridges": self.bridges.status() if self.bridges else []}

    def configure_network(self, params):
        from ...protocol.mesh_link import decode_link

        if self.stopping.is_set():
            raise BoardError("SERVICE_STOPPING", "The Board is stopping")
        action = params.get("action", "status")
        bridge_id = params.get("bridgeId")
        if action in ("add", "update"):
            network = dict(params.get("network") or {})
            if "bridgeLink" in params:
                try:
                    fact = decode_link(params["bridgeLink"], "hmb-bridge")
                except ValueError as error:
                    raise BoardError("INVALID_ARGUMENT", "Invalid bridge link") from error
                network.update({key: value for key, value in fact.items() if key != "v"})
            if action == "add":
                bridge_id = self.bridges.add(network)
            else:
                bridge_id = self.bridges.update(self.bridges.select(bridge_id), network)
        elif action == "rename":
            bridge_id = self.bridges.rename(self.bridges.select(bridge_id), params.get("label"))
        elif action == "remove":
            bridge_id = self.bridges.select(bridge_id)
            self.bridges.remove(bridge_id)
        elif action == "force-leave":
            bridge_id = self.bridges.select(bridge_id)
            self.bridges.relay_action(bridge_id, "force_leave", params["relayId"])
        elif action != "status":
            raise BoardError("INVALID_ARGUMENT", "Unknown mesh configuration action")
        return self.network_status() | ({"bridgeId": bridge_id} if bridge_id else {})

    def _maintain(self) -> None:
        next_reclaim = 0
        while not self.stopping.is_set():
            if time.monotonic() >= next_reclaim:
                try:
                    try:
                        self._reclaim_storage()
                    except Exception as error:
                        self.store.record_service_issue("storage-reclamation", error)
                    else:
                        self.store.clear_service_issue("storage-reclamation")
                    if (self.store.persistence_error or '').startswith('Storage reclamation bookkeeping:'):
                        self.store.persistence_error = None
                except Exception as error:
                    self.store.persistence_error = f"Storage reclamation bookkeeping: {type(error).__name__}: {error}"
                next_reclaim = time.monotonic() + 60
            if self.stopping.wait(2):
                break

    def on_stop(self, params: dict) -> dict:
        drain = int(params.get("drainSeconds", DRAIN_SECONDS_DEFAULT))
        note = params.get("note")
        with self._admission_lock:
            self.control["stopping"] = True
            if self.node is not None:
                self.node.freeze_admissions()
        atomic_json(self.stop_path, {"requestedAt": utc_now(), "note": note, "drainSeconds": drain})
        micro_task, micro_task_task_ids = self.store.workflow.cancel_for_service_stop(note)
        queued = micro_task["queued"] + self.cancel_queued(note, exclude=micro_task_task_ids)
        active = micro_task["active"] + self.cancel_active(note, exclude=micro_task_task_ids)
        if self.scheduler is not None:
            self.scheduler.send_pending_stops()
        unresolved = self.drain(drain)
        inbound = []
        if self.node is not None:
            for attempt in self.node.unresolved():
                if attempt["boardId"] != self.node.board_id:
                    inbound.append(attempt)
                elif not any(row["attemptId"] == attempt["attemptId"] and
                             row["generation"] == attempt["generation"] for row in unresolved):
                    unresolved.append(attempt)
        stopped = not unresolved and not inbound
        if stopped:
            self.stopping.set()
            self.store.stop_waiters()
        return {"action": "stop", "stopped": stopped, "cancelledQueued": queued,
                "cancelRequested": active, "unresolvedAttempts": unresolved,
                "unresolvedInboundAttempts": inbound, "drainSeconds": drain}

    def on_restart(self, params: dict) -> dict:
        drain = int(params.get("drainSeconds", DRAIN_SECONDS_DEFAULT))
        note = params.get("note")
        with self._admission_lock:
            self.control["restart_requested"] = True
            if self.node is not None:
                self.node.freeze_admissions()
        atomic_json(self.resume_path, {"requestedAt": utc_now(), "note": note,
                                       "serviceId": self.service_id, "drainSeconds": drain})
        self.stopping.set()
        self.store.stop_waiters()
        return {"action": "restart", "restarting": True, "executionsPreserved": True,
                "resumeFile": str(self.resume_path)}

    def on_console(self, params: dict) -> dict:
        if params["action"] == "close":
            return self.console.close(expected_console_id=params.get("expectedConsoleId"))
        if params["action"] == "status":
            return self.console.status()
        return self.console.start()

    def cancel_queued(self, note: str | None, *, exclude: set[str] | None = None) -> int:
        count = 0
        failed = False
        for task in self.store.autonomous_tasks():
            if task["state"] != "queued" or (exclude and task["runId"] in exclude):
                continue
            try:
                self.store.task_cancel({"runId": task["runId"], **({"note": note} if note else {})},
                                       initiator="service")
                count += 1
            except BoardError as error:
                failed = True
                self.store.record_service_issue("cancel-queued", error)
                continue
        if not failed:
            self.store.clear_service_issue("cancel-queued")
        return count

    def cancel_active(self, note: str | None, *, exclude: set[str] | None = None) -> int:
        count = 0
        failed = False
        for attempt in self.store.active_work()["attempts"]:
            if exclude and attempt["taskId"] in exclude:
                continue
            try:
                self.store.task_cancel({"runId": attempt["taskId"], **({"note": note} if note else {})},
                                       initiator="service")
                count += 1
            except BoardError as error:
                failed = True
                self.store.record_service_issue("cancel-active", error)
                continue
        if not failed:
            self.store.clear_service_issue("cancel-active")
        return count

    def _local_node_unresolved(self) -> list[dict]:
        if self.node is None:
            return []
        return [attempt for attempt in self.node.unresolved()
                if attempt["boardId"] == self.node.board_id]

    def drain(self, seconds: int) -> list[dict]:
        """Wait a bounded interval and report exactly what is still unresolved."""
        deadline = time.monotonic() + max(0, seconds)
        while time.monotonic() < deadline:
            work = self.store.active_work()
            local_cleaning = (
                self.node is not None and self.scheduler is not None
                and self.store.has_pending_cleanup(self.node.node_id)
            )
            if not work["attempts"] and not self._local_node_unresolved() and not local_cleaning:
                return []
            time.sleep(0.1)
        return [
            {
                "attemptId": attempt["attemptId"],
                "taskId": attempt["taskId"],
                "generation": attempt["generation"],
                "executionState": attempt["executionState"],
                "ownership": attempt["ownership"],
                "shutdownConfirmed": attempt["shutdownConfirmed"],
            }
            for attempt in self.store.active_work()["attempts"]
        ]

    def cleanup(self) -> None:
        self.stopping.set()
        self.store.stop_waiters()
        if self.bridges is not None:
            self.bridges.close()
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.nodes is not None:
            self.nodes.close()
        if getattr(self, '_reminders', None) is not None:
            self._reminders.thread.join()
        if getattr(self, '_router_maintenance', None) is not None:
            self._router_maintenance.thread.join()
        if self._maintenance is not None:
            self._maintenance.join()
        if getattr(self, 'harnesses', None) is not None:
            self.harnesses.close()
        self.store.on_publish = None
        self.live_registry.close()
        outcome = cc.shutdown(timeout=rpc_config.SERVICE_STARTUP_TIMEOUT_SECONDS)
        if not outcome.get("completed"):
            logging.warning("C-Two daemon shutdown incomplete: %s", outcome)
        if self.console is not None:
            self.console.close()
        if self.node is not None:
            self.node.close()
        self.store.db.close()
        try:
            value = json.loads(read_text(self.endpoint_path))
            if hmac.compare_digest(value.get("serviceId", ""), self.service_id):
                self.endpoint_path.unlink()
        except (OSError, ValueError, BoardError):
            pass
        for fd in self.lock_fds:
            try:
                locking.unlock(fd)
                os.close(fd)
            except OSError:
                continue
        self.lock_fds = []


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError) as error:
        raise BoardError("INVALID_ARGUMENT", f"{name} must be an integer") from error
