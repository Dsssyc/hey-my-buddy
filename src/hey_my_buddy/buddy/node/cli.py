"""Node-machine operations. These commands do not contact a Blackboard."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import signal
import uuid

from ...errors import BoardError
from ...private_dirs import open_lock_fd
from ...protocol.c4_relay import read_private_json, write_private_json
from ...protocol.schemas import normalize_node_alias
from ...state_root import check_state_root
from .ledger import Ledger


@contextmanager
def node_config_lock(root):
    descriptor = open_lock_fd(root / "node-config.lock")
    try:
        yield
    finally:
        os.close(descriptor)


def node_init(params):
    root = check_state_root(Path(params["stateDir"]), create=True)
    path = root / "node-config.json"
    name = normalize_node_alias(params["nodeName"], is_local=False)
    board_id = params["boardId"]
    token = secrets.token_hex(32)
    with node_config_lock(root):
        try:
            config = read_private_json(path)
        except FileNotFoundError:
            node_id = str(uuid.uuid4())
            config = {"nodeId": node_id, "nodeName": name, "capacity": 4, "boards": {},
                      "relayRoute": f"hmb-node-{node_id}", "boardInputs": {}}
        if "relayRoute" not in config:
            raise BoardError("INVALID_ARGUMENT", "Standalone commands require a standalone node state directory")
        config.pop("nodeAlias", None)
        config["nodeName"] = name
        config["capacity"] = params.get("capacity") or config["capacity"]
        config["boards"][board_id] = token
        config["boardInputs"][board_id] = {"route": f"hmb-board-input-{board_id}"}
        if params.get("network") is not None:
            network = {key: value for key, value in params["network"].items() if value is not None}
            network.setdefault("relayId", (config.get("network") or {}).get("relayId", config["relayRoute"]))
            config["network"] = network
        if "ledgerId" not in config:
            # Preserve the node identity if initialization stops between the two publications.
            write_private_json(path, config)
        ledger = Ledger(root / "node.sqlite3", config["nodeId"], config["capacity"],
                        ledger_id=config.get("ledgerId"))
        try:
            config["ledgerId"] = ledger.ledger_id
        finally:
            ledger.close()
        write_private_json(path, config)
    return {key: config[key] for key in ("nodeId", "nodeName", "relayRoute", "ledgerId")} | {
        "boardId": board_id, "token": token}


def node_rotate_key(params):
    root = check_state_root(Path(params["stateDir"]))
    path = root / "node-config.json"
    board_id = params["boardId"]
    with node_config_lock(root):
        config = read_private_json(path)
        if "relayRoute" not in config:
            raise BoardError("INVALID_ARGUMENT", "Standalone commands require a standalone node state directory")
        if board_id not in config["boards"]:
            raise BoardError("NOT_FOUND", "Board is not paired with this execution node", boardId=board_id)
        token = secrets.token_hex(32)
        config["boards"][board_id] = token
        write_private_json(path, config)
    return {"nodeId": config["nodeId"], "boardId": board_id, "token": token, "rotated": True}


def node_run(params):
    from .daemon import NodeDaemon

    node = NodeDaemon(Path(params["stateDir"]))
    previous = {}
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous[signum] = signal.signal(signum, lambda *_: node.request_stop())
        node.run()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    return {"nodeId": node.node_id, "stopped": True}


NODE_LOCAL_OPERATIONS = {"node-init": node_init, "node-run": node_run, "node-rotate-key": node_rotate_key}
