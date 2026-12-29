"""Process cutpoints for real IPC tests. All C-Two calls remain live."""
from contextlib import closing, ExitStack
import os
import platform
import signal
import time
from pathlib import Path
import secrets
import threading
import uuid

import c_two as cc
import sys

from hey_my_buddy import workspace
from hey_my_buddy.buddy.node import archive, daemon, supervisor
from hey_my_buddy.errors import BoardError
from hey_my_buddy.paths import native_path
from hey_my_buddy.protocol.c4_relay import C4RelaySupervisor, read_private_json, write_private_json
from hey_my_buddy.protocol.node_control import MAX_CHUNK_BYTES, NodeControl
from hey_my_buddy.buddy.node.ledger import Ledger

from buddy.node.fixture_execution import wait_for


class CutpointSupervisor(supervisor.Supervisor):
    def _observe(self, key, identity):
        directory = key.directory(self.root) / "files"
        if (directory / "observe-race").exists():
            (directory / "observe-race").unlink()
            (directory / "observing").touch()
            wait_for(directory / "acknowledged")
            until = time.monotonic() + 5
            while True:
                code, evidence = super()._observe(key, identity)
                if evidence in {"identity-absent", "job-empty"}:
                    return code, evidence
                if time.monotonic() >= until:
                    raise TimeoutError("execution did not exit during the observation")
                time.sleep(0.01)
        return super()._observe(key, identity)


class CutpointArchives(archive.Archives):
    def finish_sealing(self, key):
        if (self.root / "block-seal").exists():
            (self.root / "sealing").touch()
            wait_for(self.root / "release-seal")
        super().finish_sealing(key)


class CutpointControl(daemon._BoardControl):
    def pull_archive(self, request):
        stream = super().pull_archive(request)
        with closing(stream):
            yield next(stream)
            if (self.node.root / "block-stream").exists():
                (self.node.root / "stream-blocked").touch()
                wait_for(self.node.root / "release-stream")
            yield from stream

    def node_info(self, request):
        if (self.node.root / "block-info").exists():
            (self.node.root / "block-info").unlink()
            (self.node.root / "info-blocked").touch()
            wait_for(self.node.root / "release-info")
        return super().node_info(request)


class CutpointNode(daemon.NodeRuntime):
    def fetch_input(self, key, reference, destination, *, cancelled=None):
        if (self.root / "block-input").exists():
            (self.root / "input-blocked").touch()
            wait_for(self.root / "release-input")
        return super().fetch_input(key, reference, destination, cancelled=cancelled)

    def _supervisor(self):
        return CutpointSupervisor(self.root, self.ledger, self.archives, self._closing,
                                  board_state=self.board_state, local_board_id=self.local_board_id, fetch_input=self.fetch_input,
                                  wake=self.wake.set, managed=self.workspaces)


def configure_peer(params):
    root = Path(params["stateDir"])
    path = root / "node-config.json"
    try:
        config = read_private_json(path)
    except FileNotFoundError:
        node_id = str(uuid.uuid4())
        config = {"nodeId": node_id, "nodeName": params["nodeName"], "capacity": 4,
                  "relayRoute": f"hmb-node-{node_id}", "boards": {}}
    board = params["boardId"]
    token = secrets.token_hex(32)
    existing = config["boards"].get(board)
    bridge_id = params.get("bridgeId")
    if bridge_id is None and isinstance(existing, dict):
        bridge_id = existing.get("bridgeId")
    if bridge_id is None:
        bridge_id = str(uuid.uuid4())
    config["boards"][board] = {"token": token, "peerNodeId": params.get("peerNodeId", board),
                               "peerNodeName": "fixture", "pairedAt": "fixture", "state": "active",
                               "bridgeId": bridge_id}
    if "network" in params:
        config["network"] = params["network"]
    write_private_json(path, config)
    ledger = Ledger(root / "node.sqlite3", config["nodeId"], config["capacity"], ledger_id=config.get("ledgerId"))
    config["ledgerId"] = ledger.ledger_id
    ledger.close()
    write_private_json(path, config)
    return {name: config[name] for name in ("nodeId", "nodeName", "relayRoute", "ledgerId")} | {
        "boardId": board, "token": token}


def run_node(root, *, board_state=None, strict=False):
    config = read_private_json(root / "node-config.json")
    local_board = next(iter(config["boards"])) if board_state is not None else None
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    stop_path = root / "close-fixture"
    stop_path.unlink(missing_ok=True)
    with ExitStack() as resources:
        relay = None
        local_input = None
        if board_state is not None and (board_state / "board.sqlite3").exists():
            from hey_my_buddy.blackboard.store.store import BoardStore
            from hey_my_buddy.cli.daemon import read_local_input
            store = BoardStore(board_state)
            resources.callback(store.db.close)
            local_input = lambda fact, destination: read_local_input(store, fact, destination)
        catalog_callbacks = {}
        fixture_local_board = local_board
        if local_board is None:
            # The standalone fixture still owns its committed local board catalog
            # so single-source NodeControl catalog operations work end to end.
            from hey_my_buddy.blackboard.catalog import local_sync
            from hey_my_buddy.blackboard.service.live_registry import LiveRegistry
            from hey_my_buddy.blackboard.service.service import BoardService
            from hey_my_buddy.blackboard.store.store import BoardStore
            from hey_my_buddy.protocol.contracts import CONTRACT_VERSION
            board_root = root / "board"
            store = BoardStore(board_root)
            store.initialize()
            resources.callback(store.db.close)
            with store.db.write() as db:
                db.execute("UPDATE execution_nodes SET node_id=?,node_name=?,platform=?,arch=? WHERE is_local=1",
                           (config["nodeId"], config["nodeName"], sys.platform, platform.machine()))
            from hey_my_buddy.blackboard.store.db import board_id
            with store.db.read() as db:
                local_board = board_id(db)
            registry = LiveRegistry()
            resources.callback(registry.close)
            service = BoardService(
                store, live_registry=registry, token="fixture-catalog", control={
                    "contract_version": CONTRACT_VERSION, "runtime": "fixture"},
                on_stop=lambda _params: {}, on_restart=lambda _params: {},
                automatic_discovery=False, node=None, nodes=None)
            resources.callback(service.harnesses.close)
            catalog_callbacks = {
                "catalog_snapshot": lambda: local_sync.local_catalog_snapshot(store),
                "catalog_refresh": lambda harnesses: local_sync.local_refresh_harnesses(service, harnesses),
                "buddy_enable": lambda changes: local_sync.local_set_buddy_enabled(store, changes),
                "catalog_digest": lambda: local_sync.local_catalog_digest(store),
            }
        def relay_endpoint(_bridge_id):
            if relay is None:
                raise BoardError("NODE_INPUT_UNAVAILABLE", "Fixture bridge is starting")
            return relay.endpoint()

        node = CutpointNode(root, board_state=board_state, local_board_id=local_board,
                            local_input=local_input, relay_endpoint=relay_endpoint,
                            **catalog_callbacks)
        node.start()
        resources.callback(node.close)
        node.control = CutpointControl(node)
        if config.get("network"):
            bridge_id = next(entry["bridgeId"] for entry in config["boards"].values() if isinstance(entry, dict))
            def register(url, ipc_root):
                runtime = cc.Runtime(inherit_env=False)
                runtime.set_local_endpoint(root=ipc_root)
                runtime.set_relay_anchor(url)
                runtime.set_server(admission_hook=lambda context: node._board_admission(context, bridge_id=bridge_id),
                                   max_payload_size=2 * MAX_CHUNK_BYTES,
                                   outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
                generation = node.register_relay(runtime, bridge_id=bridge_id)

                class Registration:
                    def connection_events(self):
                        return runtime.connection_events()

                    def shutdown(self, **options):
                        try:
                            return runtime.shutdown(**options)
                        finally:
                            node.unregister_relay(bridge_id, generation)
                return Registration()

            relay = C4RelaySupervisor(root / "network", config["network"], register)
            relay.start()
            resources.callback(relay.stop)
        else:
            def admit(context):
                if fixture_local_board is None or strict:
                    bridge_id = next((entry.get("bridgeId") for entry in config["boards"].values()
                                      if isinstance(entry, dict)), None)
                    return node._board_admission(context, bridge_id=bridge_id)
                # The fixture also drives command executions for a second board
                # over private IPC. Production only registers the remote hook.
                from hey_my_buddy.protocol.node_control import BOARD_ID_METADATA
                board = context.metadata.get(BOARD_ID_METADATA)
                entry = config["boards"].get(board)
                expected = entry.get("token") if isinstance(entry, dict) else entry
                if expected != context.metadata.get("token") or board is None:
                    return cc.AdmissionDecision.deny("test credential refused")
                if context.target == "dispatch_attempt" and context.call_id is None:
                    return cc.AdmissionDecision.deny("dispatch requires a board-owned call_id")
                from hey_my_buddy.protocol.node_control import validate_call_id
                if context.call_id is not None:
                    try:
                        validate_call_id(context.call_id, board_id=board)
                    except ValueError as error:
                        return cc.AdmissionDecision.deny(str(error))
                return cc.AdmissionDecision.allow(extension=board)

            if fixture_local_board is not None and not strict:
                def decode(method, request):
                    board = cc.current_call_context().extension
                    return node.control._check_ledger(daemon._request(method, request, board, node.node_id))
                node.control._decode = decode
            registration, endpoint = node._register(resources, NodeControl, node.control, "test-ipc", admit)
            node._publishers[("fixture", "fixture")] = registration.publisher("node_changed")
            publication = root / "node.json"
            write_private_json(publication, endpoint | {"nodeId": node.node_id, "pid": os.getpid()})
            resources.callback(publication.unlink, missing_ok=True)
        while not stop.wait(.05) and not stop_path.exists():
            pass


def main():
    daemon.Archives = CutpointArchives
    root = Path(sys.argv[1])
    state_arg = sys.argv[2] if len(sys.argv) > 2 else str(root)
    board_state = None if state_arg == "--remote" else Path(state_arg)
    if os.environ.get("HMB_FAULT_EXECUTION_MODE"):
        supervisor.ENTRY_MODULES["hey_my_buddy"]["execution"] = "buddy.node.fixture_execution"
    real_popen = supervisor.owned_popen
    real_write = supervisor.fsync_json
    real_publish = archive.publish_bytes
    real_finish_output = workspace._finish_output

    def held_publish(path, *args, **kwargs):
        if path.name == "archive.ready" and (root / "block-ready").exists():
            (root / "ready-blocked").touch()
            wait_for(root / "release-ready")
        return real_publish(path, *args, **kwargs)

    def held_finish_output(repository, output, directory, *, manifest, fresh=False, portable=False):
        # The portable commit and pending record are durable at this point.
        # The published output ref and the interrupted archive still depend on
        # finishing the seal.
        if fresh and "scopeViolations" in output["snapshot"] and (root / "block-portable-seal").exists():
            real_write(root / "portable-sealing", {"commit": output["commit"], "attemptId": output["attemptId"]})
            wait_for(root / "release-portable-seal")
        return real_finish_output(repository, output, directory, manifest=manifest, fresh=fresh, portable=portable)

    def held_write(path, *args, **kwargs):
        if path.name == "spawn.intent" and (root / "block-admission").exists():
            (root / "admitted").touch()
            wait_for(root / "release-admission")
        return real_write(path, *args, **kwargs)

    def held_popen(argv, **kwargs):
        if (root / "block-intent").exists():
            (root / "intent-written").touch()
            wait_for(root / "release-intent")
        if (root / "block-marker").exists():
            stage = """import os, sys
from pathlib import Path
import secrets
import threading
import uuid

import c_two as cc
from buddy.node.fixture_execution import wait_for
root = Path(sys.argv[1])
(root / "popen-returned").touch()
wait_for(root / "release-marker")
os.execv(sys.argv[2], sys.argv[2:])
"""
            argv = [sys.executable, "-c", stage, str(root), *argv]
        process = real_popen(argv, **kwargs)
        if (root / "record-spawns").exists():
            credential = read_private_json(Path(kwargs["env"]["HMB_NODE_EXECUTION"]))
            path = native_path(Path(credential["directory"]).parent / "node-spawns")
            with path.open("a", encoding="utf-8") as log:
                log.write(f"{process.pid}\n")
                log.flush()
                os.fsync(log.fileno())
        return process

    supervisor.owned_popen = held_popen
    supervisor.fsync_json = held_write
    archive.publish_bytes = held_publish
    workspace._finish_output = held_finish_output
    run_node(root, board_state=board_state)


if __name__ == "__main__":
    main()
