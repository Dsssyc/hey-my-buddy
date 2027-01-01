"""Private lifecycle for a c4 relay and the C-Two runtime registered on it."""
from __future__ import annotations

import json
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener
import uuid

from ..errors import BoardError
from ..home import data_root
from ..json_codec import canonical_json, decode_strict_json
from ..private_dirs import ensure_private_dir, open_regular_fd
from ..private_files import publish_bytes, read_bytes
from .owned_process import owned_popen
from .service_process import service_creation_flags

_VERSION = re.compile(r"c4 (\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?")
_SEED = re.compile(rb"C-Two relay mesh seed (iroh://[0-9a-f]+)\b")
_LOOPBACK = build_opener(ProxyHandler({}))
_MANIFEST = decode_strict_json(Path(__file__).with_name("c4-manifest.json").read_bytes())
_minimum_match = _VERSION.fullmatch("c4 " + _MANIFEST["minimumVersion"])
if _minimum_match is None:
    raise ValueError("Invalid c4 minimumVersion in manifest")
_major, _minor, _patch, _release = _minimum_match.groups()
_MINIMUM = (int(_major), int(_minor), int(_patch), int(_release is None), int(_release or 0))
_c4_status_lock = threading.Lock()
_c4_status_cache = {}


def _find_c4_binary(c4_path=None):
    if c4_path is None:
        private_binary = data_root() / "bin" / ("c4.exe" if os.name == "nt" else "c4")
        binary = shutil.which(str(private_binary)) or shutil.which("c4")
    else:
        binary = shutil.which(os.path.abspath(c4_path))
    return binary


def _probe_c4_binary(binary):
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=5, check=False,
                                creationflags=service_creation_flags())
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BoardError("C4_UNAVAILABLE", f"Could not run {binary} --version") from error
    observed = result.stdout.strip() or result.stderr.strip()
    match = _VERSION.fullmatch(observed)
    if result.returncode == 0 and match:
        major, minor, patch, release = match.groups()
        version = (int(major), int(minor), int(patch), int(release is None), int(release or 0))
        if version >= _MINIMUM:
            return observed.removeprefix("c4 ")
    raise BoardError("C4_VERSION_UNSUPPORTED", f"{binary} reported {observed[:200]!r}; require c4 >= {_MANIFEST['minimumVersion']}",
                     observedVersion=observed.removeprefix("c4 ") if match else None)


def resolve_c4_binary(c4_path=None):
    binary = _find_c4_binary(c4_path)
    if binary is None:
        raise BoardError("C4_UNAVAILABLE", f"Could not find {c4_path or 'c4'}")
    _probe_c4_binary(binary)
    return str(Path(binary).absolute())


def cached_c4_status(c4_path=None, *, refresh=False):
    """Probe each file identity once; briefly cache missing or failing binaries."""
    binary = _find_c4_binary(c4_path)
    path = str(Path(binary).absolute()) if binary else None
    source = ("configured" if c4_path is not None else
              "private" if path == str((data_root() / "bin" / ("c4.exe" if os.name == "nt" else "c4")).absolute())
              else "path" if path else None)
    try:
        stat = os.stat(path) if path else None
    except OSError:
        stat = None
    key = (path, stat.st_mtime_ns, stat.st_size) if stat else ("missing", c4_path, str(data_root()), os.environ.get("PATH"))
    with _c4_status_lock:
        now = time.monotonic()
        cached = _c4_status_cache.get(key)
        if not refresh and cached is not None and (cached[1] is None or now < cached[1]):
            return cached[0] | {'source': source}
        status = {"available": False, "version": None, "pinnedVersion": _MANIFEST["version"],
                  "minimumVersion": _MANIFEST["minimumVersion"], "source": source, "path": path}
        if path and stat:
            try:
                status["version"] = _probe_c4_binary(path)
                status["available"] = True
            except BoardError as error:
                status["error"] = error.code
                status["version"] = error.details.get("observedVersion")
        else:
            status["error"] = "C4_UNAVAILABLE"
        # Keep the cache bounded while preserving distinct configured binaries.
        if len(_c4_status_cache) >= 64:
            _c4_status_cache.clear()
        _c4_status_cache[key] = (status, None if status["available"] else now + 10)
        return status.copy()


def read_private_json(path):
    return decode_strict_json(read_bytes(path))


def write_private_json(path, value):
    ensure_private_dir(path.parent)
    publish_bytes(path, canonical_json(value).encode("utf-8"))


def node_credential_path(state, node_id):
    return state / "nodes" / f"{node_id}.json"


def free_loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _json_request(url, path, *, body=None, timeout=1):
    data = None if body is None else json.dumps(body).encode()
    request = Request(url + path, data=data, headers={"Content-Type": "application/json"})
    with _LOOPBACK.open(request, timeout=timeout) as response:
        return json.load(response)


def offline_relay_status(relay_id=None):
    return dict(running=False, url=None, relayId=relay_id, seedUrl=None, peers=[], routes=[])


class C4RelaySupervisor:
    """Own the child, its publication, and every relay-bound runtime per spawn."""

    def __init__(self, network_dir, config, on_relay_ready, *, startup_timeout=15, routes=()):
        self.directory = ensure_private_dir(network_dir)
        self.config = config
        self.relay_id = config.get("relayId", str(uuid.uuid4()))
        self.binary = resolve_c4_binary(config.get("c4Path"))
        self.on_relay_ready = on_relay_ready
        self.startup_timeout = startup_timeout
        self.state_dir = self.directory / "relay-state"
        self.log_path = self.directory / "c4-relay.log"
        self.publication = self.directory / "relay.json"
        self.url = None
        self.ipc_root = None
        self._child = None
        self._job = None
        self._runtimes = []
        self.routes = tuple(routes)
        self._endpoint = None
        self._peer_seeds = {}
        self._forgotten_peers = set()
        self._peer_lock = threading.Lock()
        self.known_peers_path = self.directory / "known-peers.json"
        self.network_fingerprint = hashlib.sha256(
            (str(config.get("bridge", "")) + str(config.get("clusterSecret", ""))).encode("utf-8")
        ).hexdigest()
        try:
            saved = read_private_json(self.known_peers_path)
        except FileNotFoundError:
            saved = None
        if saved is not None and saved.get("network") == self.network_fingerprint:
            self._forgotten_peers = set(saved.get("forgotten", ()))
            self._peer_seeds = {key: value for key, value in saved["peers"].items()
                                if key != self.relay_id and key not in self._forgotten_peers
                                and isinstance(value, str) and value.startswith("iroh://")}
            self._peer_seeds = self._unique_peer_seeds(self._peer_seeds)
        elif saved is not None:
            self._save_peers()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._supervise, name="c4-relay-supervisor", daemon=True)

    def _command(self, port):
        command = [self.binary, "relay", "--bind", f"127.0.0.1:{port}", "--relay-id", self.relay_id]
        if os.name != "nt":
            self.ipc_root = str(ensure_private_dir(self.directory / "relay-ipc"))
            command.extend(("--ipc-root", self.ipc_root))
        config = self.config
        if config.get("bridge") or config.get("edgeBind"):
            # c4 creates its own TokenUser-only directory on Windows; when an
            # existing state_dir is present (for example after migration),
            # ensure it matches c4's TokenUser-only owner and protected DACL.
            ensure_private_dir(self.state_dir.parent if os.name == "nt" else self.state_dir)
            if os.name == "nt" and self.state_dir.exists():
                from ..windows_files import ensure_token_user_only_tree
                ensure_token_user_only_tree(self.state_dir)
            command.extend(("--state-dir", str(self.state_dir)))
        for field, option in (
            ("bridge", "--bridge"), ("edgeBind", "--edge-bind"), ("bridgeToken", "--bridge-token"),
            ("clusterSecret", "--cluster-secret"), ("advertiseUrl", "--advertise-url"),
            ("memoryBudgetBytes", "--memory-budget-bytes"), ("fileSpillBudgetBytes", "--file-spill-budget-bytes"),
        ):
            if field in config:
                command.extend((option, str(config[field])))
        with self._peer_lock:
            seeds = list(dict.fromkeys([*config.get("seeds", ()), *self._peer_seeds.values()]))
        if seeds:
            command.extend(("--seeds", ",".join(seeds)))
        return command

    def _spawn(self):
        port = self.config.get("bindPort")
        if port is None:
            port = free_loopback_port()
        self.url = f"http://127.0.0.1:{port}"
        command = self._command(port)
        with os.fdopen(open_regular_fd(self.log_path, os.O_CREAT | os.O_WRONLY), "wb") as log:
            log.truncate(0)
            try:
                if os.name == "nt":
                    # The relay runs inside its own kill-on-close Job whose handle
                    # stays here, untransferred: a hard killed owner releases the
                    # network/ directory together with the child.
                    self._child = owned_popen(command, cwd=self.directory, stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=subprocess.STDOUT, close_fds=True)
                    self._job = self._child._buddy_job
                else:
                    self._child = subprocess.Popen(command, cwd=self.directory, stdin=subprocess.DEVNULL,
                                                   stdout=log, stderr=subprocess.STDOUT, close_fds=True)
            except OSError as error:
                raise BoardError("C4_UNAVAILABLE", f"Could not start {self.binary}") from error
        deadline = time.monotonic() + self.startup_timeout
        seed = None
        while not self._stop.is_set() and time.monotonic() < deadline and self._child.poll() is None:
            try:
                healthy = _json_request(self.url, "/health").get("status") == "ok"
            except (OSError, ValueError):
                healthy = False
            if healthy:
                match = _SEED.search(read_bytes(self.log_path))
                seed = match[1].decode() if match else None
                if seed is not None or not (self.config.get("bridge") or self.config.get("seeds")):
                    break
            self._stop.wait(0.05)
        else:
            raise BoardError("C4_START_FAILED", "Local c4 relay did not become healthy; inspect c4-relay.log")
        try:
            created = self.on_relay_ready(self.url, self.ipc_root)
            self._runtimes = list(created) if isinstance(created, (tuple, list)) else [created]
            events = [runtime.connection_events() for runtime in self._runtimes]
            while (not self._stop.is_set() and self._child.poll() is None
                   and time.monotonic() < deadline and not self._routes_registered()):
                self._stop.wait(0.05)
            if not self._routes_registered():
                raise RuntimeError("Not every local c4 route registered")
        except Exception as error:
            raise BoardError("C4_REGISTRATION_FAILED", "Could not register the local endpoint on c4",
                             errorType=type(error).__name__, transportCode=getattr(error, "code", None)) from None
        endpoint = {"url": self.url, "ipcRoot": self.ipc_root, "relayId": self.relay_id,
                    "seedUrl": seed, "pid": self._child.pid}
        write_private_json(self.publication, endpoint)
        self._endpoint = endpoint
        return events

    def _routes_registered(self):
        if not self.routes:
            return True
        try:
            routes = _json_request(self.url, "/_routes", timeout=0.4)["routes"]
        except (OSError, ValueError, KeyError):
            return False
        names = {route if isinstance(route, str) else route.get("name", route.get("route"))
                 for route in routes if isinstance(route, str) or route.get("locality") != "peer"}
        return set(self.routes) <= names

    def start(self):
        self.publication.unlink(missing_ok=True)
        try:
            self._events = self._spawn()
        except BaseException:
            self._retire()
            raise
        self._thread.start()

    def _retire(self):
        self._endpoint = None
        self.publication.unlink(missing_ok=True)
        child, self._child = self._child, None
        runtimes, self._runtimes = self._runtimes, []
        job, self._job = self._job, None
        running = child is not None and child.poll() is None
        if child is not None and not running:
            child.wait()
        try:
            # With a live relay, shutdown can withdraw the CRM route from its peers.
            for runtime in reversed(runtimes):
                try:
                    outcome = runtime.shutdown(timeout=5)
                except Exception:
                    logging.exception("C-Two runtime shutdown for relay %s failed", self.relay_id)
                else:
                    if not outcome["completed"]:
                        logging.warning("C-Two runtime shutdown for relay %s did not complete", self.relay_id)
        finally:
            if job is not None:
                job.close()
                if running:
                    child.wait()
            elif running:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()

    def _remember_peers(self):
        try:
            peers = _json_request(self.url, "/_peers", timeout=0.4)
        except (OSError, ValueError):
            return
        self._remember_seeds(peers)

    def _remember_seeds(self, peers):
        # A relay that was reached as a seed can also bootstrap from the peers
        # it learned before a crash, while c4 retains the same mesh identity.
        with self._peer_lock:
            before = self._peer_seeds.copy()
            own_seed = self._endpoint.get("seedUrl") if self._endpoint is not None else None
            for peer in peers:
                peer_id = peer.get("relay_id")
                address = peer.get("address", {}).get("iroh")
                if (peer_id and peer_id != self.relay_id and peer_id not in self._forgotten_peers
                        and address is not None and peer.get("status") == "Alive"):
                    seed = f"iroh://{address['endpoint_id']}"
                    if seed != own_seed:
                        self._peer_seeds[peer_id] = seed
            self._peer_seeds = self._unique_peer_seeds({peer_id: seed for peer_id, seed in self._peer_seeds.items()
                                                        if seed != own_seed})
            if self._peer_seeds != before:
                self._save_peers()

    @staticmethod
    def _unique_peer_seeds(peers):
        # Keep the latest identity for an endpoint and the most recently learned
        # 32 endpoints; a changed iroh identity must not consume an extra slot.
        unique = {}
        for relay_id, seed in peers.items():
            for old_id, old_seed in tuple(unique.items()):
                if old_seed == seed:
                    del unique[old_id]
            unique[relay_id] = seed
        return dict(list(unique.items())[-32:])

    def _save_peers(self):
        write_private_json(self.known_peers_path,
                           {"network": self.network_fingerprint, "peers": self._peer_seeds,
                            "forgotten": sorted(self._forgotten_peers)})

    def _supervise(self):
        delay = 0.1
        events = self._events
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                next_peer_read = started
                try:
                    while not self._stop.is_set():
                        try:
                            observations = [stream.recv(timeout=0.2 / len(events)) for stream in events]
                        except StopIteration:
                            break
                        if self._child.poll() is not None:
                            break
                        if any(event is not None and event.kind == "closed" for event in observations):
                            if not self._routes_registered():
                                break
                        if not self._routes_registered():
                            break
                        if self.config.get("bridge") and time.monotonic() >= next_peer_read:
                            self._remember_peers()
                            next_peer_read = time.monotonic() + 0.5
                finally:
                    for stream in events:
                        stream.close()
                    events = None
                    self._retire()
                delay = 0.1 if time.monotonic() - started > 10 else min(delay * 2, 5)
                while not self._stop.wait(delay):
                    try:
                        events = self._spawn()
                    except BoardError as error:
                        logging.warning("Could not restart c4 relay: %s", error.message)
                        self._retire()
                        delay = min(delay * 2, 5)
                    else:
                        break
                if self._stop.is_set():
                    return
        finally:
            if events is not None:
                for stream in events:
                    stream.close()
            self._retire()

    def stop(self):
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join()

    def endpoint(self):
        endpoint = self._endpoint
        if endpoint is None:
            raise BoardError("C4_UNAVAILABLE", "Local c4 relay is offline")
        return endpoint.copy()

    def force_leave(self, relay_id):
        endpoint = self.endpoint()
        try:
            response = _json_request(endpoint["url"], "/_admin/force-leave", body={"relay_id": relay_id})
        except HTTPError as error:
            raise BoardError("C4_FORCE_LEAVE_FAILED", f"Local c4 relay returned HTTP {error.code}") from None
        except (OSError, ValueError):
            raise BoardError("C4_FORCE_LEAVE_FAILED", "Local c4 relay did not confirm peer retirement") from None
        with self._peer_lock:
            self._peer_seeds.pop(relay_id, None)
            self._forgotten_peers.add(relay_id)
            self._save_peers()
        return response

    def forget_peer(self, relay_id):
        """Remove a revoked node from the next bootstrap without requiring it online."""
        with self._peer_lock:
            self._peer_seeds.pop(relay_id, None)
            self._forgotten_peers.add(relay_id)
            self._save_peers()

    def allow_peer(self, relay_id):
        """Allow a newly paired identity to become a bootstrap seed again."""
        with self._peer_lock:
            self._forgotten_peers.discard(relay_id)
            self._save_peers()

    def status(self):
        try:
            endpoint = self.endpoint()
            peers = _json_request(endpoint["url"], "/_peers")
            routes = _json_request(endpoint["url"], "/_routes")["routes"]
            if self.config.get("bridge"):
                self._remember_seeds(peers)
        except (BoardError, OSError, ValueError):
            return offline_relay_status(self.relay_id)
        return dict(running=True, url=endpoint["url"], relayId=self.relay_id, seedUrl=endpoint["seedUrl"],
                    peers=peers, routes=routes)
