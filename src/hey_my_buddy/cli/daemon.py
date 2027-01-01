"""Compose the blackboard service and the embedded execution node."""
import os
import signal
import sys
import c_two as cc

from ..blackboard.catalog.local_sync import (
    local_catalog_digest, local_catalog_snapshot, local_refresh_harnesses, local_set_buddy_enabled,
)
from ..blackboard.service.daemon import Daemon, DRAIN_SECONDS_DEFAULT, atomic_json
from ..buddy.node.daemon import NodeRuntime
from ..buddy.node.ledger import Attempt
from ..errors import BoardError
from ..json_codec import canonical_json, decode_strict_json
from ..private_files import open_read
from ..protocol.node_client import publish_node_artifact
from ..protocol.node_control import MAX_CHUNK_BYTES, decode_catalog_snapshot
from ..protocol.transport import ServiceError
from ..state_root import check_state_root, get_state_dir
from ..text import configure_utf8_output


class LocalNode:
    is_local = True

    def __init__(self, node, node_id):
        self.runtime = node
        self.board_id = node.local_board_id
        self.node_id = node_id
        self.binding = {"boardId": self.board_id, "nodeId": self.node_id}
        self.client = self
        self._sequence = -1

    def bind_service(self, service):
        def callback(method):
            def execute(_key, fact):
                params = {name: value for name, value in fact.items() if name != "boardId"}
                return decode_strict_json(method(canonical_json(params | {"token": service.token})))
            return execute

        self.runtime.execution_operations = {
            "harness_prepare": callback(service.harness_prepare),
            "maintenance_answer": callback(service.execution_maintenance),
            "profile_answer": callback(service.execution_profile),
        }
        self.runtime.configure_catalog(
            snapshot=lambda: local_catalog_snapshot(service.store),
            refresh=lambda harnesses: local_refresh_harnesses(service, harnesses),
            enable=lambda changes: local_set_buddy_enabled(service.store, changes),
            digest=lambda: local_catalog_digest(service.store),
        )
        self.runtime.start()

    def call(self, method, fact=None, *, timeout=None, **fields):
        fact = self.binding | fields if fact is None else fact
        self._require_binding(fact)
        self.runtime.control._check_ledger(fact)
        return getattr(self.runtime.control, method).operation(self.runtime.control, fact)

    def _require_binding(self, fact):
        if fact["boardId"] != self.board_id or fact["nodeId"] != self.node_id:
            raise ValueError("Local node request belongs to another board or node")

    def dispatch_attempt(self, fact, *, suffix=None, on_sending=None):
        control = self.runtime.control
        self._require_binding(fact)
        control._check_ledger(fact)
        if on_sending is not None and on_sending() is False:
            return None
        return control.dispatch_attempt.operation(control, fact)

    def query_attempt(self, fact):
        return self.call("query_attempt", fact)

    def discover(self, name, *, manual_path=None, refresh=True, include_catalog=False, search_path=None):
        from ..buddy.harnesses import discovery, registry
        from ..harness_selection import bound
        from ..private_dirs import ensure_private_dir

        state = ensure_private_dir(self.runtime.attempt_state(self.board_id))
        environment = os.environ | {"HMB_STATE_DIR": str(state)}
        if search_path:
            environment["PATH"] = search_path
        adapter = registry.adapter(name)
        records = []
        details = {}
        if refresh or manual_path:
            current = discovery.discover(name, state_dir=state, manual_path=manual_path, environment=environment)
            records.append(current)
            details["discovery"] = current
        with bound(records, environment=environment):
            available = records[0]["available"] if records else adapter.available()[0]
            if include_catalog and available and adapter.model_discovery:
                details["catalog"] = adapter.discover_models(state_dir=state)
        return details

    def get_catalog_snapshot(self):
        return decode_catalog_snapshot(b"".join(self.call("get_catalog_snapshot")))

    def refresh_harnesses(self, harnesses=None):
        if harnesses is None:
            fields = {}
        elif isinstance(harnesses, str):
            fields = {"harness": harnesses}
        else:
            fields = {"harnesses": list(harnesses)}
        return decode_catalog_snapshot(b"".join(self.call("refresh_harnesses", **fields)))

    def set_local_buddy_enabled(self, changes):
        return self.call("set_local_buddy_enabled", changes=changes)

    def pull_archive(self, fact, destination, *, timeout=None):
        self._require_binding(fact)
        with self.runtime.archives.open(Attempt.from_fact(fact), fact["archiveSha256"]) as stream:
            publish_node_artifact(stream, destination, sha256=fact["archiveSha256"])
        return destination

    def next_change(self, node_id):
        self._sequence = self.runtime.next_change(self._sequence)
        return self._sequence

    def close(self):
        self.runtime.close()

    def freeze_admissions(self):
        self.runtime.freeze_admissions()

    def unresolved(self):
        return self.runtime.unresolved()

    def admit_remote(self, context, *, bridge_id):
        return self.runtime._board_admission(context, bridge_id=bridge_id)

    def register_relay(self, url, ipc_root, *, bridge_id):
        runtime = cc.Runtime(inherit_env=False)
        try:
            if ipc_root is not None:
                runtime.set_local_endpoint(root=ipc_root)
            runtime.set_relay_anchor(url)
            runtime.set_server(admission_hook=lambda context: self.runtime._board_admission(context, bridge_id=bridge_id),
                               max_payload_size=2 * MAX_CHUNK_BYTES,
                               outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
            generation = self.runtime.register_relay(runtime, bridge_id=bridge_id)
        except BaseException:
            runtime.shutdown(timeout=5)
            raise
        node = self.runtime

        class Registration:
            def connection_events(self):
                return runtime.connection_events()

            def shutdown(self, **options):
                try:
                    return runtime.shutdown(**options)
                finally:
                    node.unregister_relay(bridge_id, generation)

        return Registration()

    def workspace_root(self, **params):
        return self.runtime.workspace_root(**params)

    def inbound_workspace_leftovers(self):
        return self.runtime.inbound_workspace_leftovers()

    def cleanup_inbound_workspace(self, board_id, allocation_id, ledger_id, authorization_epoch, *, fingerprint=None):
        return self.runtime.cleanup_inbound_workspace(board_id, allocation_id, ledger_id, authorization_epoch,
                                                      fingerprint=fingerprint)

    def cleanup_old_cache(self, board_id, cache_id, ledger_id):
        return self.runtime.cleanup_old_cache(board_id, cache_id, ledger_id)

    def grant_inbound(self, record):
        return self.runtime.grant_inbound(record)

    def revoke_inbound(self, board_id):
        return self.runtime.revoke_inbound(board_id)

    def list_inbound_attempts(self, *, limit=100):
        return self.runtime.list_inbound_attempts(limit=limit)

    def list_inbound_peers(self):
        return self.runtime.list_inbound_peers()

    def stop_inbound_attempt(self, binding, *, ledger_id):
        return self.runtime.stop_inbound_attempt(binding, ledger_id=ledger_id)


def read_local_input(store, fact, destination):
    path = store.authorize_node_input(fact)
    with open_read(path) as stream:
        if os.fstat(stream.fileno()).st_size != fact["sizeBytes"]:
            raise BoardError("NODE_INPUT_MISMATCH", "Frozen input changed size")
        return publish_node_artifact(stream, destination, sha256=fact["sha256"])


def start_node(daemon, board_id, local):
    state = daemon.directory

    def relay_endpoint(bridge_id):
        if daemon.bridges is None:
            raise BoardError("C4_UNAVAILABLE", "Board networking is disabled")
        return daemon.bridges.endpoint(bridge_id)

    node = NodeRuntime(state / "local-node", local_board_id=board_id, board_state=state,
                       node_identity={"nodeId": local["node_id"], "nodeName": local["node_name"],
                                      "capacity": daemon.store.max_concurrent},
                       local_input=lambda fact, destination: read_local_input(daemon.store, fact, destination),
                       relay_endpoint=relay_endpoint, upgrading=daemon.store.upgrading,
                       catalog_snapshot=lambda: local_catalog_snapshot(daemon.store),
                       buddy_enable=lambda changes: local_set_buddy_enabled(daemon.store, changes),
                       catalog_digest=lambda: local_catalog_digest(daemon.store))
    return LocalNode(node, local["node_id"])


def main() -> int:
    configure_utf8_output()
    selected = os.environ.get("HMB_STATE_DIR")
    if not selected:
        sys.stderr.write("hey-my-buddy daemon: HMB_STATE_DIR is required\n")
        return 2
    try:
        directory = check_state_root(get_state_dir(selected), create=True)
    except BoardError as error:
        sys.stderr.write(f"hey-my-buddy: {error.code}: {error}\n")
        return 2
    try:
        daemon = Daemon(directory, start_node=start_node)
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_args: daemon.on_stop({"drainSeconds": DRAIN_SECONDS_DEFAULT}))
        return daemon.run()
    except RuntimeError as error:
        if not isinstance(error, BoardError):
            from c_two.error import CoreError
            from ..protocol.transport import local_rpc_error

            if isinstance(error, CoreError) and getattr(error, "io_kind", None) is not None:
                error = local_rpc_error(error)
            elif (getattr(error, "category", None) == "lifecycle"
                    and getattr(error, "lifecycle_kind", None) == "startup_timeout"):
                error = ServiceError("SERVICE_START_TIMEOUT", str(error))
            else:
                raise
        atomic_json(directory / "startup-error.json", error.payload())
        # An actionable, non-destructive failure: never fall back to an old
        # implementation and never rewrite records.
        sys.stderr.write(f"hey-my-buddy: {error.code}: {error}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
