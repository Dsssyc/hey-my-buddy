"""Private IPC adapter used by a node-owned execution process."""
import os
import hashlib
from pathlib import Path
import threading
import time

import c_two as cc
from c_two import error as rpc_error

from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...private_files import read_bytes
from ...protocol.execution import LIVE, read_execution_receipt
from ...protocol.node_control import NodeExecutionSink, decode_sink_response, encode_envelope, node_transport_failed
from ...protocol.transport import is_transient_ipc_error
from .archive import publish_fact, stage_execution_artifacts


class ExecutionSinkClient:
    def __init__(self, credential: Path):
        value = decode_strict_json(read_bytes(credential))
        self.binding = value["attempt"]
        self.directory = Path(value["directory"])
        self.job_name = value.get("jobName")
        self._token = value["token"]
        self._endpoint = Path(value["endpointFile"])
        self._runtime = cc.Runtime(inherit_env=False)
        self._configured = False
        self._raw = None
        self._epoch = None
        self._lock = threading.Lock()

    @classmethod
    def from_environment(cls):
        return cls(Path(os.environ.pop("HMB_NODE_EXECUTION")))

    def call(self, method, *, retry_seconds=15.0, **facts):
        until = time.monotonic() + retry_seconds
        while True:
            try:
                with self._lock:
                    try:
                        return self._call(method, facts)
                    except (FileNotFoundError, rpc_error.CCBaseError):
                        self.close()
                        raise
            except (FileNotFoundError, rpc_error.CCBaseError) as error:
                if isinstance(error, rpc_error.CCBaseError) and not (
                        isinstance(error, rpc_error.CallDeadlineExceeded) or node_transport_failed(error)):
                    raise
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise BoardError("NODE_SINK_UNAVAILABLE", "Execution Node sink is unavailable") from error
                time.sleep(min(0.1, remaining))
            except BoardError as error:
                # The round and its digest are the Blackboard's replay identity.
                if method not in ("maintenance_answer", "profile_answer") or not (
                        is_transient_ipc_error(error) or error.code in (
                            "UPGRADE_IN_PROGRESS", "C_TWO_CALL_DEADLINE_EXCEEDED")):
                    raise
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.25, remaining))

    def _call(self, method, facts):
        endpoint = decode_strict_json(read_bytes(self._endpoint))
        if self._epoch != endpoint["runtimeIdentity"]:
            self.close()
        if self._raw is None:
            if not self._configured:
                self._runtime.set_local_endpoint(root=endpoint["ipcRoot"])
                self._configured = True
            self._raw = self._runtime.connect(NodeExecutionSink, name=endpoint["name"],
                                              address=endpoint["address"], timeout=2)
            self._epoch = endpoint["runtimeIdentity"]
        metadata = {"token": self._token}
        with cc.with_call_options(self._raw, metadata=metadata, timeout=5) as proxy:
            with encode_envelope(facts | self.binding) as request, getattr(proxy, method)(request) as response:
                return decode_sink_response(method, response)

    def close(self):
        if self._raw is not None:
            cc.close(self._raw)
            self._raw = None


class NodeExecutionClient:
    """The execution controller's callbacks, bound to one private node attempt."""

    def __init__(self, sink, state, adapter):
        self.sink = sink
        self.state = state
        self.adapter = adapter
        self.directory = sink.directory
        self._progress = {}
        self._artifacts = None

    def _check(self, attempt_id, generation):
        if (attempt_id, generation) != (self.sink.binding["attemptId"], self.sink.binding["generation"]):
            raise BoardError("STALE_GENERATION", "Execution callback belongs to another attempt")

    def _file(self, kind, value):
        raw = canonical_json(value).encode()
        return publish_fact(self.directory, f"{kind}-{hashlib.sha256(raw).hexdigest()}.json", raw)

    def progress(self, attempt_id, generation, nonce, *, process_identity=None, phase=None, data=None):
        self._check(attempt_id, generation)
        fact = {}
        if process_identity is not None:
            fact.update(identityConfirmed=True, processIdentity=self._file("identity", process_identity),
                        liveEndpoint=LIVE)
        if phase is not None:
            fact["phase"] = phase
        if data:
            self._progress.update(data)
            fact["progress"] = self._file("progress", self._progress)
            if "waitingReasonSeq" in self._progress:
                fact["waitingHintSeq"] = self._progress["waitingReasonSeq"]
        return self.sink.call("submit_progress", **fact)

    def submit_result(self, attempt_id, generation, nonce, receipt):
        self._check(attempt_id, generation)
        if self._artifacts is None:
            report = read_execution_receipt(self.directory, binding=self.sink.binding,
                                            sha256=receipt["sha256"])["report"]
            self._artifacts = stage_execution_artifacts(self.state, self.directory, self.sink.binding,
                                                        self.adapter, report)
        return self.sink.call("submit_result", receipt=receipt, artifacts=self._artifacts)

    def call(self, operation, params):
        self._check(params["attemptId"], params["generation"])
        method = {"harness_prepare": "harness_prepare", "cancel_state": "cancel_state",
                  "execution_maintenance": "maintenance_answer", "execution_profile": "profile_answer"}[operation]
        fields = {name: value for name, value in params.items()
                  if name not in ("attemptId", "generation", "nonce") and value is not None}
        result = self.sink.call(method, retry_seconds=120.0 if method in ("maintenance_answer", "profile_answer")
                                else 15.0, **fields)
        if method == "cancel_state" and result.get("stopPurpose") == "pause":
            result["stopInitiator"] = "pause"
        return result
