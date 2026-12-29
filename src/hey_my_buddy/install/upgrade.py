"""Contract-aware runtime cutover, with offline backup only for upgrades."""
from __future__ import annotations
from contextlib import contextmanager, closing, ExitStack
from ..paths import is_absolute_path
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import uuid

from ..blackboard.store import backup
from .. import private_dirs, private_files
from ..paths import native_path, resolved_path
from . import runtime
from .launcher import write_active_runtime
from ..protocol.contracts import CONTRACT_VERSION
from ..protocol.service_process import independent_service_popen
from ..blackboard.store.db import SCHEMA_VERSION, utc_now
from ..blackboard.store.upgrade import require_remote_none_terminal, supported_schema, upgrade_state
from ..blackboard.store.work import autonomous_tasks
from ..errors import BoardError

# A private C-Two 0.7.5 restart with one frozen execution released ownership
# in 5.5 seconds. Allow the seven-second observer join plus bounded client close.
OWNER_LOCK_TIMEOUT_SECONDS = 15
FIRST_NODE_SCHEMA = 45


def write_journal(path: Path, value: dict) -> None:
    from ..private_files import publish_bytes
    publish_bytes(path, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def clear_journal(path: Path) -> None:
    path.unlink()
    backup._guard(path.parent)
    private_files.sync_directory(path.parent, follow_symlinks=False)


def _read_json(path: Path):
    with os.fdopen(private_dirs.open_regular_fd(path, os.O_RDONLY), 'rb') as stream:
        return json.load(stream)


@contextmanager
def file_lock(path: Path, *, timeout: float = 0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = private_dirs.open_lock_fd(path, blocking=False)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise BoardError('UPGRADE_BUSY', 'An owner still holds the required lock', path=str(path))
            time.sleep(.1)
    try:
        yield fd
    finally:
        os.close(fd)


def _idle_board(connection: sqlite3.Connection) -> int:
    schema = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    version = supported_schema(schema[0] if schema is not None else None)
    require_remote_none_terminal(connection)
    active = autonomous_tasks(connection)
    unresolved = connection.execute("SELECT attempt_id FROM attempts WHERE execution_state!='finished' OR shutdown_confirmed!=1 OR cleanup_pending=1").fetchall()
    if active or unresolved:
        raise BoardError('UPGRADE_NOT_IDLE', 'Upgrade requires idle work and confirmed shutdown; no task was cancelled',
                         active=active[:20], unresolvedAttempts=[r[0] for r in unresolved[:20]])
    return version


def _node_root(state: Path) -> Path:
    return state / 'local-node'


def _legacy_node_lock(state: Path) -> Path:
    return _node_root(state) / 'node-owner.lock'


def _legacy_node_running(state: Path) -> bool:
    try:
        descriptor = private_dirs.open_lock_fd(_legacy_node_lock(state), blocking=False, create=False)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    os.close(descriptor)
    return False


def _idle_node(state: Path) -> None:
    root = _node_root(state)
    try:
        config = _read_json(root / 'node-config.json')
    except FileNotFoundError:
        config = {}
    path = root / 'node.sqlite3'
    if not native_path(path).exists():
        if 'ledgerId' in config:
            raise BoardError('NODE_LEDGER_MISSING', 'The bound dispatch ledger is missing')
        return
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as connection:
            connection.execute('BEGIN')
            identity = connection.execute('SELECT node_id,ledger_id FROM node_identity WHERE id=1').fetchone()
            if (identity is None or config.get('nodeId', identity[0]) != identity[0]
                    or config.get('ledgerId', identity[1]) != identity[1]):
                raise BoardError('NODE_LEDGER_MISMATCH', 'Dispatch ledger identity differs from its configuration')
            unresolved = connection.execute(
                "SELECT board_id,node_id,task_id,attempt_id,generation FROM dispatches"
                " WHERE stopped=0 OR status IN ('sealing','cleaning') LIMIT 20").fetchall()
    except sqlite3.DatabaseError as error:
        raise BoardError('NODE_LEDGER_MISMATCH', 'The dispatch ledger could not be verified') from error
    if unresolved:
        fields = ('boardId', 'nodeId', 'taskId', 'attemptId', 'generation')
        raise BoardError('UPGRADE_NOT_IDLE', 'Upgrade requires all node dispatches to settle',
                         unresolvedInboundAttempts=[dict(zip(fields, row, strict=True)) for row in unresolved])


def ensure_idle(state: Path) -> int:
    _idle_node(state)
    with closing(sqlite3.connect((state / 'board.sqlite3').as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        return _idle_board(connection)


def idle_snapshot(state: Path, *, event_head: int | None = None) -> dict:
    _idle_node(state)
    with closing(sqlite3.connect((state / 'board.sqlite3').as_uri() + '?mode=ro', uri=True)) as connection:
        connection.execute('BEGIN')
        schema = _idle_board(connection)
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or connection.execute('PRAGMA foreign_key_check').fetchall():
            raise BoardError('UPGRADE_INVALID_BOARD', 'Board integrity or foreign key checks failed')
        snapshot = backup.database_snapshot(connection, event_head=event_head)
        return {**snapshot, 'schema': schema}


def preflight(state: Path, *, contract_changed: bool) -> dict:
    """The contract boundary decides whether the board must stop changing."""
    if contract_changed:
        return {'schema': ensure_idle(state)}
    with closing(sqlite3.connect((state / 'board.sqlite3').as_uri() + '?mode=ro', uri=True)) as connection:
        schema = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if schema is None or schema[0] != str(SCHEMA_VERSION):
        raise BoardError('UNSUPPORTED_SCHEMA', 'An unchanged contract requires the current board schema')
    return {'schema': SCHEMA_VERSION}


RETIRED_LAUNCH_KEYS = {'HMB_WAIT_CAPACITY': (1, 1024)}


def _read_upgrade_launch_defaults(state: Path) -> dict[str, str]:
    """Read persisted launch settings during upgrade, tolerating retired pre-0.77 keys."""
    from .launcher import LAUNCH_KEYS, read_private
    value = read_private(state / 'launch-settings.json') or {}
    settings = value.get('environment', {})
    allowed = {**LAUNCH_KEYS, **RETIRED_LAUNCH_KEYS}
    if not isinstance(settings, dict) or set(settings) - allowed.keys():
        raise BoardError('LAUNCH_SETTINGS_INVALID', 'Unknown persisted launch setting')
    result = {}
    for key, raw in settings.items():
        lower, upper = allowed[key]
        if not isinstance(raw, str) or not raw.isdecimal() or not lower <= int(raw) <= upper:
            raise BoardError('LAUNCH_SETTINGS_INVALID', 'Invalid persisted launch setting', field=key)
        result[key] = raw
    return result


def _environment(state: Path, target: Path) -> dict:
    from .launcher import LAUNCH_KEYS, service_environment
    # A service started by the upgrade coordinator inherits only the explicit
    # service allowlist; the journal carries forward the operator's launch settings.
    env = service_environment()
    for key in ('HMB_DEV_SOURCE', *RETIRED_LAUNCH_KEYS):
        env.pop(key, None)
    marker = state / 'upgrade.json'
    if marker.exists():
        journal = _read_json(marker)
        for_previous = str(target) == journal.get('previous')
        preserved = (journal.get('previousEnvironment', journal.get('environment', {}))
                     if for_previous else journal.get('environment', {}))
        keys = (*LAUNCH_KEYS, *RETIRED_LAUNCH_KEYS) if for_previous else tuple(LAUNCH_KEYS)
        for key in keys:
            if key in preserved:
                env[key] = str(preserved[key])
    else:
        for key, value in _read_upgrade_launch_defaults(state).items():
            if key in LAUNCH_KEYS:
                env.setdefault(key, value)
    env.update(HMB_STATE_DIR=str(state), HMB_RUNTIME_ROOT=str(target.parent),
               HMB_RUNTIME=str(target), HMB_RUNTIME_IDENTITY='runtime:' + target.name)
    return env


def command(state: Path, target: Path, method: str, params: dict | None = None) -> dict:
    operations = {'health':'health', 'restart':'service_control'}
    payload = dict(params or {})
    if method == 'restart':
        payload['action'] = 'restart'
    # No auto-start while holding the startup fence, including a stale endpoint.
    # The client runs from the target's installed package.
    from .launcher import entry_modules
    client = entry_modules(target)['client']
    script = ("import json,sys; sys.stderr.reconfigure(encoding='utf-8'); "
              "from pathlib import Path; from " + client + " import BoardClient; "
              "sys.stdout.buffer.write((json.dumps(BoardClient(Path(sys.argv[1]),autostart=False).call(sys.argv[2],json.loads(sys.argv[3]))) + '\\n').encode('utf-8'))")
    result = subprocess.run([str(runtime.runtime_python(target)), '-c', script, str(state), operations[method], json.dumps(payload)],
                            env=_environment(state, target), cwd=target, capture_output=True, text=True,
                            encoding='utf-8', timeout=45)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise BoardError('UPGRADE_CLIENT_FAILED', 'Runtime client did not return a valid envelope', method=method)
    if result.returncode or 'error' in data:
        error = data.get('error', {})
        raise BoardError(error.get('code', 'UPGRADE_CLIENT_FAILED'), error.get('message', 'Runtime command failed'))
    return data


def probe(state: Path, target: Path) -> dict | None:
    try:
        health = command(state, target, 'health')
        if health.get('runtimeContentId') == target.name and health.get('runtimeStable'):
            return health
    except (BoardError, subprocess.SubprocessError, OSError):
        pass
    return None


def _detach_node(state: Path, target: Path, *, require_idle: bool) -> None:
    if not _legacy_node_running(state):
        return
    # Address the node with the runtime that registered its named contract.
    script = ("import sys; from pathlib import Path; "
              "from hey_my_buddy.protocol.local_node import stop_local_node; "
              "stop_local_node(Path(sys.argv[1]), require_idle=sys.argv[2]=='1')")
    try:
        result = subprocess.run([str(runtime.runtime_python(target)), '-c', script, str(state),
                                 '1' if require_idle else '0'], env=_environment(state, target), cwd=target,
                                stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8',
                                timeout=OWNER_LOCK_TIMEOUT_SECONDS + 8)
    except (OSError, subprocess.SubprocessError) as error:
        raise BoardError('UPGRADE_NODE_STOP_FAILED', 'Execution Node shutdown could not be confirmed') from error
    if result.returncode or _legacy_node_running(state):
        raise BoardError('UPGRADE_NODE_STOP_FAILED', 'Execution Node shutdown could not be confirmed',
                         reason=result.stderr.strip().splitlines()[-1:] or ['Node ownership lock is held'])


def detach(state: Path, target: Path, *, require_idle: bool, previous: Path | None = None) -> None:
    if (state / 'control.json').exists():
        try:
            command(state, target, 'restart', {'drainSeconds': 0})
        except (BoardError, OSError, subprocess.SubprocessError):
            # A lost restart reply is not a stop receipt. The ownership locks
            # below also cover the window before the endpoint is published.
            pass
    # The old daemon must release both ownership locks before cutover proceeds.
    with file_lock(state / 'control-daemon.lock', timeout=OWNER_LOCK_TIMEOUT_SECONDS), \
         file_lock(state / 'board-owner.lock', timeout=OWNER_LOCK_TIMEOUT_SECONDS):
        _detach_node(state, previous if previous is not None else target, require_idle=require_idle)


@contextmanager
def stopped_owners(state):
    """Fence both independent owners throughout destructive offline work."""
    with ExitStack() as locks:
        for name in ('control-daemon.lock', 'board-owner.lock'):
            locks.enter_context(file_lock(state / name, timeout=OWNER_LOCK_TIMEOUT_SECONDS))
        for path in (_node_root(state) / 'node-start.lock', _legacy_node_lock(state)):
            if native_path(path).exists():
                locks.enter_context(file_lock(path, timeout=OWNER_LOCK_TIMEOUT_SECONDS))
        yield


def _rename_local_node_config_field(state, old_field, new_field):
    from ..protocol.c4_relay import read_private_json, write_private_json

    path = _node_root(state) / 'node-config.json'
    try:
        config = read_private_json(path)
    except FileNotFoundError:
        return
    if old_field in config:
        config[new_field] = config.pop(old_field)
        write_private_json(path, config)


def _restore_node_state(state, schema):
    if schema < 50:
        network = state / 'network'
        _restore_guard(network)
        path = network / 'bridges.json'
        _restore_guard(path, regular=True)
        path.unlink(missing_ok=True)
        private_dirs.remove_tree(network / 'bridges')
    root = _node_root(state)
    if schema < FIRST_NODE_SCHEMA and root.exists():
        # The restored board predates the identity used to create this node.
        # Keep the ownership fences held by the caller throughout the restore.
        keep = frozenset({_legacy_node_lock(state), root / 'node-start.lock'})
        private_dirs.remove_tree(root, keep=keep)
        private_files.sync_directory(root)
    elif schema == 45:
        _rename_local_node_config_field(state, 'nodeName', 'nodeAlias')


def _rebuild_ipc_root(state: Path) -> None:
    """Retire a private Unix namespace under the start and idle owner fences."""
    if os.name == 'nt':
        return
    state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(state_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BoardError('PRIVATE_PATH_UNSAFE', 'IPC removal requires a private state directory', path=str(state))
        try:
            info = os.stat('ipc', dir_fd=state_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BoardError('PRIVATE_PATH_UNSAFE', 'IPC removal requires a private directory without links',
                             path=str(state / 'ipc'))
        shutil.rmtree('ipc', dir_fd=state_fd)
    finally:
        os.close(state_fd)


def _retire_host_files(state: Path) -> list[str]:
    """Remove old Host-only files after the replacement service is verified."""
    removed = [name for name in ('controls', 'submissions')
               if private_dirs.remove_tree(state / name)]
    if removed:
        private_files.sync_directory(state, follow_symlinks=False)
    return removed


def _finish_host_retirement(state: Path, journal: dict) -> dict:
    """Retire schema-34 Host files once; failure cannot fence a verified install."""
    if journal['before']['schema'] >= 35:
        return {}
    try:
        journal['retiredHostDirectories'] = _retire_host_files(state)
    except (OSError, BoardError) as error:
        journal['hostCleanupError'] = _failure_reason(error)
        return {'hostCleanupError': journal['hostCleanupError']}
    return {}


def start(state: Path, target: Path) -> dict:
    from .launcher import entry_modules
    # Callers hold control-start.lock: the record is cleared before the spawn, so
    # every startup error that appears afterwards belongs to this start alone.
    (state / 'startup-error.json').unlink(missing_ok=True)
    log = private_dirs.open_regular_fd(state / 'upgrade-start.log', os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        # A rollback starts the previous runtime's installed daemon.
        child = independent_service_popen([str(runtime.runtime_python(target)), '-m', entry_modules(target)['daemon']], cwd=target,
                                          env=_environment(state, target), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                          close_fds=True)
    finally:
        os.close(log)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if child.poll() is not None:
            from .launcher import read_private
            failure = read_private(state / 'startup-error.json') or {}
            if isinstance(failure.get('code'), str):
                details = failure.get('details')
                raise BoardError(failure['code'], str(failure.get('message') or 'Replacement daemon failed'),
                                 **(details if isinstance(details, dict) else {}))
            raise BoardError('UPGRADE_START_FAILED', 'Replacement daemon exited; see private upgrade-start.log')
        health = probe(state, target)
        if health is not None:
            return health
        time.sleep(.2)
    # SIGTERM runs the daemon's task-cancelling stop handler. Even a rollback
    # startup may be preserving work admitted before a legacy detach, so an
    # upgrade must never use that signal as a timeout cleanup shortcut.
    raise BoardError('UPGRADE_SHUTDOWN_UNCONFIRMED', 'Replacement startup is unconfirmed; journal retained, no process was signalled')


def _restore_guard(path: Path, *, regular: bool = False) -> None:
    if '..' in path.parts:
        raise BoardError('UPGRADE_UNSAFE', 'Restore path contains a parent traversal', path=str(path))
    if private_dirs.linked(path):
        raise BoardError('UPGRADE_UNSAFE', 'Restore path contains a link or reparse point', path=str(path))
    if regular:
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(metadata.st_mode):
            raise BoardError('UPGRADE_UNSAFE', 'Restore path is not an ordinary file', path=str(path))


def _restore_guard_relative(root: Path, relative: str) -> None:
    current = root
    _restore_guard(current)
    for part in Path(relative).parts:
        current = current / part
        _restore_guard(current)


def _checkpoint_stopped_wal(state: Path) -> None:
    """Fold leftover committed WAL frames before copying the stopped board verbatim.

    An older runtime's close-time checkpoint is skipped by SQLite whenever a
    transient read-only connection overlaps shutdown. Call only under both
    exclusive owner locks after idle_snapshot() has verified the board.
    """
    board = state / 'board.sqlite3'
    wal = state / 'board.sqlite3-wal'
    _restore_guard(board, regular=True)
    _restore_guard(wal, regular=True)
    if not wal.exists() or not wal.stat().st_size:
        return
    deadline = time.monotonic() + 2.0
    while True:
        with closing(sqlite3.connect(board, isolation_level=None, timeout=10)) as connection:
            busy = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]
        if busy == 0 and (not wal.exists() or wal.stat().st_size == 0):
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.05)


def restore(state: Path, current: Path) -> None:
    # Keep lexical paths until the state and backup entries have been checked.
    state, current = Path(state), Path(current)
    for path in (state, current):
        _restore_guard(path)
    state, current = state.absolute(), current.absolute()
    snapshot = state / '.restore.sqlite3'
    board = state / 'board.sqlite3'
    sidecars = tuple(state / ('board.sqlite3' + suffix) for suffix in ('-wal', '-shm'))
    compressed = current / 'board.sqlite3.gz'
    for path in (snapshot, board, *sidecars):
        _restore_guard(path, regular=True)
    manifest = backup.verify(current)
    sources = list(backup._regular_files(current / 'state'))
    destinations = [(source, state / source.relative_to(current / 'state')) for source in sources]
    for name in backup.STATE_FILES:
        _restore_guard_relative(state, name)
    for source, destination in destinations:
        _restore_guard(source)
        _restore_guard(destination, regular=True)

    # A crashed earlier restore may have left an ordinary partial snapshot.
    # Remove only that ordinary entry; O_EXCL prevents a raced replacement from
    # being opened for truncation.
    try:
        snapshot.lstat()
    except FileNotFoundError:
        pass
    else:
        _restore_guard(snapshot, regular=True)
        snapshot.unlink()
    try:
        with os.fdopen(private_dirs.open_regular_fd(compressed, os.O_RDONLY), 'rb') as compressed_file, \
             gzip.GzipFile(fileobj=compressed_file, mode='rb') as source, \
             os.fdopen(private_dirs.open_regular_fd(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as destination:
            shutil.copyfileobj(source, destination)
            destination.flush()
            os.fsync(destination.fileno())
        for sidecar in sidecars:
            _restore_guard(sidecar, regular=True)
            sidecar.unlink(missing_ok=True)
        _restore_guard(snapshot, regular=True)
        _restore_guard(board, regular=True)
        os.replace(snapshot, board)
    finally:
        if not private_dirs.linked(snapshot):
            snapshot.unlink(missing_ok=True)
    for source, destination in destinations:
        _restore_guard(source)
        _restore_guard(destination, regular=True)
        temporary = destination.with_name('.restore-' + destination.name)
        _restore_guard(temporary, regular=True)
        try:
            temporary.unlink(missing_ok=True)
            backup._private_copy(source, temporary)
            _restore_guard(temporary, regular=True)
            _restore_guard(destination, regular=True)
            os.replace(temporary, destination)
        finally:
            if not private_dirs.linked(temporary):
                temporary.unlink(missing_ok=True)
    for name in backup.STATE_FILES:
        if f'state/{name}' not in manifest['files']:
            destination = state / name
            _restore_guard_relative(state, name)
            _restore_guard(destination, regular=True)
            destination.unlink(missing_ok=True)
    backup._guard(state)
    private_files.sync_directory(state, follow_symlinks=False)


def _retire_pairing_records(state: Path) -> None:
    """Discard in-flight links and claims bound to the replaced contract."""
    from ..protocol.c4_relay import read_private_json, write_private_json

    path = state / 'network' / 'pairing.json'
    backup._guard_relative(state, 'network/pairing.json')
    try:
        read_private_json(path)
    except FileNotFoundError:
        return
    write_private_json(path, {'invites': {}, 'claims': {}})


def _migrate_single_bridge(state: Path) -> None:
    """Move a stopped pre-50 network to one locally identified bridge."""
    from ..protocol.c4_relay import read_private_json, write_private_json

    network = state / 'network'
    with closing(sqlite3.connect(state / 'board.sqlite3')) as connection:
        board = connection.execute('SELECT board_id FROM board_identity WHERE id=1').fetchone()[0]
    backup._guard_relative(state, 'network/config.json')
    try:
        config = read_private_json(network / 'config.json')
    except FileNotFoundError:
        config_path = _node_root(state) / 'node-config.json'
        backup._guard_relative(state, 'local-node/node-config.json')
        try:
            node = read_private_json(config_path)
        except FileNotFoundError:
            pass
        else:
            node.pop('boardInputs', None)
            for board_id, entry in node['boards'].items():
                if board_id != board and isinstance(entry, dict) and 'bridgeId' not in entry:
                    node['boards'][board_id] = {'token': entry['token'], 'state': 'draining-revoked'}
            write_private_json(config_path, node)
        pairing_path = network / 'pairing.json'
        backup._guard_relative(state, 'network/pairing.json')
        try:
            pairing = read_private_json(pairing_path)
        except FileNotFoundError:
            pass
        else:
            for collection in ('invites', 'claims'):
                if collection in pairing:
                    pairing[collection] = {key: entry for key, entry in pairing[collection].items()
                                           if 'bridgeId' in entry}
            write_private_json(pairing_path, pairing)
        return
    if not isinstance(config, dict) or not isinstance(config.get('relayId'), str):
        raise BoardError('UPGRADE_INVALID_NETWORK', 'The existing network configuration is invalid')
    with closing(sqlite3.connect(state / 'board.sqlite3')) as connection:
        bridge_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f'hmb-migrated-bridge:{board}'))
        root = network / 'bridges' / bridge_id
        for name in ('bridges', 'bridges.json'):
            backup._guard_relative(state, f'network/{name}')
            if (network / name).exists():
                raise BoardError('UPGRADE_INVALID_NETWORK', 'A multi-bridge configuration already exists')
        private_dirs.ensure_private_dir(root)
        for name in ('relay-state', 'known-peers.json'):
            source = network / name
            backup._guard_relative(state, f'network/{name}')
            if name == 'relay-state' and source.exists():
                if os.name == 'nt':
                    if list(backup._regular_files(source)):
                        from ..windows_files import copy_token_user_only_tree
                        copy_token_user_only_tree(source, root / name)
                else:
                    for file in backup._regular_files(source):
                        backup._private_copy(file, root / name / file.relative_to(source))
            elif name != 'relay-state' and source.exists():
                backup._private_copy(source, root / name)
        config_path = _node_root(state) / 'node-config.json'
        backup._guard_relative(state, 'local-node/node-config.json')
        try:
            node = read_private_json(config_path)
        except FileNotFoundError:
            node = None
        if node is not None:
            for board_id, entry in node['boards'].items():
                if board_id != board and isinstance(entry, dict):
                    entry['bridgeId'] = bridge_id
            node.pop('boardInputs', None)
            write_private_json(config_path, node)
        pairing_path = network / 'pairing.json'
        backup._guard_relative(state, 'network/pairing.json')
        try:
            pairing = read_private_json(pairing_path)
        except FileNotFoundError:
            pairing = None
        if pairing is not None:
            for collection in ('invites', 'claims'):
                for entry in pairing.get(collection, {}).values():
                    entry['bridgeId'] = bridge_id
            write_private_json(pairing_path, pairing)
        connection.execute("UPDATE execution_nodes SET bridge_id=? WHERE is_local=0 AND trust_state='active'", (bridge_id,))
        connection.commit()
        write_private_json(network / 'bridges.json', {'format': 1, 'bridges': [config | {'bridgeId': bridge_id}]})


def _finish_network_migration(state: Path, journal: dict) -> dict:
    """Retire the old network files only after verified cutover."""
    if (not journal.get('contractChanged') or journal.get('before', {}).get('schema', SCHEMA_VERSION) >= 50
            or not (state / 'network' / 'bridges.json').exists()):
        return {}
    try:
        for name in ('config.json', 'known-peers.json', 'relay.json', 'c4-relay.log'):
            path = state / 'network' / name
            _restore_guard(path, regular=True)
            path.unlink(missing_ok=True)
        for name in ('relay-state', 'relay-ipc'):
            private_dirs.remove_tree(state / 'network' / name)
    except (OSError, BoardError) as error:
        return {'networkCleanupError': str(error)}
    return {}


def verify_started(state: Path, target: Path, health: dict, before: dict, *, contract_changed: bool = True) -> dict:
    if health.get('persistenceError'):
        raise BoardError('UPGRADE_VERIFY_FAILED', 'Replacement service reported a persistence error',
                         persistenceError=health['persistenceError'])
    expected_schema = before['schema']
    if health.get('runtimeContentId') != target.name or not health.get('runtimeStable') or health.get('schemaVersion') != expected_schema:
        raise BoardError('UPGRADE_VERIFY_FAILED', 'Replacement runtime identity or schema did not match',
                         tables=['meta'] if health.get('schemaVersion') != expected_schema else [])
    settings = before.get('runtimeSettings', {})
    if any(health.get(key) != value for key, value in settings.items()):
        raise BoardError('UPGRADE_VERIFY_FAILED', 'Configured runtime capacity changed')
    from .launcher import entry_modules
    if entry_modules(target)['daemon'] == 'hey_my_buddy.cli.daemon':
        info = health.get('localNode', {})
        local = _read_json(_node_root(state) / 'node-config.json')
        with closing(sqlite3.connect((state / 'board.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
            node_id, = db.execute('SELECT node_id FROM execution_nodes WHERE is_local=1').fetchone()
        if (info.get('pid') != health.get('pid') or info.get('runtime') != 'runtime:' + target.name
                or info.get('nodeId') != node_id or info.get('ledgerId') != local['ledgerId']):
            raise BoardError('UPGRADE_VERIFY_FAILED', 'Unified service node identity did not match')
    if contract_changed:
        actual = idle_snapshot(state, event_head=before.get('eventHead'))
        expected_tables = set(before['tables'])
        if set(actual['tables']) != expected_tables:
            raise BoardError('UPGRADE_VERIFY_FAILED', 'Database table inventory changed',
                             tables=sorted(set(actual['tables']) ^ expected_tables))
        changed = [name for name, value in before['fingerprints'].items()
                   if actual['fingerprints'].get(name) != value]
        if changed:
            raise BoardError('UPGRADE_VERIFY_FAILED', 'Retained database values changed', tables=changed)
    return {'runtimeContentId': target.name, 'schemaVersion': expected_schema,
            **({'retainedDataFingerprints': True} if contract_changed else {})}


def _failure_reason(error: Exception) -> dict:
    """The same structured cause goes to the returned error and the durable journal."""
    reason = error.payload() if isinstance(error, BoardError) else {'code':type(error).__name__, 'message':str(error)}
    reason.setdefault('details', {}).setdefault('tables', [])
    return reason


def _skill_paths(journal: dict) -> tuple[Path, Path, Path] | None:
    if not journal.get('skillTarget'):
        return None
    from .skill_install import agent_skills_home, harness_link_locations, _is_link, SKILL
    try:
        target, staged, previous = (Path(journal[name]) for name in ('skillTarget', 'skillStage', 'skillPrevious'))
        expected = resolved_path(agent_skills_home()) / SKILL
        suffix = staged.name.removeprefix('.hey-my-buddy-upgrade-stage-')
        if (not all(is_absolute_path(path) and not _is_link(path) for path in (target, staged, previous))
                or resolved_path(target) != expected or resolved_path(staged.parent) != expected.parent
                or resolved_path(previous.parent) != expected.parent
                or re.fullmatch(r'[0-9a-f]{32}', suffix) is None
                or staged.name != '.hey-my-buddy-upgrade-stage-' + suffix
                or previous.name != '.hey-my-buddy-upgrade-previous-' + suffix):
            raise ValueError('unsafe skill paths')
        facts = journal['harnessLinks']
        locations = harness_link_locations()
        if not isinstance(facts, dict) or facts.keys() != locations.keys():
            raise ValueError('invalid harness link inventory')
        for name, fact in facts.items():
            if (not isinstance(fact, dict) or set(fact) != {'path', 'existedBefore', 'enabled', 'created'}
                    or not isinstance(fact['path'], str) or Path(fact['path']) != locations[name][0]
                    or any(type(fact[key]) is not bool for key in ('existedBefore', 'enabled', 'created'))
                    or (fact['created'] and (fact['existedBefore'] or not fact['enabled']))):
                raise ValueError('unsafe harness link fact')
        return target, staged, previous
    except (BoardError, KeyError, TypeError, ValueError):
        raise BoardError('UPGRADE_RECOVERY_REQUIRED', 'Journal skill paths do not match this installation') from None


def _restore_skill(journal: dict, paths: tuple[Path, Path, Path] | None) -> None:
    if paths is None:
        return
    target, staged, previous = paths
    if native_path(previous).exists():
        if native_path(target).exists():
            shutil.rmtree(native_path(target))
        native_path(previous).rename(native_path(target))
    elif journal.get('skillHadPrevious') is False and native_path(target).exists() and not native_path(staged).exists():
        shutil.rmtree(native_path(target))
    if native_path(staged).exists():
        shutil.rmtree(native_path(staged))
    from .skill_install import _restore_links
    _restore_links(journal['harnessLinks'], target)


def _publish_skill(journal: dict, paths: tuple[Path, Path, Path] | None) -> None:
    if paths is None:
        return
    target, staged, previous = paths
    if native_path(target).exists():
        native_path(target).rename(native_path(previous))
    native_path(staged).rename(native_path(target))
    from .skill_install import _link_harnesses
    _link_harnesses(target, journal['harnessLinks'])


def _verify_skill_generation(paths: tuple[Path, Path, Path] | None, target: Path, health: dict) -> None:
    if paths is None:
        return
    from .skill_install import _marker
    skill = paths[1] if native_path(paths[1]).exists() else paths[0]
    marker = _marker(skill)
    ready = runtime.read_ready(target)
    if (marker is None or marker.get('contract') != health.get('contractVersion')
            or marker.get('sourceCommit') != ready.get('sourceCommit')):
        raise BoardError('UPGRADE_VERIFY_FAILED', 'Skill, launcher and runtime generation do not match')


def _finish_skill(paths: tuple[Path, Path, Path] | None) -> str | None:
    if paths is None:
        return
    _, staged, previous = paths
    errors = []
    for path in (previous, staged):
        try:
            if native_path(path).exists():
                shutil.rmtree(native_path(path))
        except OSError as error:
            errors.append(f'{path}: {error}')
    return '; '.join(errors) if errors else None


def retain_runtimes(state: Path, target: Path, previous: Path) -> dict:
    from ..blackboard.store.store import BoardStore
    from ..blackboard.tasks.storage import prune_old_runtimes
    try:
        write_journal(state / 'runtime-retention.json', {'current':target.name, 'previous':previous.name})
        store = BoardStore(state)
        try:
            return prune_old_runtimes(store)
        finally:
            store.db.close()
    except (BoardError, OSError) as cleanup_error:
        return {'complete':False, 'error':cleanup_error.code if isinstance(cleanup_error, BoardError) else type(cleanup_error).__name__,
                'message':str(cleanup_error),
                'note':'Upgrade verified; cleanup can be retried independently'}


@contextmanager
def _prepare_runtime(state: Path, *, skill_source: Path | None):
    """Fence the installed service's reclaimer until it stops.

    The storage fence covers both planning and pending-removal recovery. Even a
    freshly READY runtime can be reclaimed before the cutover retains it.
    Normal installation already serializes installers through the skill lock.
    """
    from ..blackboard.tasks.storage import locked

    with locked(state, blocking=True):
        installed = (runtime.materialize(root=skill_source / 'package')
                     if skill_source is not None else runtime.materialize())
        yield installed


def upgrade(state: Path, *, skill_source: Path | None = None, skill_target: Path | None = None) -> dict:
    root = runtime.runtime_root().resolve()
    if (state / 'upgrade.json').exists():
        with file_lock(state / 'upgrade.lock'), file_lock(state / 'control-start.lock'):
            return recover(state, root)
    if not (state / 'control.json').exists():
        raise BoardError('UPGRADE_NOT_RUNNING', 'Start the installed service before upgrading')
    endpoint = _read_json(state / 'control.json')
    identity = endpoint.get('runtimeIdentity', '')
    if not isinstance(identity, str) or not identity.startswith('runtime:'):
        raise BoardError('UPGRADE_NO_ROLLBACK_RUNTIME', 'Upgrade needs a proven previous stable runtime')
    previous = root / identity.removeprefix('runtime:')
    if not runtime.is_ready(previous):
        raise BoardError('UPGRADE_NO_ROLLBACK_RUNTIME', 'Previous stable runtime is unavailable')
    health_before = probe(state, previous)
    if health_before is None or health_before.get('serviceId') != endpoint.get('serviceId') or health_before.get('pid') != endpoint.get('pid'):
        raise BoardError('UPGRADE_IDENTITY_CHANGED', 'The live installed service does not match its recorded runtime identity')
    target_env = {'HMB_MAX_CONCURRENT': str(health_before['maxConcurrent'])}
    previous_env = dict(target_env)
    previous_settings = {'maxConcurrent': health_before['maxConcurrent']}
    if health_before.get('waitCapacity') is not None:
        previous_env['HMB_WAIT_CAPACITY'] = str(health_before['waitCapacity'])
        previous_settings['waitCapacity'] = health_before['waitCapacity']
    target_settings = {'maxConcurrent': health_before['maxConcurrent']}
    contract_version = endpoint['contractVersion']
    contract_changed = contract_version != CONTRACT_VERSION
    before = preflight(state, contract_changed=contract_changed)
    before['runtimeSettings'] = previous_settings
    with ExitStack() as preparation:
        # Keep the old daemon serving work, excluding its storage reclaimer while
        # preparing the runtime, before taking the short service ownership fence.
        materialized = preparation.enter_context(_prepare_runtime(state, skill_source=skill_source))
        target = Path(materialized['runtimeDir'])
        if previous == target and skill_source is None:
            return {'upgraded': False, 'reason': 'already-current', 'runtimeContentId': target.name}
        marker = state / 'upgrade.json'
        with file_lock(state / 'upgrade.lock'), file_lock(state / 'control-start.lock'):
            if marker.exists():
                raise BoardError('UPGRADE_RECOVERY_REQUIRED', 'An interrupted upgrade journal exists; recover it before another upgrade')
            attached = probe(state, previous)
            if attached is None or attached.get('serviceId') != endpoint.get('serviceId'):
                raise BoardError('UPGRADE_IDENTITY_CHANGED', 'The installed service changed during runtime preparation')
            skill_paths = None
            skill_stage = None
            skill_previous = None
            if skill_source is not None:
                from .skill_install import _is_link
                if skill_target is None or _is_link(skill_target):
                    raise BoardError('SKILL_TARGET_CONFLICT', 'Upgrade skill target is missing or linked')
                from .skill_install import _marker, _is_product_skill
                if native_path(skill_target).exists() and not (_marker(skill_target) or _is_product_skill(skill_target)):
                    raise BoardError('SKILL_TARGET_CONFLICT', 'Upgrade skill target is not a hey-my-buddy skill')
                suffix = uuid.uuid4().hex
                skill_stage = skill_target.with_name(f'.hey-my-buddy-upgrade-stage-{suffix}')
                skill_previous = skill_target.with_name(f'.hey-my-buddy-upgrade-previous-{suffix}')
                shutil.copytree(native_path(skill_source), native_path(skill_stage), symlinks=True)
                from .skill_install import write_runtime_hint
                write_runtime_hint(skill_stage, target)
                skill_paths = skill_target, skill_stage, skill_previous
            journal = {'startedAt': utc_now(), 'previous': str(previous), 'target': str(target), 'phase': 'preflight',
                       'contractChanged': contract_changed, 'before': before,
                       'environment': target_env, 'previousEnvironment': previous_env}
            if skill_stage is not None:
                from .skill_install import _link_facts
                journal.update(skillTarget=str(skill_target), skillStage=str(skill_stage), skillPrevious=str(skill_previous),
                               skillHadPrevious=native_path(skill_target).exists(), harnessLinks=_link_facts())
            write_journal(marker, journal)
            backed_up = None
            active = previous
            detached = False
            try:
                # A same-contract installation preserves live work.
                detach(state, previous, require_idle=contract_changed)
                detached = True
                preparation.close()
                with stopped_owners(state):
                    if contract_changed:
                        before = idle_snapshot(state)
                        before['runtimeSettings'] = previous_settings
                        journal['before'] = before
                        _checkpoint_stopped_wal(state)
                        backed_up = backup.create(state, runtime_identity={'identity': identity}, plugin_commit=runtime.read_ready(previous).get('sourceCommit'), contract_version=contract_version)
                        journal.update(phase='backed-up', backup=backed_up)
                        write_journal(marker, journal)
                    expected = {**before, 'runtimeSettings': target_settings}
                    if contract_changed and before['schema'] < SCHEMA_VERSION:
                        migration = upgrade_state(state)
                        if migration['sourceSchema'] == 45:
                            _rename_local_node_config_field(state, 'nodeAlias', 'nodeName')
                        if migration['sourceSchema'] < 50:
                            _migrate_single_bridge(state)
                        expected = {**idle_snapshot(state), 'runtimeSettings': target_settings}
                        journal['schemaUpgrade'] = migration
                    if contract_changed:
                        _retire_pairing_records(state)
                    journal.update(phase='prepared', expected=expected)
                    write_journal(marker, journal)
                    if contract_changed:
                        _rebuild_ipc_root(state)
                active = target
                health = start(state, target)
                evidence = verify_started(state, target, health, expected, contract_changed=contract_changed)
                _verify_skill_generation(skill_paths, target, health)
                journal.update(phase='skill-switching', expected=expected)
                write_journal(marker, journal)
                _publish_skill(journal, skill_paths)
                write_journal(marker, journal)
                write_active_runtime(state, target, target_env)
                journal.update(phase='verified', verification=evidence)
                write_journal(marker, journal)
            except Exception as failure:
                reason = _failure_reason(failure)
                try:
                    _restore_skill(journal, skill_paths)
                    if active == previous and not detached:
                        surviving = probe(state, previous)
                        if surviving is not None:
                            write_active_runtime(state, previous, previous_env)
                            journal.update(phase='not-switched', failure=reason)
                            write_journal(state / 'upgrade-last.json', journal)
                            clear_journal(marker)
                            error = failure.payload() if isinstance(failure, BoardError) and failure.code == 'UPGRADE_NOT_IDLE' else {'code':'UPGRADE_NOT_SWITCHED','message':'Upgrade could not detach; the previous service remains available'}
                            error.setdefault('details', {})['reason'] = reason
                            return {'upgraded':False, 'error':error}
                    if active == target and detached:
                        detach(state, active, require_idle=contract_changed, previous=previous)
                    if backed_up is not None:
                        with stopped_owners(state):
                            ensure_idle(state)
                            restore(state, Path(backed_up['path']))
                            _restore_node_state(state, before['schema'])
                            _rebuild_ipc_root(state)
                    # A race admitted work before the old daemon detached: preserve it
                    # and restart the previous runtime without restoring an older DB.
                    recovered = start(state, previous)
                    evidence = (verify_started(state, previous, recovered, before, contract_changed=contract_changed)
                                if backed_up is not None or not contract_changed else {'runtimeContentId':previous.name, 'workPreserved':True})
                    write_active_runtime(state, previous, previous_env)
                    journal.update(phase='rolled-back', rollback=evidence, failure=reason)
                    write_journal(state / 'upgrade-last.json', journal)
                    clear_journal(marker)
                    if backed_up is None and isinstance(failure, BoardError) and failure.code == 'UPGRADE_NOT_IDLE':
                        error = failure.payload()
                    else:
                        restored = 'Installation failed; the previous runtime and backup were restored' if backed_up is not None else 'Installation failed; the previous runtime was restored'
                        error = {'code':'UPGRADE_ROLLED_BACK', 'message':restored}
                    error.setdefault('details', {})['reason'] = reason
                    return {'upgraded':False, 'error':error,
                            **({'backup':backed_up} if backed_up is not None else {}), 'rollback':evidence}
                except Exception as recovery:
                    journal.update(phase='recovery-required', failure=reason, recoveryFailure=_failure_reason(recovery))
                    write_journal(marker, journal)
                    write_journal(state / 'upgrade-last.json', journal)
                    retained = 'journal and backup retained' if backed_up is not None else 'journal retained'
                    raise BoardError('UPGRADE_RECOVERY_REQUIRED', f'Automatic rollback could not prove recovery; {retained}; rerun install to recover', journal=str(marker),
                                     reason=reason, recoveryReason=journal['recoveryFailure']) from recovery
            host_cleanup = _finish_host_retirement(state, journal)
            network_cleanup = _finish_network_migration(state, journal)
            write_journal(state / 'upgrade-last.json', journal)
            skill_cleanup_error = _finish_skill(skill_paths)
            journal_error = None
            try:
                clear_journal(marker)
            except OSError as error:
                journal_error = str(error)
            pruning = retain_runtimes(state, target, previous)
            return {'upgraded':True, **({'backup':backed_up} if backed_up is not None else {}), 'verification':evidence, 'previousRuntime':previous.name,
                    'rollback':None, 'runtimePruning':pruning,
                    **host_cleanup,
                    **network_cleanup,
                    **({'skillCleanupError':skill_cleanup_error} if skill_cleanup_error is not None else {}),
                    **({'journalError':journal_error} if journal_error is not None else {})}


def recover(state: Path, root: Path) -> dict:
    """Resume an interrupted journal under both launcher fences; never cancel work."""
    marker = state / 'upgrade.json'
    journal = _read_json(marker)
    contract_changed = journal['contractChanged']
    skill_paths = _skill_paths(journal)  # Validate destructive recovery paths before touching a service.
    previous, target = Path(journal['previous']), Path(journal['target'])
    for path in (previous, target):
        if path.parent.resolve() != root or path.is_symlink() or not runtime.is_ready(path):
            raise BoardError('UPGRADE_RECOVERY_REQUIRED', 'Journal runtime identity cannot be verified')
    target_health = probe(state, target)
    previous_health = probe(state, previous)
    if journal.get('phase') == 'verified' and target_health is not None:
        _detach_node(state, previous, require_idle=contract_changed)
        evidence = verify_started(state, target, target_health, journal['expected'],
                                  contract_changed=contract_changed)
        _verify_skill_generation(skill_paths, target, target_health)
        write_active_runtime(state, target, journal.get('environment'))
        journal.update(verification=evidence)
        host_cleanup = _finish_host_retirement(state, journal)
        network_cleanup = _finish_network_migration(state, journal)
        write_journal(state / 'upgrade-last.json', journal)
        skill_cleanup_error = _finish_skill(skill_paths)
        journal_error = None
        try:
            clear_journal(marker)
        except OSError as error:
            journal_error = str(error)
        pruning = retain_runtimes(state, target, previous)
        return {'upgraded':True, 'recoveredJournal':True, 'verification':evidence, 'runtimePruning':pruning,
                **host_cleanup,
                **network_cleanup,
                **({'backup':journal['backup']} if 'backup' in journal else {}),
                **({'skillCleanupError':skill_cleanup_error} if skill_cleanup_error is not None else {}),
                **({'journalError':journal_error} if journal_error is not None else {})}
    # A changed-contract cutover records its backup before starting the target.
    # Without that record the board still holds the previous service's work.
    if journal.get('phase') == 'preflight' or (contract_changed and 'backup' not in journal):
        if target_health is not None:
            raise BoardError('UPGRADE_RECOVERY_REQUIRED', 'Unexpected target owner before a recorded cutover')
        if previous_health is None or _legacy_node_running(state):
            detach(state, previous, require_idle=False)
            # No backup/cutover happened: preserve old workers and any work that
            # raced the old-version preflight rather than attempting to retire it.
            previous_health = start(state, previous)
        if not contract_changed:
            evidence = verify_started(state, previous, previous_health, journal['before'], contract_changed=False)
        else:
            evidence = {'runtimeContentId':previous.name,'workPreserved':True}
        write_active_runtime(state, previous, journal.get('previousEnvironment', journal.get('environment')))
        _restore_skill(journal, skill_paths)
        clear_journal(marker)
        return {'upgraded':False, 'recoveredJournal':True, 'rollback':evidence}
    if contract_changed:
        ensure_idle(state)
    if target_health is not None:
        detach(state, target, require_idle=contract_changed, previous=previous)
    elif previous_health is not None:
        detach(state, previous, require_idle=contract_changed)
    else:
        detach(state, target, require_idle=contract_changed, previous=previous)
    with stopped_owners(state):
        if contract_changed:
            ensure_idle(state)
            saved = journal.get('backup')
            if saved is not None:
                current = state / 'backups/current'
                if Path(saved['path']) != current:
                    raise BoardError('UPGRADE_RECOVERY_REQUIRED', 'Journal backup path does not match this installation')
                restore(state, current)
            before = idle_snapshot(state)
            _restore_node_state(state, before['schema'])
            _rebuild_ipc_root(state)
        else:
            before = journal['before']
    health = start(state, previous)
    evidence = verify_started(state, previous, health, before, contract_changed=contract_changed)
    write_active_runtime(state, previous, journal.get('previousEnvironment', journal.get('environment')))
    _restore_skill(journal, skill_paths)
    journal.update(phase='rolled-back', rollback=evidence)
    write_journal(state / 'upgrade-last.json', journal)
    clear_journal(marker)
    return {'upgraded':False, 'recoveredJournal':True,
            **({'backup':journal['backup']} if 'backup' in journal else {}), 'rollback':evidence}
