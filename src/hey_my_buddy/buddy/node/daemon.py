"""Standalone local execution node. Start with --state-dir and a node-config.json."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import threading
import time
import uuid

import c_two as cc

from ..harnesses import discovery, registry
from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...private_dirs import ensure_private_dir, open_lock_fd
from ...private_files import read_bytes
from ...protocol.execution import fsync_json
from ...protocol.client import BoardClient
from ...protocol.live import InquiryPayload, LiveRequest, MAX_OBSERVE_LIMIT
from ...protocol.node_control import (
    BOARD_ID_METADATA,
    MAX_CHUNK_BYTES, NodeControl, NodeExecutionSink, decode_request, encode_chunk, encode_envelope, encode_hint,
    validate_call_id, validate_node_identity,
)
from ...state_root import check_state_root
from .archive import Archives, publish_fact
from .ledger import Attempt, Ledger, archive_view, stop_view
from .supervisor import Supervisor


def _request(method, request, board_id, node_id):
    with request:
        fact = decode_request(method, request, board_id=board_id)
    if fact["nodeId"] != node_id:
        raise ValueError("request nodeId does not match this execution node")
    return fact


class _BoardControl:
    def __init__(self, node):
        self.node = node

    def _decode(self, method, request):
        return _request(method, request, cc.current_call_context().extension, self.node.node_id)

    def node_info(self, request):
        fact = self._decode("node_info", request)
        return encode_envelope({**fact, "nodeAlias": self.node.alias, "pid": os.getpid(),
                                "runtimeIdentity": self.node.runtime_id, "capacity": self.node.ledger.capacity,
                                **({"runtime": self.node.runtime} if self.node.runtime else {}),
                                "activeCount": self.node.ledger.active_count(fact["boardId"]),
                                "platform": platform.system(), "arch": platform.machine()})

    def node_stop(self, request):
        fact = self._decode("node_stop", request)
        with self.node._stop_lock:
            active = self.node.ledger.active_count(fact["boardId"])
            if fact.get("requireIdle") and active:
                return encode_envelope({"accepted": False, "stopped": False, "activeCount": active})
            self.node.request_stop(fact.get("drainSeconds", 0))
        return encode_envelope({"accepted": True, "stopped": False,
                                "activeCount": self.node.ledger.active_count(fact["boardId"])})

    def dispatch_attempt(self, request):
        fact = self._decode("dispatch_attempt", request)
        with self.node._stop_lock:
            result = self.node.ledger.dispatch(Attempt.from_fact(fact), fact, draining=self.node.draining)
        if result["status"] == "accepted":
            self.node.wake.set()
        return encode_envelope(result)

    def query_attempt(self, request):
        fact = self._decode("query_attempt", request)
        row = self.node.ledger.get(Attempt.from_fact(fact))
        if row is None:
            return encode_envelope({**fact, "status": "unknown", "stopped": False})
        result = {**fact, **stop_view(row), **archive_view(row), **json.loads(row["progress"]),
                  "cancelRequested": bool(row["cancel_requested"])}
        result["probeUnknown"] = bool(row["probe_unknown"]) or (
            not row["stopped"] and result.get("probeUnknown", False))
        if row["request_sha256"] is not None:
            result["requestSha256"] = row["request_sha256"]
        if row["exit_code"] is not None:
            result["exitCode"] = row["exit_code"]
        if row["stop_initiator"] is not None:
            result["stopInitiator"] = row["stop_initiator"]
        if row["cancel_requested"]:
            result["force"] = bool(row["force"])
        return encode_envelope(result)

    def cancel_attempt(self, request):
        fact = self._decode("cancel_attempt", request)
        key = Attempt.from_fact(fact)
        row = self.node.ledger.get(key)
        grace = json.loads(row["launch"]).get("graceSeconds", 5.0) if row and row["launch"] else 5.0
        result = self.node.ledger.cancel(key, fact, default_grace=grace)
        self.node.wake.set()
        return encode_envelope(result)

    def pull_archive(self, request):
        fact = self._decode("pull_archive", request)
        with self.node.archives.open(Attempt.from_fact(fact), fact["archiveSha256"]) as stream:
            for seq, data in enumerate(iter(lambda: stream.read(MAX_CHUNK_BYTES), b"")):
                yield encode_chunk(seq, data)

    def cleanup_archive(self, request):
        fact = self._decode("cleanup_archive", request)
        try:
            result = self.node.archives.cleanup(Attempt.from_fact(fact), fact["archiveSha256"])
        except BoardError as error:
            raise cc.error.ResourceExecutionError(str(error), details={"error_code": error.code}) from error
        self.node.wake.set()
        return encode_envelope(result)

    def send_inquiry(self, request):
        fact = self._decode("send_inquiry", request)
        key = Attempt.from_fact(fact)
        row = self.node.ledger.get(key)
        if row is None or row["stopped"] or not json.loads(row["progress"]).get("liveEndpoint"):
            return encode_envelope({"accepted": False})
        client = self.node.supervisor.live_endpoint(key)
        if client is None:
            return encode_envelope({"accepted": False})
        try:
            if "question" in fact:
                request = LiveRequest(identity=client.identity, request_id=fact["inquiryId"], kind="inquiry",
                                      payload=InquiryPayload(question_id=fact["inquiryId"], question=fact["question"]))
                result = client.request(request, timeout_ms=fact.get("timeoutMs", 3000))
            else:
                result = client.observe(limit=fact.get("observeLimit", MAX_OBSERVE_LIMIT), inquiry_id=fact.get("inquiryId"),
                                        timeout_ms=fact.get("waitMs", 3000), fields=fact.get("fields"))
        finally:
            client.close()
        return encode_envelope({"accepted": result["observed"],
                                "resultFile": _result_file(key.directory(self.node.root), "inquiry", result)})

    def discover_harnesses(self, request):
        fact = self._decode("discover_harnesses", request)
        state = self.node.board_state or ensure_private_dir(self.node.root / "boards" / fact["boardId"])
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
                details[name] = {"discovery": current}
            available = current["available"] if current is not None else adapter.available()[0]
            if fact.get("includeCatalog") and available and adapter.model_discovery:
                from ...harness_selection import bound
                if current is not None:
                    with bound([current], environment=environment):
                        catalog = adapter.discover_models(state_dir=state)
                else:
                    catalog = adapter.discover_models(state_dir=state)
                details.setdefault(name, {})["catalog"] = catalog
            harnesses.append({"harness": name, "available": available})
        result = {"harnesses": harnesses}
        if details:
            directory = ensure_private_dir(self.node.root / "boards" / fact["boardId"])
            result["resultFile"] = _result_file(directory, "harnesses", details)
        return encode_envelope(result)

    def delete_sessions(self, request):
        fact = self._decode("delete_sessions", request)
        state = self.node.board_state or ensure_private_dir(self.node.root / "boards" / fact["boardId"])
        grouped = {}
        for session in fact["sessions"]:
            grouped.setdefault(session["harness"], set()).add(session["sessionId"])
        deleted = []
        for name, identifiers in grouped.items():
            result = registry.adapter(name).delete_sessions(sorted(identifiers), state_dir=state)
            deleted.extend({"harness": name, "sessionId": identifier}
                           for identifier in sorted(identifiers) if result[identifier] in {"deleted", "already-gone"})
        return encode_envelope({"deleted": deleted})


def _result_file(directory, kind, fact):
    # Each reply owns its file until the receiving client removes it.
    return publish_fact(directory, f"{kind}-{uuid.uuid4().hex}.json", canonical_json(fact).encode())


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
            else:
                raise BoardError("NODE_EXECUTION_OPERATION_UNBOUND", f"{method} has no local execution adapter")
        except BoardError as error:
            result = {"error": error.payload()}
        return encode_envelope(result)

    def harness_prepare(self, request):
        return self._delegate("harness_prepare", request)

    def maintenance_answer(self, request):
        return self._delegate("maintenance_answer", request)

    def profile_answer(self, request):
        return self._delegate("profile_answer", request)


class NodeDaemon:
    def __init__(self, root: Path, *, board_state=None, execution_operations=None):
        self.root = root.absolute()
        self.board_state = board_state
        self.runtime = None
        if board_state is not None:
            from ...install.runtime import runtime_identity
            self.runtime = runtime_identity()
        self.execution_operations = {} if execution_operations is None else execution_operations
        self.runtime_id = str(uuid.uuid4())
        self.draining = threading.Event()
        self.wake = threading.Event()
        self._stop_lock = threading.RLock()
        self._detach_at = None

    def _load(self):
        config = decode_strict_json(read_bytes(self.root / "node-config.json"))
        self.node_id = config["nodeId"]
        self.alias = config["nodeAlias"]
        self.boards = config["boards"]
        capacity = config["capacity"]
        if set(config) != {"nodeId", "nodeAlias", "capacity", "boards"} or not self.boards:
            raise ValueError("invalid node configuration")
        if not isinstance(self.alias, str) or not self.alias or type(capacity) is not int or not 1 <= capacity <= 256:
            raise ValueError("invalid node alias or node capacity")
        for board, token in self.boards.items():
            validate_node_identity(board, self.node_id)
            if not isinstance(token, str) or len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
                raise ValueError("board token must be 32 bytes encoded as lowercase hex")
            ensure_private_dir(self.root / "inbox" / board)
        if len(set(self.boards.values())) != len(self.boards):
            raise ValueError("board credentials must be distinct")
        self.ledger = Ledger(self.root / "node.sqlite3", self.node_id, capacity)

    def _supervisor(self):
        return Supervisor(self.root, self.ledger, self.archives, self.draining, board_state=self.board_state)

    def _board_admission(self, context):
        board = context.metadata.get(BOARD_ID_METADATA)
        supplied = context.metadata.get("token")
        expected = self.boards.get(board)
        if context.transport != "ipc" or expected is None or supplied is None or not secrets.compare_digest(
                supplied.encode(), expected.encode()):
            return cc.AdmissionDecision.deny("node board credential refused")
        if context.target == "dispatch_attempt" and context.call_id is None:
            return cc.AdmissionDecision.deny("dispatch requires a board-owned call_id")
        if context.call_id is not None:
            try:
                validate_call_id(context.call_id, board_id=board)
            except ValueError as error:
                return cc.AdmissionDecision.deny(str(error))
        return cc.AdmissionDecision.allow(extension=board)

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
        runtime = cc.Runtime()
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

    def run(self):
        # These runtimes are local-only. C-Two also reads environment and .env
        # relay settings when a route registers.
        os.environ.update(C2_RELAY_ANCHOR_ADDRESS="", C2_ENV_FILE="")
        if os.name == "nt":
            os.environ.pop("C2_IPC_ROOT", None)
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
                self._load()
                resources.callback(self.ledger.close)
                self.archives = Archives(self.root, self.ledger)
                self.archives.recover()
                self.supervisor = self._supervisor()
                _, private = self._register(resources, NodeExecutionSink, _ExecutionSink(self), "exec-ipc",
                                            self._execution_admission)
                registration, control = self._register(resources, NodeControl, _BoardControl(self),
                                                       "board-ipc", self._board_admission)
                publisher = registration.publisher("node_changed")
                fsync_json(sink_endpoint, private)
                resources.callback(sink_endpoint.unlink, missing_ok=True)
                fsync_json(endpoint, {**control, "nodeId": self.node_id, "pid": os.getpid()})
                resources.callback(endpoint.unlink, missing_ok=True)
            except Exception as error:
                fsync_json(startup_error, {"runtimeIdentity": self.runtime_id, "pid": os.getpid(),
                                           "error": str(error)})
                raise
            last = None
            while True:
                self.wake.clear()
                self.supervisor.tick()
                seq = self.ledger.sequence()
                if seq != last:
                    with encode_hint(seq) as hint:
                        publisher.publish(hint)
                    last = seq
                active = any(not row["stopped"] for row in self.ledger.unsettled())
                if self.draining.is_set() and (time.monotonic() >= self._detach_at or not active):
                    return
                timeout = 0.05 if active else 5.0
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
