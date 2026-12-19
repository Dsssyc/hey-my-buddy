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

from ...protocol import rpc_config
from ...install import launcher, runtime
from ..tasks import scheduling
from ...console.server import Console
from ...protocol.c4_relay import (
    C4RelaySupervisor, network_config_path, node_credential_path, offline_relay_status, read_private_json,
    write_private_json,
)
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
from ..store.store import BoardStore
from ...protocol.transport import LIFETIME_LOCKS, ServiceError, owner_held_message
from ...state_root import check_state_root, get_state_dir

DRAIN_SECONDS_DEFAULT = 10


def atomic_json(path: Path, value: dict) -> None:
    publish_bytes(path, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


class _BoardInput:
    def __init__(self, store, board_id):
        self.store = store
        self.board_id = board_id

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
            path = self.store.authorize_node_input(fact)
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
        self.relay = None
        self.mesh = None
        self._pending_relay_migration = False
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
            self.nodes = NodePool(self.store, self.node, relay=lambda: self.relay)
            self.store.node_pool = self.nodes
            self.store.local_node = self.node
            from .mesh_pairing import MeshPairing
            self.mesh = MeshPairing(
                self.directory, node_id=self.node.node_id, board_id=self.node.board_id,
                node_name=lambda: self.node.runtime.name,
                local_info=lambda: self.node.call("node_info"),
                network_status=self.network_status,
                configure_network=lambda network: self.configure_network({"action": "configure", "network": network}),
                grant_inbound=self._grant_pairing_inbound,
                revoke_inbound=self.node.revoke_inbound,
                verify_node=self._verify_pairing_node,
                commit_outbound=self._commit_pairing_node,
                upgrading=self.store.upgrading,
            )
            self.register_pairing_relay = self.mesh.register_relay
            service = self.service()
            self.node.bind_service(service)
            self.harnesses = service.harnesses
            try:
                network = read_private_json(network_config_path(self.directory))
            except FileNotFoundError:
                pass
            else:
                self._start_relay(network)
                if network.get("relayId") != f"hmb-node-{self.node.node_id}":
                    self._pending_relay_migration = not self._migrate_legacy_relay()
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

    def _register_relay_input(self, url, ipc_root):
        relay_runtime = cc.Runtime(inherit_env=False)
        try:
            if ipc_root is not None:
                relay_runtime.set_local_endpoint(root=ipc_root)
            relay_runtime.set_relay_anchor(url)
            resource = _BoardInput(self.store, self.node.board_id)
            input_route = f"hmb-board-input-{self.node.board_id}"

            relay_runtime.set_server(admission_hook=resource.admit, max_payload_size=2 * MAX_CHUNK_BYTES,
                                     outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
            relay_runtime.register(BoardInput, resource, name=input_route,
                                   concurrency=cc.ConcurrencyConfig(mode="parallel"))
        except BaseException:
            relay_runtime.shutdown(timeout=5)
            raise
        return relay_runtime

    def _verify_pairing_node(self, node_id, token, expected_board_id):
        candidate = self.nodes.candidate(node_id, f"hmb-node-{node_id}", token)
        try:
            info = candidate.call("node_info")
        finally:
            candidate.client.close()
        if info["nodeId"] != node_id or info["nodeBoardId"] != expected_board_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Paired node identity differs from the preview")
        return info

    def _commit_pairing_node(self, params, info):
        with self._network_lock:
            result = self.store.pair_node(params, info)
            if self.nodes is not None:
                self.nodes.forget(params["nodeId"], current=(params["relayRoute"], params["token"]))
            if self.relay is not None:
                self.relay.allow_peer(params["relayRoute"])
        if self.scheduler is not None:
            self.scheduler.request_catalog_sync(params["nodeId"])
            self.scheduler.wake()
        return result

    def _grant_pairing_inbound(self, record):
        with self._network_lock:
            result = self.node.grant_inbound(record)
            if self.relay is not None:
                self.relay.allow_peer(f"hmb-node-{record['peerNodeId']}")
            return result

    def _register_relay_runtimes(self, url, ipc_root):
        runtimes = []
        try:
            if self.register_pairing_relay is None:
                raise RuntimeError("Pairing registration is unavailable")
            runtimes.append(self.register_pairing_relay(url, ipc_root))
            runtimes.append(self.node.register_relay(url, ipc_root))
            runtimes.append(self._register_relay_input(url, ipc_root))
        except BaseException:
            for runtime in reversed(runtimes):
                runtime.shutdown(timeout=5)
            raise
        return runtimes

    def _start_relay(self, network):
        routes = (f"hmb-pair-{self.node.node_id}", f"hmb-node-{self.node.node_id}",
                  f"hmb-board-input-{self.node.board_id}")
        relay = C4RelaySupervisor(self.directory / "network", network, self._register_relay_runtimes,
                                  routes=routes)
        relay.start()
        self.relay = relay

    def _stop_relay(self):
        if self.relay is not None:
            relay, self.relay = self.relay, None
            if self.nodes is not None:
                self.nodes.reset_network()
            relay.stop()

    def network_status(self):
        relay = self.relay
        status = relay.status() if relay is not None else offline_relay_status()
        return status | {"configured": relay is not None, "boardId": self.node.board_id,
                         "bridgeUrl": relay.config.get("bridge") if relay is not None else None}

    def configure_network(self, params):
        path = network_config_path(self.directory)
        action = params.get("action", "status")
        with self._network_lock:
            if self.stopping.is_set():
                raise BoardError("SERVICE_STOPPING", "The Board is stopping")
            if action == "disable":
                path.unlink(missing_ok=True)
                self._stop_relay()
                self._pending_relay_migration = False
            elif action == "configure":
                network = {key: value for key, value in params["network"].items() if value is not None}
                try:
                    previous = read_private_json(path)
                except FileNotFoundError:
                    previous = None
                relay_id = f"hmb-node-{self.node.node_id}"
                if network.get("relayId", relay_id) != relay_id:
                    raise BoardError("INVALID_ARGUMENT", "relayId must be the local node identity")
                network["relayId"] = relay_id
                if network.get("bridge") and "clusterSecret" not in network:
                    previous_secret = (previous.get("clusterSecret")
                                       if previous is not None and previous.get("bridge") == network["bridge"]
                                       else None)
                    network["clusterSecret"] = previous_secret or secrets.token_hex(32)
                restart = previous != network
                if not restart and self.relay is not None:
                    restart = not bool(self.relay.status().get("running"))
                if restart:
                    if previous is not None and previous["relayId"] != network["relayId"] and self.relay is not None:
                        try:
                            self.relay.force_leave(previous["relayId"])
                        except BoardError as error:
                            logging.warning("Could not retire the previous c4 relay identity: %s", error.code)
                    self._stop_relay()
                    try:
                        self._start_relay(network)
                        write_private_json(path, network)
                    except BaseException:
                        self._stop_relay()
                        if previous is not None:
                            self._start_relay(previous)
                        raise
                self._pending_relay_migration = False
            elif action == "force-leave":
                if self.relay is None:
                    raise BoardError("C4_UNAVAILABLE", "Board networking is disabled")
                self.relay.force_leave(params["relayId"])
            return self.network_status()

    def _migrate_legacy_relay(self) -> bool:
        """Retire a pre-0.84.0 relayId once upgrade verification is complete."""
        if self.store.upgrading() or self.stopping.is_set():
            return False
        path = network_config_path(self.directory)
        expected = f"hmb-node-{self.node.node_id}"
        with self._network_lock:
            if self.store.upgrading() or self.stopping.is_set() or self.relay is None:
                return False
            if self.relay.relay_id == expected:
                return True
            try:
                previous = read_private_json(path)
            except FileNotFoundError:
                return True
            updated = dict(previous)
            updated["relayId"] = expected
            old_id = previous.get("relayId")
            if old_id and old_id != expected:
                try:
                    self.relay.force_leave(old_id)
                except BoardError as error:
                    logging.warning("Could not retire legacy c4 relay identity %s: %s", old_id, error.code)
            self._stop_relay()
            try:
                self._start_relay(updated)
                write_private_json(path, updated)
            except BaseException:
                self._stop_relay()
                self._start_relay(previous)
                raise
            return True

    def _maintain(self) -> None:
        next_reclaim = 0
        while not self.stopping.is_set():
            if self._pending_relay_migration and not self.store.upgrading():
                try:
                    if self._migrate_legacy_relay():
                        self._pending_relay_migration = False
                except Exception as error:
                    logging.warning("Deferred legacy relay migration failed: %s", error)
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

    def drain(self, seconds: int) -> list[dict]:
        """Wait a bounded interval and report exactly what is still unresolved."""
        deadline = time.monotonic() + max(0, seconds)
        while time.monotonic() < deadline:
            work = self.store.active_work()
            if not work["attempts"]:
                return []
            time.sleep(0.25)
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
        with self._network_lock:
            self._stop_relay()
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
