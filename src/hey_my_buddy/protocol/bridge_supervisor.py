"""A local, database-independent supervisor for one public c4 bridge."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import re
import signal
import ssl
import subprocess
import threading
import time
from urllib.parse import urlsplit

from ..errors import BoardError
from ..private_dirs import ensure_private_dir, linked, open_lock_fd, open_regular_fd
from ..private_files import publish_bytes, read_bytes, read_text
from ..state_root import check_state_root
from . import process_identity
from .c4_relay import read_private_json, resolve_c4_binary, write_private_json
from .mesh_link import decode_link, encode_link, validate_bridge
from .process_start import process_start, windows_handle_start

_HTTPS = re.compile(r'C-Two bridge HTTPS bound to\s+(\S+)')
_QUIC = re.compile(r'C-Two bridge QUIC address discovery bound to\s+(\S+)')
_URL = re.compile(r"--bridge ['\"](https://[^'\"]+)['\"]")
_PIN = re.compile(r'(?:[?&])pin=([0-9a-f]{64})(?:&|$)')


def _public_host(value: str) -> str:
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise BoardError('INVALID_ARGUMENT', 'publicHost must be a host without a scheme or path')
    try:
        parsed = urlsplit('https://' + value)
        if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.port is not None or parsed.path or parsed.query or parsed.fragment):
            raise ValueError
    except ValueError:
        raise BoardError('INVALID_ARGUMENT', 'publicHost must be a host without a scheme, port or path') from None
    return value


def _bind(value: str) -> str:
    try:
        host, port = value.rsplit(':', 1)
        if not host or not port.isdecimal() or not 0 <= int(port) <= 65535 or any(c.isspace() for c in value):
            raise ValueError
    except (AttributeError, ValueError):
        raise BoardError('INVALID_ARGUMENT', 'bind addresses must have a host and port') from None
    return value


def _port(address: str) -> int:
    try:
        port = int(address.rsplit(':', 1)[1])
        if not 0 < port <= 65535:
            raise ValueError
        return port
    except (ValueError, IndexError):
        raise BoardError('BRIDGE_START_FAILED', 'c4 reported an invalid bound address') from None


def _status(identity: dict) -> str:
    if 'bootId' in identity:
        return process_identity.inspect_process_identity(identity)
    try:
        observed = process_start(identity['pid'], include_exited=False)
    except OSError:
        return 'unknown'
    return 'alive' if observed == identity['startedAt'] else 'identity-absent'


def _stop_windows(identity: dict) -> str:
    """Verify and terminate the same held Windows process handle."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x0001 | 0x1000 | 0x00100000, 0, identity['pid'])
    if not handle:
        return 'identity-absent' if ctypes.get_last_error() == 87 else 'unknown'
    try:
        if windows_handle_start(handle, kernel=kernel) != identity['startedAt']:
            return 'identity-absent'
        kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.TerminateProcess.restype = ctypes.c_int
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.WaitForSingleObject.restype = ctypes.c_uint32
        if not kernel.TerminateProcess(handle, 1):
            return 'unknown'
        return 'orphan-stopped' if kernel.WaitForSingleObject(handle, 5000) == 0 else 'unknown'
    except OSError:
        return 'unknown'
    finally:
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle(handle)


def _stop(identity: dict) -> str:
    if 'bootId' in identity:
        return process_identity.stop_orphan_process(identity)
    return _stop_windows(identity)


class BridgeSupervisor:
    def __init__(self, state: Path, *, startup_timeout: float = 15):
        state = check_state_root(Path(state), create=True)
        self.root = state / 'bridge'
        if linked(self.root):
            raise BoardError('PRIVATE_PATH_UNSAFE', 'Bridge directory cannot be a link')
        ensure_private_dir(self.root)
        self.path = self.root / 'bridge.json'
        self.state = self.root / 'bridge-state'
        self.log = self.root / 'c4-bridge.log'
        self.startup_timeout = startup_timeout
        self.child = None

    @contextmanager
    def locked(self):
        try:
            descriptor = open_lock_fd(self.root / 'bridge.lock', blocking=False)
        except BlockingIOError:
            raise BoardError('BRIDGE_BUSY', 'Another bridge operation holds the lock') from None
        try:
            yield
        finally:
            os.close(descriptor)

    def _read(self):
        try:
            record = read_private_json(self.path)
        except FileNotFoundError:
            return None
        if (not isinstance(record, dict) or record.get('format') != 1
                or not isinstance(record.get('config'), dict)
                or (not isinstance(record.get('identity'), dict)
                    and not (record.get('identity') is None and record.get('phase') == 'starting'))):
            raise BoardError('BRIDGE_STATE_INVALID', 'Stored bridge identity is invalid')
        identity = record['identity']
        if identity is None:
            return record
        if os.name != 'nt':
            process_identity.validate_process_identity(identity)
            if identity['jobName'] is not None:
                raise BoardError('BRIDGE_STATE_INVALID', 'Bridge identity must identify a POSIX session')
        elif (set(identity) != {'pid', 'startedAt'} or type(identity['pid']) is not int or identity['pid'] <= 0
              or type(identity['startedAt']) is not int or identity['startedAt'] <= 0):
            raise BoardError('BRIDGE_STATE_INVALID', 'Stored bridge identity is invalid')
        return record

    def status(self):
        with self.locked():
            return self._status()

    def _status(self):
        record = self._read()
        if record is None:
            return {'state': 'stopped', 'running': False}
        if record['identity'] is None:
            return {'state': 'unknown', 'running': False}
        observation = _status(record['identity'])
        state = 'online' if observation == 'alive' and 'ready' in record else (
            'starting' if observation == 'alive' else 'unknown' if observation == 'unknown' else 'stopped')
        return {'state': state, 'running': state == 'online', **record.get('ready', {})}

    def _config(self, params):
        host = _public_host(params.get('publicHost'))
        config = {'publicHost': host, 'bind': _bind(params.get('bind', '0.0.0.0:9443')),
                  'quicBind': _bind(params.get('quicBind', '0.0.0.0:9444'))}
        for name in ('label', 'c4Path'):
            if name in params:
                config[name] = params[name]
        try:
            validate_bridge({'v': 1, 'bridge': 'https://' + host, 'bridgeToken': 'x',
                             **({'label': config['label']} if 'label' in config else {})})
        except ValueError as error:
            raise BoardError('INVALID_ARGUMENT', str(error)) from error
        return config

    def start(self, params):
        config = self._config(params)
        with self.locked():
            return self._start(config)

    def _start(self, config):
        previous = self._read()
        if previous is not None:
            if previous['identity'] is None:
                raise BoardError('BRIDGE_STOP_UNCONFIRMED', 'A bridge spawn has no recorded process identity')
            observation = _status(previous['identity'])
            if observation == 'unknown':
                raise BoardError('BRIDGE_STOP_UNCONFIRMED', 'The previous bridge identity cannot be inspected')
            if observation == 'alive':
                if previous['config'] == config and 'ready' in previous:
                    return self._status()
                raise BoardError('BRIDGE_ALREADY_RUNNING', 'A different bridge is already running')
        binary = resolve_c4_binary(config.get('c4Path'))
        try:
            boot = process_identity.boot_id() if os.name != 'nt' else None
        except OSError as error:
            raise BoardError('BRIDGE_IDENTITY_UNAVAILABLE', 'Cannot read the current boot identity') from error
        if linked(self.state):
            raise BoardError('PRIVATE_PATH_UNSAFE', 'Bridge state directory cannot be a link')
        if os.name != 'nt':
            ensure_private_dir(self.state)
        command = [binary, 'bridge', '--bind', config['bind'], '--quic-bind', config['quicBind'],
                   '--state-dir', str(self.state)]
        record = {'format': 1, 'identity': None, 'config': config, 'phase': 'starting'}
        with os.fdopen(open_regular_fd(self.log, os.O_CREAT | os.O_WRONLY), 'wb') as log:
            log.truncate(0)
            write_private_json(self.path, record)
            options = {'start_new_session': True} if os.name != 'nt' else {'creationflags': 0x00000008 | 0x00000200}
            try:
                child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                         close_fds=True, **options)
            except OSError as error:
                self.path.unlink(missing_ok=True)
                raise BoardError('BRIDGE_START_FAILED', 'Could not start c4 bridge') from error
        try:
            started = process_start(child.pid, include_exited=True)
            if started is None or (os.name != 'nt' and os.getsid(child.pid) != child.pid):
                raise OSError('Bridge process identity disappeared')
            identity = {'pid': child.pid, 'startedAt': started}
            if boot is not None:
                identity.update(bootId=boot, jobName=None)
            record = {'format': 1, 'identity': identity, 'config': config}
            write_private_json(self.path, record)
        except BaseException:
            child.terminate()
            child.wait(timeout=5)
            raise
        self.child = child
        try:
            ready = self._wait_ready(child, config)
            record['ready'] = ready
            write_private_json(self.path, record)
            return {'state': 'online', 'running': True, **ready}
        except BaseException:
            # Reap our child without ever treating an unobserved session as stopped.
            threading.Thread(target=child.wait, daemon=True).start()
            self._stop()
            raise

    def _wait_ready(self, child, config):
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline and child.poll() is None:
            try:
                text = read_text(self.log)
                https, quic, advertised = _HTTPS.search(text), _QUIC.search(text), _URL.search(text)
                pem = read_text(self.state / 'bridge-cert.pem')
                token = read_text(self.state / 'bridge-token').strip()
                if https and quic and advertised and token:
                    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
                    match = _PIN.search(advertised[1])
                    if match is None or match[1] != pin:
                        raise BoardError('BRIDGE_PIN_MISMATCH', 'c4 bridge certificate and advertised pin differ')
                    url = f"https://{config['publicHost']}:{_port(https[1])}?pin={pin}&quic={_port(quic[1])}"
                    fact = {'v': 1, 'bridge': url, 'bridgeToken': token}
                    if 'label' in config:
                        fact['label'] = config['label']
                    return {'bridgeUrl': url, 'bridgeLink': encode_link('hmb-bridge', fact), 'pin': pin}
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        raise BoardError('BRIDGE_START_FAILED', 'c4 bridge did not publish its certificate and bound addresses')

    def stop(self):
        with self.locked():
            return self._stop()

    def _stop(self):
        record = self._read()
        if record is None:
            return {'state': 'stopped', 'running': False}
        if record['identity'] is None:
            raise BoardError('BRIDGE_STOP_UNCONFIRMED', 'A bridge spawn has no recorded process identity')
        observation = _status(record['identity'])
        if observation == 'alive':
            if self.child is not None and self.child.pid == record['identity']['pid']:
                threading.Thread(target=self.child.wait, daemon=True).start()
            observation = _stop(record['identity'])
        if observation not in ('identity-absent', 'boot-changed', 'orphan-stopped'):
            raise BoardError('BRIDGE_STOP_UNCONFIRMED', 'Bridge shutdown could not be proved')
        self.path.unlink(missing_ok=True)
        return {'state': 'stopped', 'running': False}

    def rotate_token(self):
        with self.locked():
            record = self._read()
            if record is None or 'ready' not in record:
                raise BoardError('BRIDGE_NOT_RUNNING', 'A ready bridge is required to rotate its token')
            config, pin = record['config'], record['ready']['pin']
            cert, key = self.state / 'bridge-cert.pem', self.state / 'bridge-key.pem'
            certificate, private_key = read_bytes(cert), read_bytes(key)
            if hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.decode('utf-8'))).hexdigest() != pin:
                raise BoardError('BRIDGE_PIN_MISMATCH', 'Stored bridge certificate differs from its published pin')
            self._stop()
            token = self.state / 'bridge-token'
            saved = self.state / 'bridge-token.rotation-backup'
            if linked(token) or linked(saved) or saved.exists():
                raise BoardError('BRIDGE_STATE_INVALID', 'Bridge token backup is unsafe or already exists')
            old_token = read_text(token).strip()
            os.replace(token, saved)
            try:
                result = self._start(config)
                if result['pin'] != pin:
                    raise BoardError('BRIDGE_PIN_MISMATCH', 'The bridge certificate changed during token rotation')
                if decode_link(result['bridgeLink'], 'hmb-bridge')['bridgeToken'] == old_token:
                    raise BoardError('BRIDGE_ROTATION_FAILED', 'c4 did not produce a new bridge token')
            except BaseException as error:
                self._stop()
                if linked(token):
                    raise BoardError('BRIDGE_STATE_INVALID', 'Bridge token became a link during rotation') from error
                token.unlink(missing_ok=True)
                os.replace(saved, token)
                for path, original in ((cert, certificate), (key, private_key)):
                    if linked(path):
                        raise BoardError('BRIDGE_STATE_INVALID', 'Bridge identity file became a link during rotation') from error
                    try:
                        current = read_bytes(path)
                    except FileNotFoundError:
                        current = None
                    if current != original:
                        publish_bytes(path, original)
                try:
                    restored = self._start(config)
                    if restored['pin'] != pin:
                        self._stop()
                        raise BoardError('BRIDGE_PIN_MISMATCH', 'Restored bridge certificate still differs')
                except Exception as recovery:
                    raise BoardError('BRIDGE_ROTATION_FAILED', 'Old token restored, but bridge restart failed',
                                     recoveryError=str(recovery)) from error
                raise BoardError('BRIDGE_ROTATION_FAILED', 'Token rotation failed; the old token was restored') from error
            saved.unlink()
            return result


def run(params: dict, *, state_dir: Path, on_ready=None) -> dict:
    supervisor = BridgeSupervisor(state_dir)
    action = params.get('action', 'status')
    if action == 'status':
        return supervisor.status()
    if action == 'stop':
        return supervisor.stop()
    if action == 'rotate-token':
        return supervisor.rotate_token()
    if action != 'start':
        raise BoardError('INVALID_ARGUMENT', 'Unknown bridge action')
    result = supervisor.start(params)
    if not params.get('foreground', False):
        return result
    if supervisor.child is None:
        raise BoardError('BRIDGE_ALREADY_RUNNING', 'Foreground mode requires starting its own bridge')
    if on_ready is not None:
        on_ready(result)
    stopping = threading.Event()
    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        previous[sig] = signal.signal(sig, lambda *_: stopping.set())
    try:
        while not stopping.wait(0.1) and supervisor.child.poll() is None:
            pass
        supervisor.stop()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return result
