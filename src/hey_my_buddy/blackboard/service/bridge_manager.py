"""Independently supervise the local relays of a personal mesh."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from pathlib import Path
import secrets
import threading
import uuid
from urllib.parse import urlsplit

from ...errors import BoardError
from ...private_dirs import ensure_private_dir, remove_tree
from ...protocol.c4_relay import C4RelaySupervisor, read_private_json, write_private_json


class BridgeManager:
    def __init__(self, state: Path, *, node_id: str, board_id: str, register_routes, retire_clients,
                 references, startup_timeout: float = 15):
        self.root = ensure_private_dir(state / 'network')
        self.path = self.root / 'bridges.json'
        self.node_id, self.board_id = node_id, board_id
        self.register_routes = register_routes
        self.retire_clients = retire_clients
        self.references = references
        self.startup_timeout = startup_timeout
        self._lock = threading.Lock()
        self._operation_busy = False
        self._operation_done = threading.Event()
        self._operation_done.set()
        self._workers = {}
        self._endpoints = {}
        self._statuses = {}
        self._pins = {}
        self._retiring = set()
        try:
            document = read_private_json(self.path)
        except FileNotFoundError:
            document = {'format': 1, 'bridges': []}
        if (not isinstance(document, dict) or set(document) != {'format', 'bridges'}
                or document['format'] != 1 or not isinstance(document['bridges'], list)):
            raise BoardError('BRIDGE_CONFIG_INVALID', 'Invalid bridge configuration')
        self._configs = {}
        for config in document['bridges']:
            try:
                bridge_id = config['bridgeId']
                if str(uuid.UUID(bridge_id)) != bridge_id or bridge_id in self._configs:
                    raise ValueError
                if not isinstance(config['relayId'], str):
                    raise ValueError
            except (KeyError, ValueError, TypeError):
                raise BoardError('BRIDGE_CONFIG_INVALID', 'Invalid bridge identity') from None
            self._configs[bridge_id] = copy.deepcopy(config)

    def _save(self):
        with self._lock:
            configs = copy.deepcopy(list(self._configs.values()))
        write_private_json(self.path, {'format': 1, 'bridges': configs})

    @contextmanager
    def _operation(self):
        # Serialize configuration writers without holding a mutex while c4
        # starts, stops, joins or does network I/O.
        while True:
            with self._lock:
                if not self._operation_busy:
                    self._operation_busy = True
                    self._operation_done.clear()
                    break
            self._operation_done.wait()
        try:
            yield
        finally:
            with self._lock:
                self._operation_busy = False
                self._operation_done.set()

    def configs(self):
        with self._lock:
            return copy.deepcopy(list(self._configs.values()))

    def config(self, bridge_id):
        with self._lock:
            config = self._configs.get(bridge_id)
            if config is None:
                raise BoardError('NOT_FOUND', 'Unknown bridge', bridgeId=bridge_id)
            return copy.deepcopy(config)

    def select(self, bridge_id=None):
        with self._lock:
            ids = tuple(self._configs)
        if bridge_id is None:
            if not ids:
                raise BoardError('C4_UNAVAILABLE', 'No bridge is configured')
            if len(ids) != 1:
                raise BoardError('INVALID_ARGUMENT', 'bridgeId is required when multiple bridges are configured')
            return ids[0]
        if bridge_id not in ids:
            raise BoardError('NOT_FOUND', 'Unknown bridge', bridgeId=bridge_id)
        return bridge_id

    def endpoint(self, bridge_id):
        with self._lock:
            endpoint = self._endpoints.get(bridge_id)
            if endpoint is None:
                raise BoardError('C4_UNAVAILABLE', 'The selected bridge relay is offline', bridgeId=bridge_id)
            return endpoint.copy()

    @contextmanager
    def pin(self, bridge_id):
        """Keep a bridge from being removed while an authorization is in flight."""
        with self._lock:
            if bridge_id not in self._configs or bridge_id in self._retiring:
                raise BoardError('C4_UNAVAILABLE', 'The selected bridge is being removed', bridgeId=bridge_id)
            self._pins[bridge_id] = self._pins.get(bridge_id, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                remaining = self._pins[bridge_id] - 1
                if remaining:
                    self._pins[bridge_id] = remaining
                else:
                    del self._pins[bridge_id]

    def status(self):
        with self._lock:
            result = []
            for bridge_id, config in self._configs.items():
                status = copy.deepcopy(self._statuses.get(bridge_id, {}))
                bridge = config.get('bridge')
                if bridge:
                    parsed = urlsplit(bridge)
                    bridge = f'{parsed.scheme}://{parsed.netloc.rsplit("@", 1)[-1]}'
                status.update(bridgeId=bridge_id, label=config.get('label'), configured=True,
                              bridgeUrl=bridge, relayId=config['relayId'])
                status.setdefault('state', 'offline')
                status.setdefault('seedUrl', None)
                status.setdefault('peers', [])
                status.setdefault('lastError', None)
                result.append(status)
            return result

    def start_all(self):
        with self._operation():
            for config in self.configs():
                self._start_worker(config)

    def _start_worker(self, config):
        bridge_id = config['bridgeId']
        worker = {'stop': threading.Event(), 'ready': threading.Event(), 'relay': None}
        thread = threading.Thread(target=self._run, args=(copy.deepcopy(config), worker),
                                  name='bridge-' + bridge_id[:8], daemon=True)
        worker['thread'] = thread
        with self._lock:
            self._workers[bridge_id] = worker
            self._statuses[bridge_id] = {'state': 'offline', 'lastError': None}
        thread.start()
        return worker

    def _run(self, config, worker):
        bridge_id = config['bridgeId']
        delay = .1
        while not worker['stop'].is_set():
            relay = None
            try:
                with self._lock:
                    if self._workers.get(bridge_id) is not worker:
                        return
                    config = copy.deepcopy(self._configs[bridge_id])
                def register(url, ipc_root):
                    return self.register_routes(bridge_id, url, ipc_root)

                routes = (f'hmb-pair-{self.node_id}', f'hmb-node-{self.node_id}',
                          f'hmb-board-input-{self.board_id}')
                relay = C4RelaySupervisor(self.root / 'bridges' / bridge_id, config, register,
                                          startup_timeout=self.startup_timeout, routes=routes)
                with self._lock:
                    if self._workers.get(bridge_id) is not worker:
                        return
                    worker['relay'] = relay
                relay.start()
                delay = .1
                while not worker['stop'].is_set():
                    try:
                        endpoint = relay.endpoint()
                        observed = relay.status()
                        if not observed['running']:
                            raise BoardError('C4_UNAVAILABLE', 'Relay telemetry is unavailable')
                        published = {'state': 'online', 'seedUrl': endpoint.get('seedUrl'),
                                     'peers': observed.get('peers', []), 'lastError': None}
                    except (BoardError, OSError, ValueError) as error:
                        endpoint = None
                        published = {'state': 'offline', 'lastError': getattr(error, 'code', type(error).__name__),
                                     'peers': [], 'seedUrl': None}
                    with self._lock:
                        if self._workers.get(bridge_id) is not worker:
                            break
                        if endpoint is None:
                            self._endpoints.pop(bridge_id, None)
                        else:
                            self._endpoints[bridge_id] = endpoint.copy()
                        self._statuses[bridge_id] = published
                    if endpoint is not None:
                        worker['ready'].set()
                    worker['stop'].wait(.5)
            except Exception as error:
                with self._lock:
                    if self._workers.get(bridge_id) is worker:
                        self._endpoints.pop(bridge_id, None)
                        self._statuses[bridge_id] = {'state': 'error', 'lastError': getattr(error, 'code', type(error).__name__),
                                                     'peers': [], 'seedUrl': None}
            finally:
                if relay is not None:
                    relay.stop()
                with self._lock:
                    if self._workers.get(bridge_id) is worker:
                        worker['relay'] = None
                        self._endpoints.pop(bridge_id, None)
            if worker['stop'].wait(delay):
                break
            delay = min(delay * 2, 5)

    def _stop_worker(self, bridge_id):
        with self._lock:
            worker = self._workers.pop(bridge_id, None)
            self._endpoints.pop(bridge_id, None)
        if worker is None:
            return
        worker['stop'].set()
        relay = worker['relay']
        if relay is not None:
            relay.stop()
        if worker['thread'].ident is not None:
            worker['thread'].join()
        self.retire_clients(bridge_id)

    def _await(self, bridge_id, worker):
        if not worker['ready'].wait(self.startup_timeout + 2):
            with self._lock:
                status = self._statuses.get(bridge_id, {})
            raise BoardError('C4_UNAVAILABLE', 'Bridge relay did not become ready',
                             bridgeId=bridge_id, reason=status.get('lastError'))

    def add(self, network):
        with self._operation():
            config = {key: value for key, value in network.items() if value is not None}
            config['bridgeId'] = str(uuid.uuid4())
            config['relayId'] = f'hmb-node-{self.node_id}'
            if config.get('bridge') and not config.get('clusterSecret'):
                config['clusterSecret'] = secrets.token_hex(32)
            if config.get('bridge'):
                for existing in self.configs():
                    if (existing.get('bridge'), existing.get('clusterSecret')) == (
                            config['bridge'], config.get('clusterSecret')):
                        if existing.get('bridgeToken') != config.get('bridgeToken'):
                            raise BoardError('BRIDGE_TOKEN_MISMATCH', 'The matching bridge has a different token')
                        raise BoardError('BRIDGE_ALREADY_EXISTS', 'This bridge and cluster are already configured')
            bridge_id = config['bridgeId']
            with self._lock:
                self._configs[bridge_id] = config
            try:
                worker = self._start_worker(config)
                self._await(bridge_id, worker)
                self._save()
            except BaseException:
                self._stop_worker(bridge_id)
                with self._lock:
                    self._configs.pop(bridge_id, None)
                    self._statuses.pop(bridge_id, None)
                remove_tree(self.root / 'bridges' / bridge_id)
                raise
            return bridge_id

    def update(self, bridge_id, changes):
        with self._operation():
            previous = self.config(bridge_id)
            for name in ('bridge', 'clusterSecret', 'relayId'):
                if name in changes and changes[name] is not None and changes[name] != previous.get(name):
                    raise BoardError('INVALID_ARGUMENT', f'{name} cannot change on an existing bridge')
            with self._lock:
                if self._pins.get(bridge_id):
                    raise BoardError('BRIDGE_IN_USE', 'Bridge has an operation in progress', bridgeId=bridge_id)
                self._retiring.add(bridge_id)
            config = previous | {key: value for key, value in changes.items() if value is not None}
            try:
                self._stop_worker(bridge_id)
                with self._lock:
                    self._configs[bridge_id] = config
                try:
                    worker = self._start_worker(config)
                    self._await(bridge_id, worker)
                    self._save()
                except BaseException:
                    self._stop_worker(bridge_id)
                    with self._lock:
                        self._configs[bridge_id] = previous
                    self._start_worker(previous)
                    raise
            finally:
                with self._lock:
                    self._retiring.discard(bridge_id)
            return bridge_id

    def rename(self, bridge_id, label):
        with self._operation():
            previous = self.config(bridge_id)
            config = dict(previous)
            if label is None:
                config.pop('label', None)
            else:
                config['label'] = label
            if config == previous:
                return bridge_id
            with self._lock:
                if bridge_id not in self._configs or bridge_id in self._retiring:
                    raise BoardError('BRIDGE_IN_USE', 'Bridge is being modified', bridgeId=bridge_id)
                self._configs[bridge_id] = config
            try:
                self._save()
            except BaseException:
                with self._lock:
                    self._configs[bridge_id] = previous
                raise
            return bridge_id

    def merge_seeds(self, bridge_id, seeds):
        with self._operation():
            config = self.config(bridge_id)
            merged = list(dict.fromkeys([*config.get('seeds', []), *seeds]))[:64]
            if merged != config.get('seeds', []):
                config['seeds'] = merged
                with self._lock:
                    self._configs[bridge_id] = config
                    worker = self._workers.get(bridge_id)
                    relay = worker['relay'] if worker else None
                if relay is not None:
                    relay.config = copy.deepcopy(config)
                self._save()

    def remove(self, bridge_id):
        with self._operation():
            previous = self.config(bridge_id)
            with self._lock:
                if self._pins.get(bridge_id):
                    raise BoardError('BRIDGE_IN_USE', 'Bridge has an operation in progress', bridgeId=bridge_id)
                self._retiring.add(bridge_id)
            try:
                references = self.references(bridge_id)
                if references:
                    raise BoardError('BRIDGE_IN_USE', 'Bridge has active peer bindings', bridgeId=bridge_id,
                                     references=references)
                self._stop_worker(bridge_id)
                with self._lock:
                    self._configs.pop(bridge_id)
                    self._statuses.pop(bridge_id, None)
                try:
                    self._save()
                except BaseException:
                    with self._lock:
                        self._configs[bridge_id] = previous
                    self._start_worker(previous)
                    raise
                remove_tree(self.root / 'bridges' / bridge_id)
            finally:
                with self._lock:
                    self._retiring.discard(bridge_id)

    def relay_action(self, bridge_id, action, relay_id):
        with self._lock:
            worker = self._workers.get(bridge_id)
            relay = worker['relay'] if worker else None
        if relay is None:
            if action == 'force_leave':
                raise BoardError('C4_UNAVAILABLE', 'Bridge relay is offline', bridgeId=bridge_id)
            return
        return getattr(relay, action)(relay_id)

    def close(self):
        with self._operation():
            for config in self.configs():
                self._stop_worker(config['bridgeId'])
