"""Private lifecycle of a board's independently owned local Execution Node."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

from c_two.error import CCBaseError

from ..errors import BoardError
from ..install.entrypoints import ENTRY_MODULES
from ..json_codec import decode_strict_json
from ..paths import native_path
from ..private_dirs import ensure_private_dir, open_lock_fd, open_regular_fd
from ..private_files import read_bytes
from .execution import fsync_json
from .node_client import NodeClient, NodeEndpoint, NodeTarget
from .service_process import independent_service_popen


def node_root(state: Path) -> Path:
    return state / "local-node"


def node_owner_lock(state: Path) -> Path:
    return node_root(state) / "node-owner.lock"


@contextmanager
def _fence(path, deadline):
    while True:
        try:
            descriptor = open_lock_fd(path, blocking=False)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise BoardError("NODE_SHUTDOWN_UNCONFIRMED", "Execution Node lock is held", lock=str(path)) from None
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(descriptor)


def node_running(state: Path) -> bool:
    try:
        descriptor = open_lock_fd(node_owner_lock(state), blocking=False, create=False)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    os.close(descriptor)
    return False


class LocalNode:
    def __init__(self, state, config):
        self.state = state
        self.root = node_root(state)
        self.board_id, token = next(iter(config["boards"].items()))
        self.token = token
        self.node_id = config["nodeId"]
        self.binding = {"boardId": self.board_id, "nodeId": self.node_id}
        endpoint = lambda: NodeEndpoint.read_local(self.root / "node.json")
        self.client = NodeClient(self.board_id, {self.node_id: NodeTarget(token, endpoint)}, timeout=2)

    def call(self, method, **params):
        return self.client.call(method, self.binding | params)

    def discover(self, name, *, manual_path=None, search_path=None, catalog=False):
        params = {"harness": name, "refresh": True, "includeCatalog": catalog}
        if manual_path:
            params["manualPath"] = manual_path
        if search_path:
            params["searchPath"] = search_path
        return self.client.discover_harnesses(self.binding | params)["details"][name]

    def ensure(self, *, timeout=60.0):
        endpoint = native_path(self.root / "node.json")
        if node_running(self.state) and endpoint.exists():
            return
        startup_error = self.root / "node-startup-error.json"
        deadline = time.monotonic() + timeout
        with _fence(self.root / "node-start.lock", deadline):
            child = None
            if not node_running(self.state):
                endpoint.unlink(missing_ok=True)
                native_path(startup_error).unlink(missing_ok=True)
                with os.fdopen(open_regular_fd(self.root / "node.log", os.O_CREAT | os.O_APPEND | os.O_WRONLY), 'ab') as log:
                    child = independent_service_popen(
                        [sys.executable, "-m", ENTRY_MODULES['hey_my_buddy']['node'],
                         "--state-dir", str(self.root), "--board-state", str(self.state)],
                        env={key: value for key, value in os.environ.items() if not key.startswith("HMB_AGENT_CREDENTIAL")},
                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True)
                    threading.Thread(target=child.wait, name="local-node-reaper", daemon=True).start()
            while time.monotonic() < deadline:
                if node_running(self.state) and endpoint.exists():
                    return
                if child is not None and child.poll() is not None:
                    try:
                        problem = decode_strict_json(read_bytes(startup_error))
                    except FileNotFoundError:
                        break
                    if "code" in problem:
                        raise BoardError(problem["code"], problem["error"])
                    break
                time.sleep(0.05)
            raise BoardError("NODE_START_FAILED", "Execution Node did not publish its endpoint")


def configure_local_node(state: Path, board_id: str, node_id: str, name: str, capacity: int) -> LocalNode:
    root = ensure_private_dir(node_root(state))
    path = root / "node-config.json"
    try:
        config = decode_strict_json(read_bytes(path))
    except FileNotFoundError:
        config = {"nodeId": node_id, "nodeName": name, "capacity": capacity,
                  "boards": {board_id: secrets.token_hex(32)}}
        fsync_json(path, config, immutable=True)
    if config["nodeId"] != node_id or set(config["boards"]) != {board_id}:
        raise BoardError("NODE_IDENTITY_MISMATCH", "Local Execution Node belongs to a different board")
    if config["nodeName"] != name or config["capacity"] != capacity:
        config = {**config, "nodeName": name, "capacity": capacity}
        fsync_json(path, config)
    return LocalNode(state, config)


def attach_local_node(state: Path) -> LocalNode:
    return LocalNode(state, decode_strict_json(read_bytes(node_root(state) / "node-config.json")))


def stop_local_node(state: Path, *, require_idle: bool, timeout=15.0) -> None:
    """Detach only by authenticated request, then acquire the lifetime lock."""
    root = node_root(state)
    if not native_path(root).exists():
        return
    deadline = time.monotonic() + timeout
    with _fence(root / "node-start.lock", deadline):
        if node_running(state):
            node = attach_local_node(state)
            try:
                while node_running(state) and time.monotonic() < deadline:
                    try:
                        reply = node.call("node_stop", requireIdle=require_idle)
                    except (BoardError, CCBaseError):
                        time.sleep(0.1)
                        continue
                    if not reply['accepted']:
                        raise BoardError("NODE_NOT_IDLE", "Execution Node still holds live attempts",
                                         activeCount=reply['activeCount'])
                    break
            finally:
                node.client.close()
        with _fence(node_owner_lock(state), deadline):
            pass
