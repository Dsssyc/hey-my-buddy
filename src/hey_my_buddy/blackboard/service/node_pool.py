"""Own the Board's connection to each trusted execution node."""
from threading import Lock, Thread
import time

from c_two.error import CCBaseError, CallDeadlineExceeded, CoreError

from ...errors import BoardError
from ...protocol.c4_relay import node_credential_path, read_private_json
from ...protocol.node_client import NodeClient, NodeEndpoint, NodeTarget


class _NodeHandle:
    def __init__(self, board_id, node_id, client):
        self.board_id = board_id
        self.node_id = node_id
        self.client = client
        self.is_local = False
        self.binding = {"boardId": board_id, "nodeId": node_id}

    def set_local_buddy_enabled(self, changes):
        return self.call("set_local_buddy_enabled", changes=changes)

    def call(self, method, *, timeout=None, **fields):
        try:
            return self.client.call(method, self.binding | fields, timeout=timeout)
        except CCBaseError as error:
            details = getattr(error, "details", {})
            code = details.get("error_code") if isinstance(details, dict) else None
            if isinstance(code, str) and code:
                raise BoardError(code, str(error), nodeId=self.node_id) from error
            raise BoardError("NODE_CONTROL_UNAVAILABLE", f"Could not complete {method} on the execution node",
                             nodeId=self.node_id, transportCode=getattr(error, "code", None),
                             transportTimeout=isinstance(error, CallDeadlineExceeded) or
                             (isinstance(error, CoreError) and isinstance(error.semantic, CallDeadlineExceeded))) from error

    def inspect_workspaces(self, allocation_ids):
        return self.call("inspect_workspaces", allocationIds=list(allocation_ids))

    def cleanup_workspace(self, allocation_id, ledger_id, *, fingerprint=None):
        fields = {"allocationId": allocation_id, "ledgerId": ledger_id}
        if fingerprint is not None:
            fields["fingerprint"] = fingerprint
        return self.call("cleanup_workspace", **fields)

    def get_catalog_snapshot(self):
        try:
            return self.client.get_catalog_snapshot(self.binding)
        except CCBaseError as error:
            details = getattr(error, "details", {})
            code = details.get("error_code") if isinstance(details, dict) else None
            if isinstance(code, str) and code:
                raise BoardError(code, str(error), nodeId=self.node_id) from error
            raise BoardError("NODE_CONTROL_UNAVAILABLE",
                             "Could not complete get_catalog_snapshot on the execution node",
                             nodeId=self.node_id, transportCode=getattr(error, "code", None)) from error

    def refresh_harnesses(self, harnesses=None):
        if harnesses is None:
            fields = {}
        elif isinstance(harnesses, str):
            fields = {"harness": harnesses}
        else:
            fields = {"harnesses": list(harnesses)}
        try:
            return self.client.refresh_harnesses(self.binding | fields)
        except CCBaseError as error:
            details = getattr(error, "details", {})
            code = details.get("error_code") if isinstance(details, dict) else None
            if isinstance(code, str) and code:
                raise BoardError(code, str(error), nodeId=self.node_id) from error
            raise BoardError("NODE_CONTROL_UNAVAILABLE",
                             "Could not complete refresh_harnesses on the execution node",
                             nodeId=self.node_id, transportCode=getattr(error, "code", None)) from error


class NodePool:
    def __init__(self, store, local, *, bridges):
        self.store = store
        self.local = local
        self._bridges = bridges
        self._lock = Lock()
        self._remotes = {}
        self._closed = False

    def active_ids(self):
        return tuple(node["nodeId"] for node in self.store.list_nodes() if node["trustState"] == "active")

    def _endpoint(self, node_id, bridge_id, route):
        if self._bridges is None or bridge_id is None:
            raise BoardError("C4_UNAVAILABLE", "Board networking is disabled", nodeId=node_id)
        live = self._bridges.endpoint(bridge_id)
        return NodeEndpoint(node_id, live["url"], live["ipcRoot"], route)

    def candidate(self, node_id, route, token, *, bridge_id):
        """Connect with credentials that have yet to be verified and committed."""
        client = NodeClient(self.local.board_id, {
            node_id: NodeTarget(token, lambda: self._endpoint(node_id, bridge_id, route)),
        }, timeout=5)
        return _NodeHandle(self.local.board_id, node_id, client)

    def get(self, node_id, *, require_relay=True):
        if node_id == self.local.node_id:
            return self.local
        try:
            row = self.store.node_record(node_id)
        except BoardError as error:
            if error.code != "NOT_FOUND":
                raise
            raise BoardError("NODE_UNPAIRED", "Execution node is not paired", nodeId=node_id) from error
        if row["trust_state"] != "active":
            raise BoardError("NODE_REVOKED", "Execution node is not trusted", nodeId=node_id)
        try:
            credentials = read_private_json(node_credential_path(self.store.directory, node_id))
        except FileNotFoundError as error:
            raise BoardError("NODE_UNPAIRED", "Execution node credentials are unavailable", nodeId=node_id) from error
        if credentials["relayRoute"] != row["relay_route"]:
            raise BoardError("NODE_UNPAIRED", "Committed node route and credentials differ", nodeId=node_id)
        bridge_id = row["bridge_id"]
        if bridge_id is None or self._bridges is None:
            raise BoardError("C4_UNAVAILABLE", "The execution node has no bridge", nodeId=node_id)
        self._bridges.config(bridge_id)
        try:
            endpoint = self._bridges.endpoint(bridge_id)
        except BoardError:
            if require_relay:
                raise
            endpoint = None
        key = (bridge_id, credentials["relayRoute"], credentials["token"],
               endpoint['ipcRoot'] if endpoint is not None else None)
        with self._lock:
            if self._closed:
                raise BoardError("C4_UNAVAILABLE", "Execution node pool is closed", nodeId=node_id)
            previous = self._remotes.get(node_id)
            if previous is not None and previous[0] == key:
                return previous[1]
            handle = self.candidate(node_id, key[1], key[2], bridge_id=bridge_id)
            self._remotes[node_id] = key, handle
        if previous is not None:
            self._retire(previous[1].client)
        return handle

    def forget(self, node_id):
        with self._lock:
            entry = self._remotes.get(node_id)
            if entry is None:
                return
            del self._remotes[node_id]
        self._retire(entry[1].client)

    def reset_network(self):
        with self._lock:
            remotes, self._remotes = self._remotes, {}
        for _, handle in remotes.values():
            self._retire(handle.client)

    def retire_bridge(self, bridge_id):
        with self._lock:
            retired = [entry for entry in self._remotes.values() if entry[0][0] == bridge_id]
            self._remotes = {node: entry for node, entry in self._remotes.items() if entry[0][0] != bridge_id}
        for _, handle in retired:
            self._retire(handle.client)

    def close(self):
        with self._lock:
            self._closed = True
        self.reset_network()

    @staticmethod
    def _retire(client):
        if client.close():
            return

        def drain():
            while not client.close():
                time.sleep(0.25)

        Thread(target=drain, name="retire-node-client", daemon=True).start()
