"""Private execution facts and the local ExecutionLive channel."""
from __future__ import annotations

import json
import hashlib
import os
import threading
import time
from pathlib import Path

import c_two as cc

from ..private_files import publish_bytes
from ..paths import native_path
from ..errors import BoardError
from ..json_codec import canonical_json, decode_strict_json
from ..private_dirs import open_regular_fd
from . import rpc_config
from .contracts import ExecutionLive
from .process_identity import validate_process_identity, boot_id, _creation_time
from .run_identity import RunIdentity

LIVE = "execution-live.json"
RECEIPT = "result-receipt.json"
BUDGET = "execution-budget.json"

# Deterministic refusals at receipt reception or final result import. Other
# failures keep the durable receipt available for a later service retry.
REFUSED = frozenset({"MESSAGE_TOO_LARGE", "INVALID_ARGUMENT", "UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND",
                    "STALE_GENERATION", "ATTEMPT_FINISHED", "PRIVATE_PATH_UNSAFE", "RECEIPT_MISSING",
                    "RECEIPT_MISMATCH", "ARTIFACT_MISSING", "ARTIFACT_MISMATCH", "CONFLICT",
                    "ILLEGAL_TRANSITION", "REVISION_CONFLICT", "WORKSPACE_INVALID", "ANCESTOR_TERMINAL",
                    "SHUTDOWN_UNCONFIRMED", "PREPARATION_CONFLICT", "TURN_INVALID", "INVALID_WORKSPACE",
                    "WORKSPACE_MANIFEST_CHANGED", "WORKSPACE_CHANGED", "WORKSPACE_CONFLICT"})

def fsync_json(path: Path, value: dict, *, immutable: bool = False) -> None:
    """Serialize the execution envelope unchanged and publish complete bytes."""
    publish_bytes(path, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"), immutable=immutable)


def private_adapter(claim: dict) -> str:
    adapter = claim["task"]["spec"]["adapter"]
    return claim["decisionInput"]["buddy"]["harness"] if adapter == "decision" else adapter


def self_process_identity(job_name: str | None) -> dict:
    """Capture this execution process's own complete identity.

    A Windows execution reports the interpreter it runs in and the root Job it
    belongs to; a POSIX execution is itself the recorded session-leader root.
    """
    pid = os.getpid()
    started_at = _creation_time(pid)
    if started_at is None:
        raise BoardError("PROCESS_IDENTITY_UNKNOWN", "Execution creation time is unavailable")
    if os.name == "nt":
        if job_name is None:
            raise BoardError("PROCESS_IDENTITY_UNKNOWN", "Execution root Job name is missing")
        record = {"pid": pid, "startedAt": started_at, "jobName": job_name}
    else:
        if job_name is not None or os.getpgrp() != pid or os.getsid(pid) != pid:
            raise BoardError("PROCESS_IDENTITY_UNKNOWN", "Execution does not own its process session")
        record = {"bootId": boot_id(), "pid": pid, "startedAt": started_at, "jobName": None}
    return validate_process_identity(record)


def _private_json(path: Path, maximum: int = 32768) -> dict:
    fd = open_regular_fd(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise BoardError("INVALID_ARGUMENT", "Private execution material exceeds its bound")
    value = decode_strict_json(raw)
    if not isinstance(value, dict):
        raise BoardError("INVALID_ARGUMENT", "Private execution material must be an object")
    return value


def receipt_reference(directory: Path) -> dict:
    """Identify the durable receipt without putting its facts in an RPC frame."""
    path = Path(directory) / RECEIPT
    with os.fdopen(open_regular_fd(path, os.O_RDONLY), "rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": str(path), "sha256": digest}


def read_execution_receipt(directory: Path, *, binding: dict | None = None,
                           sha256: str | None = None, form: str = "current-report-v2") -> dict | None:
    try:
        descriptor = open_regular_fd(Path(directory) / RECEIPT, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        raw = stream.read()
    if sha256 is not None and hashlib.sha256(raw).hexdigest() != sha256:
        raise BoardError("RECEIPT_MISMATCH", "Execution receipt digest does not match")
    value = decode_strict_json(raw)
    if not isinstance(value, dict):
        raise BoardError("INVALID_ARGUMENT", "Execution receipt must be an object")
    if form == "current-report-v2":
        expected_fields = {"version", "attemptId", "generation", "taskId", "report", "createdAt"}
        if type(value.get("version")) is not int or value["version"] != 2:
            raise BoardError("INVALID_ARGUMENT", "Execution receipt has an invalid version")
    elif form == "archived-report-v1":
        expected_fields = {"attemptId", "generation", "taskId", "report", "createdAt"}
    else:
        raise BoardError("INVALID_ARGUMENT", "Unknown execution receipt form")
    if set(value) != expected_fields:
        raise BoardError("INVALID_ARGUMENT", "Execution receipt has an invalid shape")
    if (not isinstance(value["taskId"], str) or not value["taskId"]
            or not isinstance(value["attemptId"], str) or not value["attemptId"]
            or type(value["generation"]) is not int or value["generation"] <= 0
            or not isinstance(value["report"], dict)
            or not isinstance(value["createdAt"], str) or not value["createdAt"]):
        raise BoardError("INVALID_ARGUMENT", "Execution receipt has invalid fields")
    if binding is not None and any(value[key] != binding[key] for key in
                                   ("taskId", "attemptId", "generation")):
        raise BoardError("INVALID_ARGUMENT", "Execution receipt binding differs")
    return value


def execution_live_error(error: Exception) -> BoardError:
    """Preserve C-Two's diagnostic facts without inferring process death."""
    details = dict(getattr(error, "details", {}))
    for source in (error.__cause__, error):
        if source is None:
            continue
        for field in ("io_kind", "raw_os_error", "io_operation", "retryable", "transport_phase"):
            value = getattr(source, field, None)
            if value is not None:
                details[field] = value
    return BoardError("LIVE_UNAVAILABLE", "The execution endpoint is unavailable",
                      **{**details, "causeType": type(error).__name__, "cause": str(error)})


class ExecutionLiveClient:
    """One held proxy for every operation and its physical connection observation."""

    def __init__(self, identity: RunIdentity, *, address: str, name: str,
                 instance_id: str, token: str, state_dir: Path):
        self.identity = identity
        self.address = address
        self.name = name
        self.instance_id = instance_id
        self.token = token
        self.state_dir = Path(state_dir)
        self._closed = False
        self._lock = threading.Lock()
        self._peer = None
        self._runtime = None
        self.connection_observation = None

    def _frame(self, **values) -> str:
        return canonical_json({"identity": self.identity.to_payload(),
                               "instanceId": self.instance_id, "token": self.token, **values})

    def _call(self, method: str, timeout: float, **values) -> dict:
        try:
            with self._lock:
                if self._closed:
                    raise BoardError("LIVE_UNAVAILABLE", "The execution channel is closed")
                if self._peer is None:
                    # The channel owns its scoped runtime: one Node process serves
                    # several board state directories, and the process-global
                    # client domain freezes at its first selection.
                    runtime = cc.Runtime(inherit_env=False)
                    try:
                        runtime.set_local_endpoint(root=rpc_config.ipc_root(self.state_dir))
                        runtime.set_client(**rpc_config.CLIENT_BUDGETS)
                        peer = runtime.connect(ExecutionLive, name=self.name, address=self.address,
                                               timeout=timeout)
                        try:
                            self.connection_observation = cc.observe.connection_observation(peer)
                        except BaseException:
                            cc.close(peer)
                            raise
                    except BaseException:
                        runtime.shutdown(timeout=5)
                        raise
                    self._runtime = runtime
                    self._peer = peer
                peer = self._peer
            with cc.with_call_options(peer, timeout=timeout) as bounded:
                raw = getattr(bounded, method)(self._frame(**values))
        except Exception as error:
            raise execution_live_error(error) from error
        try:
            response = decode_strict_json(raw)
        except (TypeError, ValueError, RecursionError) as error:
            raise BoardError("LIVE_UNAVAILABLE", "The execution endpoint returned invalid JSON") from error
        if not isinstance(response, dict):
            raise BoardError("LIVE_UNAVAILABLE", "The execution endpoint returned an invalid frame")
        return response

    def connect(self) -> None:
        # A physical connection alone has not authenticated the private token.
        # observe also answers before a native run is bound to the execution.
        self.observe(limit=1, timeout_ms=1000)

    def stop(self, initiator: str = "unknown", grace_deadline: float | None = None,
             force: bool = False) -> dict:
        response = self._call("stop", 1.0, initiator=initiator,
                              graceDeadline=grace_deadline, force=force)
        if response != {"accepted": True}:
            raise BoardError("LIVE_UNAVAILABLE", "The execution stop reply is invalid")
        return response

    def request(self, request, *, timeout_ms: int) -> dict:
        request_payload = request.to_payload() if hasattr(request, "to_payload") else request
        return self._call("send", timeout_ms / 1000 + 1,
                          request=request_payload, timeoutMs=timeout_ms,
                          deadlineMonotonic=time.monotonic() + timeout_ms / 1000)

    def observe(self, *, after_seq=None, limit=None, timeout_ms=3000,
                fields=None, inquiry_id=None) -> dict:
        return self._call("observe", timeout_ms / 1000 + 1,
                          afterSeq=after_seq, limit=limit, fields=fields, inquiryId=inquiry_id)

    def capabilities(self) -> dict:
        return self._call("capabilities", 5.0)

    def close(self, reason: str = "service-detached") -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            peer, runtime = self._peer, self._runtime
            self._peer = self._runtime = None
        if peer is not None:
            cc.close(peer)
        if runtime is not None:
            runtime.shutdown(timeout=5)


def read_execution_endpoint(directory: Path, identity: RunIdentity, *, state_dir: Path,
                            process_identity: dict | None = None) -> ExecutionLiveClient | None:
    """Read a private descriptor and bind it to the expected attempt identity."""
    try:
        value = _private_json(Path(directory) / LIVE)
    except FileNotFoundError:
        return None
    if set(value) != {"identity", "processIdentity", "descriptor", "token"}:
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint material has an invalid shape")
    actual = RunIdentity.from_payload(value["identity"])
    if actual != identity:
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint identity does not match")
    observed_process_identity = validate_process_identity(value["processIdentity"])
    if process_identity is not None and observed_process_identity != process_identity:
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint process identity differs")
    descriptor = value["descriptor"]
    if not isinstance(descriptor, dict) or set(descriptor) != {
            "address", "name", "instanceId", "hostPid", "endpointCredential"}:
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint descriptor is invalid")
    if (not isinstance(descriptor["address"], str) or not descriptor["address"]
            or len(descriptor["address"]) > 256 or not isinstance(descriptor["name"], str)
            or not descriptor["name"] or len(descriptor["name"]) > 128
            or not isinstance(descriptor["instanceId"], str)
            or len(descriptor["instanceId"]) != 64
            or any(c not in "0123456789abcdef" for c in descriptor["instanceId"])):
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint descriptor is invalid")
    if type(descriptor["hostPid"]) is not int or descriptor["hostPid"] != observed_process_identity["pid"]:
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint host PID differs")
    credential = cc.endpoint.EndpointCredential.from_json(descriptor["endpointCredential"])
    trusted = cc.endpoint.local_endpoint_context(root=rpc_config.ipc_root(state_dir, create=False))
    if credential.address != descriptor["address"] or (
            credential.context.platform, credential.context.namespace_id, credential.context.root) != (
            trusted.platform, trusted.namespace_id, trusted.root):
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint credential differs")
    token = value["token"]
    if not isinstance(token, str) or len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
        raise BoardError("LIVE_UNAVAILABLE", "Execution endpoint token is invalid")
    return ExecutionLiveClient(identity, address=descriptor["address"], name=descriptor["name"],
                               instance_id=descriptor["instanceId"], token=token, state_dir=state_dir)


def cleanup_execution_endpoint(directory: Path, process_identity: dict, *, state_dir: Path,
                               stopped_evidence: str) -> dict:
    """Reap an endpoint after the caller has verified the execution is gone."""
    expected = validate_process_identity(process_identity)
    if stopped_evidence not in ("boot-changed", "identity-absent", "creator-reaped", "job-empty"):
        return {"status": "unverified", "reason": "execution-still-present-or-unknown"}
    path = Path(directory) / LIVE
    try:
        value = _private_json(path)
    except FileNotFoundError:
        return {"status": "already-absent", "reason": None}
    except (BoardError, OSError, ValueError, RecursionError):
        return {"status": "unverified", "reason": "endpoint-material-invalid"}
    if set(value) != {"identity", "processIdentity", "descriptor", "token"}:
        return {"status": "unverified", "reason": "endpoint-material-invalid"}
    try:
        actual = validate_process_identity(value["processIdentity"])
    except (BoardError, KeyError):
        return {"status": "unverified", "reason": "endpoint-material-invalid"}
    if actual != expected:
        return {"status": "unverified", "reason": "process-identity-mismatch"}
    descriptor = value["descriptor"]
    if not isinstance(descriptor, dict) or descriptor.get("hostPid") != expected["pid"]:
        return {"status": "unverified", "reason": "endpoint-host-mismatch"}
    try:
        credential = cc.endpoint.EndpointCredential.from_json(descriptor.get("endpointCredential"))
    except (ValueError, TypeError):
        return {"status": "unverified", "reason": "endpoint-credential-invalid"}
    context = cc.endpoint.local_endpoint_context(root=rpc_config.ipc_root(state_dir, create=False))
    if credential.address != descriptor.get("address") or (
            credential.context.platform, credential.context.namespace_id, credential.context.root) != (
            context.platform, context.namespace_id, context.root):
        return {"status": "unverified", "reason": "endpoint-domain-mismatch"}
    result = cc.endpoint.reap_endpoint(descriptor["address"], credential, context=context)
    if result["status"] in ("reaped", "already-absent", "not-applicable"):
        native_path(path).unlink(missing_ok=True)
    return result
