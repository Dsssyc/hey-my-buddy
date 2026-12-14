"""Private IPC adapter used by a node-owned execution process."""
import os
from pathlib import Path
import time

import c_two as cc
from c_two import error as rpc_error

from ...json_codec import decode_strict_json
from ...private_files import read_bytes
from ...protocol.node_control import NodeExecutionSink, decode_response, encode_envelope, node_transport_failed


class ExecutionSinkClient:
    def __init__(self, credential: Path):
        value = decode_strict_json(read_bytes(credential))
        self.binding = value["attempt"]
        self.directory = Path(value["directory"])
        self._token = value["token"]
        self._endpoint = Path(value["endpointFile"])
        self._runtime = cc.Runtime()
        self._configured = False
        self._raw = None
        self._epoch = None

    @classmethod
    def from_environment(cls):
        return cls(Path(os.environ["HMB_NODE_EXECUTION"]))

    def call(self, method, *, retry_seconds=15.0, **facts):
        until = time.monotonic() + retry_seconds
        while True:
            try:
                return self._call(method, facts)
            except (FileNotFoundError, rpc_error.CCBaseError) as error:
                if isinstance(error, rpc_error.CCBaseError) and not (
                        isinstance(error, rpc_error.CallDeadlineExceeded) or node_transport_failed(error)):
                    raise
                self.close()
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.1, remaining))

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
                return decode_response(method, response)

    def close(self):
        if self._raw is not None:
            cc.close(self._raw)
            self._raw = None
