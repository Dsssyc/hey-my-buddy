"""Standalone local execution node. Start with --state-dir and a node-config.json."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

import c_two as cc
from c_two import error as rpc_error

from ..harnesses import discovery, registry
from ...errors import BoardError
from ...protocol.remote_redaction import RemotePathRedactor
from ...json_codec import canonical_json, decode_strict_json
from ...private_dirs import ensure_private_dir, linked, micro_task_root, open_lock_fd, remove_tree, session_record_path
from ...private_files import read_bytes
from ...paths import native_path
from ...protocol.c4_relay import C4RelaySupervisor, read_private_json
from ...protocol.execution import fsync_json, private_adapter
from ...protocol.client import BoardClient
from ...protocol.live import InquiryPayload, LiveRequest, MAX_OBSERVE_LIMIT
from ...protocol.node_client import private_node_path
from ...protocol.node_control import (
    BOARD_ID_METADATA,
    MAX_CHUNK_BYTES, MAX_DISCOVERY_BYTES, MAX_FACT_ITEMS, NodeControl, NodeExecutionSink, decode_request,
    encode_chunk, encode_envelope, encode_hint, remote_discovery_view as _remote_discovery_view,
    validate_call_id, validate_node_identity,
)
from ...state_root import check_state_root
from .archive import Archives, attempt_material, committed_inquiry
from .ledger import Attempt, Ledger, archive_view, stop_view
from .supervisor import Supervisor


def _request(method, request, board_id, node_id):
    with request:
        fact = decode_request(method, request, board_id=board_id)
    if fact["nodeId"] != node_id:
        raise ValueError("request nodeId does not match this execution node")
    return fact


def _board_rpc(method):
    from inspect import isgeneratorfunction

    @contextmanager
    def errors(control):
        if control.node.board_state is not None:
            yield
            return
        try:
            yield
        except OSError as error:
            redactor = RemotePathRedactor(node_root=control.node.root)
            diagnostic = redactor.redact_text(error.strerror or type(error).__name__)
            raise cc.error.ResourceExecutionError(f"Node I/O error: {diagnostic}",
                                                  details={"error_code": "NODE_IO_ERROR"}) from None
        except BoardError as error:
            redactor = RemotePathRedactor(node_root=control.node.root)
            raise cc.error.ResourceExecutionError(redactor.redact_text(error.message),
                                                  details={"error_code": error.code}) from None

    # C-Two inspects the bound handler signature after unwrapping decorators.
    if isgeneratorfunction(method):
        def stream(control, request):
            with errors(control):
                yield from method(control, request)
        return stream

    def call(control, request):
        with errors(control):
            return method(control, request)
    return call


class _BoardControl:
    def __init__(self, node):
        self.node = node

    def _decode(self, method, request):
        board, ipc = cc.current_call_context().extension
        fact = _request(method, request, board, self.node.node_id)
        if self.node.board_state is None or not ipc:
            if method == "dispatch_attempt" and "executionInput" not in fact:
                raise ValueError("remote dispatch requires structured executionInput")
            if method == "discover_harnesses":
                for field in ("searchPath", "manualPath"):
                    if field in fact:
                        raise ValueError(f"remote harness discovery cannot supply {field}")
        if "ledgerId" in fact and fact["ledgerId"] != self.node.ledger.ledger_id:
            raise cc.error.ResourceExecutionError("Dispatch ledger identity does not match the request",
                                                  details={"error_code": "NODE_LEDGER_MISMATCH"})
        return fact

    @_board_rpc
    def node_info(self, request):
        fact = self._decode("node_info", request)
        return encode_envelope({**fact, "nodeName": self.node.name, "pid": os.getpid(),
                                "ledgerId": self.node.ledger.ledger_id,
                                "runtimeIdentity": self.node.runtime_id, "capacity": self.node.ledger.capacity,
                                **({"runtime": self.node.runtime} if self.node.runtime else {}),
                                "activeCount": self.node.ledger.active_count(fact["boardId"]),
                                "platform": sys.platform, "arch": platform.machine()})

    @_board_rpc
    def node_stop(self, request):
        fact = self._decode("node_stop", request)
        with self.node._stop_lock:
            active = self.node.ledger.active_count(fact["boardId"])
            if fact.get("requireIdle") and self.node.ledger.active_count():
                return encode_envelope({"accepted": False, "stopped": False, "activeCount": active})
            self.node.request_stop(fact.get("drainSeconds", 0))
        return encode_envelope({"accepted": True, "stopped": False,
                                "activeCount": self.node.ledger.active_count(fact["boardId"])})

    @_board_rpc
    def dispatch_attempt(self, request):
        fact = self._decode("dispatch_attempt", request)
        with self.node._stop_lock:
            result = self.node.ledger.dispatch(Attempt.from_fact(fact), fact, draining=self.node.draining,
                                               workspace_cleanup=fact["boardId"] in self.node.cleaning_workspaces)
        if result["status"] == "accepted":
            self.node.wake.set()
        return encode_envelope(result)

    @_board_rpc
    def query_attempt(self, request):
        fact = self._decode("query_attempt", request)
        fact["ledgerId"] = self.node.ledger.ledger_id
        row = self.node.ledger.get(Attempt.from_fact(fact))
        if row is None:
            return encode_envelope({**fact, "status": "unknown", "stopped": False})
        result = {**fact, **stop_view(row), **archive_view(row), **json.loads(row["progress"]),
                  "cancelRequested": bool(row["cancel_requested"])}
        result["probeUnknown"] = bool(row["probe_unknown"])
        result["harnessProbeUnknown"] = bool(row["harness_probe_unknown"])
        if row["request_sha256"] is not None:
            result["requestSha256"] = row["request_sha256"]
        if row["exit_code"] is not None:
            result["exitCode"] = row["exit_code"]
        if row["stop_initiator"] is not None:
            result["stopInitiator"] = row["stop_initiator"]
        if row["cancel_requested"]:
            result["force"] = bool(row["force"])
        return encode_envelope(result)

    @_board_rpc
    def cancel_attempt(self, request):
        fact = self._decode("cancel_attempt", request)
        key = Attempt.from_fact(fact)
        row = self.node.ledger.get(key)
        grace = json.loads(row["launch"]).get("graceSeconds", 5.0) if row and row["launch"] else 5.0
        result = self.node.ledger.cancel(key, fact, default_grace=grace)
        self.node.wake.set()
        return encode_envelope(result | {"ledgerId": self.node.ledger.ledger_id})

    @_board_rpc
    def pull_archive(self, request):
        fact = self._decode("pull_archive", request)
        with self.node.archives.open(Attempt.from_fact(fact), fact["archiveSha256"]) as stream:
            for seq, data in enumerate(iter(lambda: stream.read(MAX_CHUNK_BYTES), b"")):
                yield encode_chunk(seq, data)

    @_board_rpc
    def cleanup_archive(self, request):
        fact = self._decode("cleanup_archive", request)
        try:
            result = self.node.archives.cleanup(Attempt.from_fact(fact), fact["archiveSha256"])
        except BoardError as error:
            if self.node.board_state is None:
                raise
            raise cc.error.ResourceExecutionError(str(error), details={"error_code": error.code}) from error
        self.node.wake.set()
        return encode_envelope(result)

    @_board_rpc
    def send_inquiry(self, request):
        fact = self._decode("send_inquiry", request)
        key = Attempt.from_fact(fact)
        row = self.node.ledger.get(key)
        if row is None:
            return encode_envelope({"accepted": False})
        response = {"accepted": False}
        if not row["stopped"] and json.loads(row["progress"]).get("liveEndpoint"):
            client = self.node.supervisor.live_endpoint(key)
            if client is not None:
                try:
                    if "question" in fact:
                        request = LiveRequest(identity=client.identity, request_id=fact["inquiryId"], kind="inquiry",
                                              payload=InquiryPayload(question_id=fact["inquiryId"], question=fact["question"]))
                        result = client.request(request, timeout_ms=fact.get("timeoutMs", 3000))
                    else:
                        result = client.observe(limit=fact.get("observeLimit", MAX_OBSERVE_LIMIT),
                                                inquiry_id=fact.get("inquiryId"), timeout_ms=fact.get("waitMs", 3000),
                                                fields=fact.get("fields"))
                    response = {"accepted": result.get("observed") is True, "result": result}
                finally:
                    client.close()
        if "question" not in fact and "inquiryId" in fact:
            committed = committed_inquiry(self.node.root, key, fact["inquiryId"])
            if committed is not None:
                response["inquiry"] = committed
        return encode_envelope(response)

    @_board_rpc
    def discover_harnesses(self, request):
        fact = self._decode("discover_harnesses", request)
        state = self.node.board_state or ensure_private_dir(self.node.root / "boards" / fact["boardId"])
        redactor = (RemotePathRedactor(node_root=self.node.root, state_dir=state)
                    if self.node.board_state is None else None)
        harnesses = []
        details = {}
        adapters = registry.adapters()
        if "harness" in fact:
            name = fact["harness"]
            adapters = {name: registry.adapter(name)}
        if "manualPath" in fact and "harness" not in fact:
            raise ValueError("manualPath requires a harness")
        for name, adapter in adapters.items():
            current = None
            if fact.get("refresh") or "manualPath" in fact:
                environment = None
                if "searchPath" in fact:
                    environment = os.environ | {"PATH": fact["searchPath"]}
                current = discovery.discover(name, state_dir=state, manual_path=fact.get("manualPath"),
                                             environment=environment)
                if redactor is not None:
                    redactor.add_discovery(current)
                details[name] = {"discovery": current if redactor is None
                                 else _remote_discovery_view(current, redactor=redactor)}
            available = current["available"] if current is not None else adapter.available()[0]
            if fact.get("includeCatalog") and available and adapter.model_discovery:
                from ...harness_selection import bound
                if current is not None:
                    with bound([current], environment=environment):
                        catalog = adapter.discover_models(state_dir=state)
                else:
                    catalog = adapter.discover_models(state_dir=state)
                details.setdefault(name, {})["catalog"] = (redactor.redact_value(catalog) if redactor else catalog)
            harnesses.append({"harness": name, "available": available})
        raw = canonical_json({"harnesses": harnesses, "details": details}).encode("utf-8")
        if len(raw) > MAX_DISCOVERY_BYTES:
            raise cc.error.ResourceExecutionError("Harness discovery exceeds its byte limit",
                                                  details={"error_code": "NODE_DISCOVERY_TOO_LARGE"})
        for seq, offset in enumerate(range(0, len(raw), MAX_CHUNK_BYTES)):
            yield encode_chunk(seq, raw[offset:offset + MAX_CHUNK_BYTES])

    @_board_rpc
    def repo_refs(self, request):
        fact = self._decode("repo_refs", request)
        from ... import workspace
        from .workspace import repository_path

        repository = repository_path(self.node.root / "boards" / fact["boardId"], fact["projectId"])
        if not native_path(repository).exists():
            return encode_envelope({"commits": []})
        if linked(repository):
            raise ValueError("bare repository cache is linked")
        # The bounded command and clean environment keep deep Windows ref paths
        # inside core.longpaths and free of inherited GIT_ overrides.
        command, git_env = workspace._git_command(
            repository, "for-each-ref", f"--count={MAX_FACT_ITEMS}",
            "--format=%(objecttype) %(objectname) %(*objecttype) %(*objectname)", repository_only=True)
        try:
            output = subprocess.run(command, check=True, capture_output=True, text=True, env=git_env,
                                    timeout=10).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            raise BoardError("NODE_GIT_FAILED", "Execution node repository cache query failed") from None
        commits = set()
        for line in output.splitlines():
            kind, sha, peeled_kind, peeled_sha = line.split(" ")
            if kind == "commit":
                commits.add(sha)
            elif peeled_kind == "commit":
                commits.add(peeled_sha)
        return encode_envelope({"commits": sorted(commits)})

    @_board_rpc
    def cleanup_workspace(self, request):
        fact = self._decode("cleanup_workspace", request)
        return encode_envelope(self.node.cleanup_workspace(fact["boardId"], fact["workspaceId"]))

    @_board_rpc
    def delete_sessions(self, request):
        fact = self._decode("delete_sessions", request)
        local = self.node.board_state is not None
        state = self.node.board_state if local else private_node_path(self.node.root, f"boards/{fact['boardId']}")
        records, trees = ((), ()) if local else self._deletion_paths(fact, state)
        grouped = {}
        for session in fact["sessions"]:
            # The dedicated node also serves sessions that predate node ledgers.
            if local or self.node.ledger.owns_session(fact["boardId"], session["harness"], session["sessionId"]):
                grouped.setdefault(session["harness"], set()).add(session["sessionId"])
        deleted = []
        for name, identifiers in grouped.items():
            result = registry.adapter(name).delete_sessions(sorted(identifiers), state_dir=state)
            deleted.extend({"harness": name, "sessionId": identifier}
                           for identifier in sorted(identifiers) if result[identifier] in {"deleted", "already-gone"})
        if len(deleted) == len({(item["harness"], item["sessionId"]) for item in fact["sessions"]}):
            for path in records:
                native_path(path).unlink(missing_ok=True)
            for path in trees:
                remove_tree(path)
        return encode_envelope({"deleted": deleted})

    def _deletion_paths(self, fact, state):
        roots = fact.get("privateRoots", ())
        records = fact.get("sessionRecords", ())
        tasks = fact.get("attemptTasks", ())
        if self.node.ledger.deletion_material_in_use(
                fact["boardId"], set(tasks) | {item["taskId"] for item in roots},
                {item["attemptId"] for item in records}):
            raise BoardError("NODE_ATTEMPT_ACTIVE", "Attempt evidence of these tasks is still in use")
        files = [session_record_path(state, item["group"], item["attemptId"]) for item in records]
        trees = [micro_task_root(state, item["harness"], item["taskId"]) for item in roots]
        trees.extend(state / "attempts" / task_id for task_id in tasks)
        for path in [state, *files, *trees]:
            private_node_path(self.node.root, str(path))
            if linked(path):
                raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Deletion target is linked")
        for path in files:
            try:
                mode = native_path(path).lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Session record is not an ordinary file")
        return files, trees


class _ExecutionSink:
    def __init__(self, node):
        self.node = node

    def _decode(self, method, request):
        key = cc.current_call_context().extension
        fact = _request(method, request, key.board_id, key.node_id)
        if Attempt.from_fact(fact) != key:
            raise ValueError("execution credential belongs to a different attempt")
        return key, fact

    def submit_progress(self, request):
        key, fact = self._decode("submit_progress", request)
        self.node.supervisor.submit_progress(key, fact)
        self.node.wake.set()
        return encode_envelope({"accepted": True})

    def submit_result(self, request):
        key, fact = self._decode("submit_result", request)
        self.node.archives.submit(key, fact["receipt"], fact.get("artifacts", []))
        self.node.wake.set()
        return encode_envelope({"accepted": True})

    def cancel_state(self, request):
        key, _ = self._decode("cancel_state", request)
        row = self.node.ledger.get(key)
        result = {"cancelRequested": bool(row["cancel_requested"])}
        if row["cancel_requested"]:
            for output, column in (("reason", "cancel_reason"), ("stopInitiator", "stop_initiator"),
                                   ("stopPurpose", "stop_purpose")):
                if row[column] is not None:
                    result[output] = row[column]
            remaining = max(0.0, row["force_at"] - time.monotonic())
            result["graceSeconds"] = remaining
            result["force"] = bool(row["force"]) or remaining == 0
        return encode_envelope(result)

    def _delegate(self, method, request):
        key, fact = self._decode(method, request)
        operation = self.node.execution_operations.get(method)
        try:
            if operation is not None:
                result = operation(key, fact)
            elif self.node.board_state is not None:
                params = {name: value for name, value in fact.items() if name != "boardId"}
                result = BoardClient(self.node.board_state, autostart=False).call({
                    "harness_prepare": "harness_prepare", "maintenance_answer": "execution_maintenance",
                    "profile_answer": "execution_profile",
                }[method], params)
            elif method == "harness_prepare":
                return encode_envelope(self.node.prepare_harness(key, fact))
            else:
                raise BoardError("NODE_EXECUTION_OPERATION_UNBOUND", f"{method} has no local execution adapter")
        except BoardError as error:
            result = {"error": error.payload()}
        if method == "harness_prepare" and (health := result.get("harness")) is not None:
            unknown = health["status"] == "unknown" or (health.get("lastProbe") or {}).get("status") == "unknown"
            self.node.ledger.set_harness_probe(key, unknown)
            self.node.wake.set()
        return encode_envelope(result)

    def harness_prepare(self, request):
        return self._delegate("harness_prepare", request)

    def maintenance_answer(self, request):
        return self._delegate("maintenance_answer", request)

    def profile_answer(self, request):
        return self._delegate("profile_answer", request)


class NodeDaemon:
    def __init__(self, root: Path, *, board_state=None, execution_operations=None, input_endpoints=None):
        self.root = root.absolute()
        self.board_state = board_state
        self.runtime = None
        if board_state is not None:
            from ...install.runtime import runtime_identity
            self.runtime = runtime_identity()
        self.execution_operations = {} if execution_operations is None else execution_operations
        self.input_endpoints = {} if input_endpoints is None else input_endpoints
        self.runtime_id = str(uuid.uuid4())
        self.draining = threading.Event()
        self.wake = threading.Event()
        self._stop_lock = threading.RLock()
        self._harness_locks = {name: threading.Lock() for name in registry.adapters()}
        self.cleaning_workspaces = set()
        self._detach_at = None
        self.relay = None
        self._publisher = None

    def _load(self):
        path = self.root / "node-config.json"
        config = decode_strict_json(read_bytes(path))
        self.node_id = config["nodeId"]
        self.name = config["nodeName"]
        boards = config["boards"]
        self.network = config.get("network")
        self.relay_route = config.get("relayRoute")
        capacity = config["capacity"]
        if config.keys() - {"nodeId", "nodeName", "capacity", "boards", "ledgerId",
                            "relayRoute", "network", "boardInputs"} or not boards:
            raise ValueError("invalid node configuration")
        if not isinstance(self.name, str) or not self.name or type(capacity) is not int or not 1 <= capacity <= 256:
            raise ValueError("invalid node name or node capacity")
        if self.network is not None:
            if self.board_state is not None or self.relay_route != f"hmb-node-{self.node_id}":
                raise ValueError("networked mode requires a standalone execution node route")
            from ...protocol.requests import RelayNetwork
            try:
                self.network = RelayNetwork.model_validate(self.network).model_dump(exclude_none=True)
            except ValueError:
                raise BoardError("INVALID_ARGUMENT", "Invalid standalone relay configuration") from None
        for board, token in boards.items():
            validate_node_identity(board, self.node_id)
            if not isinstance(token, str) or len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
                raise ValueError("board token must be 32 bytes encoded as lowercase hex")
            ensure_private_dir(self.root / "inbox" / board)
        if len(set(boards.values())) != len(boards):
            raise ValueError("board credentials must be distinct")
        if "ledgerId" in config:
            validate_node_identity(self.node_id, config["ledgerId"])
        self.ledger = Ledger(self.root / "node.sqlite3", self.node_id, capacity, ledger_id=config.get("ledgerId"))
        if "ledgerId" not in config:
            try:
                validate_node_identity(self.node_id, self.ledger.ledger_id)
                fsync_json(path, config | {"ledgerId": self.ledger.ledger_id})
            except BaseException:
                self.ledger.close()
                raise

    def _supervisor(self):
        return Supervisor(self.root, self.ledger, self.archives, self.draining, board_state=self.board_state,
                          fetch_input=self.fetch_input, wake=self.wake.set)

    def fetch_input(self, key, reference, destination):
        from ...protocol.node_client import pull_board_input

        config = self._configuration()
        if self.board_state is not None:
            endpoint = decode_strict_json(read_bytes(self.board_state / "board-input.json"))
        elif self.relay is not None:
            route = (config.get("boardInputs") or {}).get(key.board_id, {}).get("route")
            if route != f"hmb-board-input-{key.board_id}":
                raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node has no valid input route for this board")
            relay = self.relay.endpoint()
            endpoint = {"address": relay["url"], "ipcRoot": relay["ipcRoot"], "name": route}
        else:
            endpoint_source = self.input_endpoints.get(key.board_id)
            if endpoint_source is None:
                raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node has no input endpoint for this board")
            endpoint = endpoint_source()
        token = config["boards"].get(key.board_id)
        if token is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node has no credential for this board")
        pull_board_input(endpoint, token, key.fact() | reference, destination)

    def prepare_harness(self, key, fact):
        material = attempt_material(self.root, key)
        if material is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution has no prepared launch input")
        name = private_adapter(material["claim"])
        request = {"retry": fact.get("retry", False), "failedOnly": fact.get("failedOnly", False),
                   "healthRevision": fact.get("healthRevision")}
        if request["retry"] and request["failedOnly"]:
            raise BoardError("INVALID_ARGUMENT", "A failure report cannot also request a retry")
        with self._harness_locks[name]:
            previous = self.ledger.harness_preparation(key, fact["commandId"], request)
            if previous is not None:
                return previous
            state = ensure_private_dir(self.root / "boards" / key.board_id)
            found = None if request["failedOnly"] else discovery.discover(
                name, state_dir=state, manual_path=material.get("harnessPath"))
            result = self.ledger.record_harness_preparation(key, fact["commandId"], name, request, found)
        self.wake.set()
        return result

    def cleanup_workspace(self, board_id, workspace_id):
        from ... import workspace
        from ...protocol.workspace_manifest import resolve_manifest

        state = self.board_state or self.root / "boards" / board_id
        path = private_node_path(state, f"workspaces/{workspace_id}/manifest.json")
        if not native_path(path.parent).exists():
            return {"accepted": True, "cleaned": True}
        # An admitted launch can still acquire a checkout. Fence admissions
        # from this board while Git removes the allocation outside the lock.
        with self._stop_lock:
            if board_id in self.cleaning_workspaces or self.ledger.active_count(board_id):
                return {"accepted": False, "cleaned": False}
            self.cleaning_workspaces.add(board_id)
        try:
            if self.board_state is None:
                from .workspace import cleanup

                return {"accepted": True, "cleaned": cleanup(state, workspace_id)}
            manifest = decode_strict_json(read_bytes(path))
            manifest = resolve_manifest(state, {"workspaceId": workspace_id, "manifestSha256": manifest["manifestSha256"]})
            outcome = workspace.cleanup_remove(state, manifest)
            return {"accepted": True, "cleaned": outcome["removed"]}
        finally:
            with self._stop_lock:
                self.cleaning_workspaces.remove(board_id)

    def _configuration(self):
        config = read_private_json(self.root / "node-config.json")
        if config["nodeId"] != self.node_id or config["ledgerId"] != self.ledger.ledger_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Running execution node identity is immutable")
        return config

    def _board_admission(self, context):
        board = context.metadata.get(BOARD_ID_METADATA)
        supplied = context.metadata.get("token")
        try:
            expected = self._configuration()["boards"].get(board)
        except (OSError, ValueError, KeyError, BoardError):
            return cc.AdmissionDecision.deny("node board credential unavailable")
        if not isinstance(expected, str) or supplied is None or not secrets.compare_digest(
                supplied.encode(), expected.encode()):
            return cc.AdmissionDecision.deny("node board credential refused")
        if context.target == "dispatch_attempt" and context.call_id is None:
            return cc.AdmissionDecision.deny("dispatch requires a board-owned call_id")
        if context.call_id is not None:
            try:
                validate_call_id(context.call_id, board_id=board)
            except ValueError as error:
                return cc.AdmissionDecision.deny(str(error))
        return cc.AdmissionDecision.allow(extension=(board, context.transport == "ipc"))

    def _execution_admission(self, context):
        token = context.metadata.get("token", "")
        if context.transport != "ipc" or len(token) != 64:
            return cc.AdmissionDecision.deny("node execution credential refused")
        key = self.ledger.execution_key(token)
        if key is None:
            return cc.AdmissionDecision.deny("node execution credential refused")
        return cc.AdmissionDecision.allow(extension=key)

    def request_stop(self, drain_seconds=0):
        deadline = time.monotonic() + drain_seconds
        with self._stop_lock:
            if self._detach_at is None or deadline < self._detach_at:
                self._detach_at = deadline
            self.draining.set()
            self.wake.set()

    def _register(self, resources, contract, implementation, endpoint_dir, admission):
        runtime = cc.Runtime(inherit_env=False)
        ipc_root = None if os.name == "nt" else str(ensure_private_dir(self.root / endpoint_dir))
        runtime.set_local_endpoint(root=ipc_root)
        runtime.set_server(admission_hook=admission, max_payload_size=2 * MAX_CHUNK_BYTES,
                           outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
        resources.callback(self._shutdown, runtime)
        registration = runtime.register(contract, implementation, name=contract.__name__,
                                        concurrency=cc.ConcurrencyConfig(mode="parallel"))
        return registration, {"address": runtime.server_address(), "ipcRoot": ipc_root, "name": contract.__name__,
                              "runtimeIdentity": self.runtime_id}

    @staticmethod
    def _shutdown(runtime):
        receipt = runtime.shutdown(timeout=5)
        if not receipt["completed"]:
            raise RuntimeError(f"Node IPC shutdown did not complete: {receipt}")

    def _register_relay(self, url, ipc_root):
        runtime = cc.Runtime(inherit_env=False)
        try:
            runtime.set_local_endpoint(root=ipc_root)
            runtime.set_relay_anchor(url)
            runtime.set_server(admission_hook=self._board_admission, max_payload_size=2 * MAX_CHUNK_BYTES,
                               outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
            registration = runtime.register(NodeControl, _BoardControl(self), name=self.relay_route,
                                            concurrency=cc.ConcurrencyConfig(mode="parallel"))
            self._publisher = registration.publisher("node_changed")
            self.wake.set()
        except BaseException:
            self._shutdown(runtime)
            raise
        return runtime

    def run(self):
        self.root = check_state_root(self.root, create=True)
        endpoint = self.root / "node.json"
        sink_endpoint = self.root / "sink.json"
        startup_error = self.root / "node-startup-error.json"
        with ExitStack() as resources:
            owner = open_lock_fd(self.root / "node-owner.lock", blocking=False)
            resources.callback(os.close, owner)
            endpoint.unlink(missing_ok=True)
            sink_endpoint.unlink(missing_ok=True)
            startup_error.unlink(missing_ok=True)
            try:
                from .cli import node_config_lock
                with node_config_lock(self.root):
                    self._load()
                resources.callback(self.ledger.close)
                self.archives = Archives(self.root, self.ledger, board_state=self.board_state)
                self.archives.recover()
                self.supervisor = self._supervisor()
                resources.callback(self.supervisor.close)
                _, private = self._register(resources, NodeExecutionSink, _ExecutionSink(self), "exec-ipc",
                                            self._execution_admission)
                fsync_json(sink_endpoint, private)
                resources.callback(sink_endpoint.unlink, missing_ok=True)
                if self.network is None:
                    registration, control = self._register(resources, NodeControl, _BoardControl(self),
                                                           "board-ipc", self._board_admission)
                    self._publisher = registration.publisher("node_changed")
                    fsync_json(endpoint, {**control, "nodeId": self.node_id, "pid": os.getpid()})
                    resources.callback(endpoint.unlink, missing_ok=True)
                else:
                    self.relay = C4RelaySupervisor(self.root / "network", self.network, self._register_relay)
                    self.relay.start()
                    resources.callback(self.relay.stop)
            except Exception as error:
                problem = {"runtimeIdentity": self.runtime_id, "pid": os.getpid(), "error": str(error)}
                if isinstance(error, BoardError):
                    problem["code"] = error.code
                fsync_json(startup_error, problem)
                raise
            last = None
            while True:
                self.wake.clear()
                self.supervisor.tick()
                outstanding = self.ledger.unsettled()
                active = any(not row["stopped"] or row["status"] == "sealing" for row in outstanding)
                seq = self.ledger.sequence()
                publisher = self._publisher
                if (publisher, seq) != last:
                    try:
                        with encode_hint(seq) as hint:
                            publisher.publish(hint)
                    except rpc_error.CCBaseError:
                        if self.relay is None:
                            raise
                    else:
                        last = (publisher, seq)
                if self.draining.is_set() and (time.monotonic() >= self._detach_at or not active):
                    return
                timeout = 0.05 if active else 0.5 if outstanding else 5.0
                if self.draining.is_set():
                    timeout = min(timeout, max(0.0, self._detach_at - time.monotonic()))
                self.wake.wait(timeout)


def main():
    import argparse

    arguments = argparse.ArgumentParser(description=__doc__)
    arguments.add_argument("--state-dir", type=Path, required=True)
    arguments.add_argument("--board-state", type=Path)
    args = arguments.parse_args()
    node = NodeDaemon(args.state_dir, board_state=args.board_state)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: node.request_stop())
    node.run()


if __name__ == "__main__":
    main()
