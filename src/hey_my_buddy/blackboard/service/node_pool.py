"""Own the Board's connection to each trusted execution node."""
from threading import Lock, Thread
import time

from c_two.error import CCBaseError

from ...errors import BoardError
from ...protocol.c4_relay import node_credential_path, read_private_json
from ...protocol.node_client import NodeClient, NodeEndpoint, NodeTarget


class _NodeHandle:
    def __init__(self, board_id, node_id, client, *, local=None):
        self.board_id = board_id
        self.node_id = node_id
        self.client = client
        self.is_local = local is not None
        self.binding = {"boardId": board_id, "nodeId": node_id}
        self._local = local

    def call(self, method, *, timeout=None, **fields):
        try:
            return self.client.call(method, self.binding | fields, timeout=timeout)
        except CCBaseError as error:
            raise BoardError("NODE_CONTROL_UNAVAILABLE", f"Could not complete {method} on the execution node",
                             nodeId=self.node_id, transportCode=getattr(error, "code", None)) from error

    def discover(self, harness, *, manual_path=None, refresh=True, include_catalog=False, search_path=None):
        fields = {"harness": harness, "refresh": refresh, "includeCatalog": include_catalog}
        if manual_path is not None:
            fields["manualPath"] = manual_path
        if self.is_local and search_path:
            fields["searchPath"] = search_path
        return self.client.discover_harnesses(self.binding | fields)["details"][harness]

    def ensure(self, *, timeout):
        self._local.ensure(timeout=timeout)


class NodePool:
    def __init__(self, store, local, *, relay):
        self.store = store
        self.local = _NodeHandle(local.board_id, local.node_id, local.client, local=local)
        self._relay = relay
        self._lock = Lock()
        self._remotes = {}
        self._closed = False

    def active_ids(self):
        return tuple(node["nodeId"] for node in self.store.list_nodes() if node["trustState"] == "active")

    def _endpoint(self, node_id, route):
        relay = self._relay()
        if relay is None:
            raise BoardError("C4_UNAVAILABLE", "Board networking is disabled", nodeId=node_id)
        live = relay.endpoint()
        return NodeEndpoint(node_id, live["url"], live["ipcRoot"], route)

    def candidate(self, node_id, route, token):
        """Connect with credentials that have yet to be verified and committed."""
        client = NodeClient(self.local.board_id, {
            node_id: NodeTarget(token, lambda: self._endpoint(node_id, route)),
        }, timeout=2)
        return _NodeHandle(self.local.board_id, node_id, client)

    def get(self, node_id, *, require_relay=True):
        if node_id == self.local.node_id:
            return self.local
        with self._lock:
            if self._closed:
                raise BoardError("C4_UNAVAILABLE", "Execution node pool is closed", nodeId=node_id)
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
            if require_relay:
                self._endpoint(node_id, row["relay_route"])
            elif self._relay() is None:
                raise BoardError("C4_UNAVAILABLE", "Board networking is disabled", nodeId=node_id)
            key = credentials["relayRoute"], credentials["token"]
            previous = self._remotes.get(node_id)
            if previous is not None and previous[0] == key:
                return previous[1]
            handle = self.candidate(node_id, *key)
            self._remotes[node_id] = key, handle
        if previous is not None:
            self._retire(previous[1].client)
        return handle

    def forget(self, node_id, *, current=None):
        with self._lock:
            entry = self._remotes.get(node_id)
            if entry is None or entry[0] == current:
                return
            del self._remotes[node_id]
        self._retire(entry[1].client)

    def reset_network(self):
        with self._lock:
            remotes, self._remotes = self._remotes, {}
        for _, handle in remotes.values():
            self._retire(handle.client)

    def close(self):
        with self._lock:
            self._closed = True
        self._retire(self.local.client)
        self.reset_network()

    @staticmethod
    def _retire(client):
        if client.close():
            return

        def drain():
            while not client.close():
                time.sleep(0.25)

        Thread(target=drain, name="retire-node-client", daemon=True).start()
