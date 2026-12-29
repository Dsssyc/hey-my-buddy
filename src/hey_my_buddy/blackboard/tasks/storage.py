"""Guarded storage inventory and confirmed reclamation; no process termination."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from ...paths import is_absolute_path, native_path
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import TYPE_CHECKING
import uuid

import psutil

from ... import private_dirs, private_files
from ...process_observation import observe_open_paths, observe_process_argv
from ...protocol import schemas
from ...protocol.node_control import MAX_FACT_ITEMS, SHA256_PATTERN
from ..store.db import utc_now
from ...errors import BoardError
from ...install.runtime import DEFAULT_RUNTIME_ROOT, INSTALL_LOCK, is_ready, installation_lock, runtime_root
from .macro_task_deletion_workspace import (
    NODE_CLEANUP_RETRYABLE, cleanup_node_workspace, managed_never_dispatched, mark_workspace_cleaned,
)

if TYPE_CHECKING:
    from ..store.store import BoardStore

GRACE_SECONDS = 3 * 86400
_RUNTIME_ID = r'[0-9a-f]{32}'
_BUILD_DIRECTORY = re.compile(r'\.(' + _RUNTIME_ID + r')\.build-.+')


def tree_info(path: Path, *, exclude=()) -> tuple[int, str, bool, bool]:
    """Size, mutation fingerprint, link safety and scan stability.

    The measured tree belongs to other processes too: an entry that vanishes
    between its listing and its lstat proves the tree changing under the scan.
    Such a scan reports an approximate size and no fingerprint, because the
    digest of a partial listing is not a mutation fingerprint of anything.
    """
    path = private_dirs._absolute(path)
    size = 0
    digest = hashlib.sha256()
    safe = not private_dirs.linked(path)
    if not safe:
        return 0, '', False, True
    if not native_path(path).exists():
        return 0, '', safe, True
    paths = []
    changing = False
    def collect(item: Path):
        nonlocal changing
        if item in exclude:
            return
        paths.append(item)
        if private_dirs.linked(item) or not native_path(item).is_dir():
            return
        try:
            with os.scandir(native_path(item)) as entries:
                children = [item / entry.name for entry in entries]
        except FileNotFoundError:
            changing = True
            return
        for child in children:
            collect(child)
    collect(path)
    for item in sorted(paths):
        try:
            stat = native_path(item).lstat()
        except FileNotFoundError:
            changing = True
            continue
        if not private_dirs.linked(item) and native_path(item).is_file():
            size += stat.st_size
        digest.update(f'{item.relative_to(path)}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_mode}\n'.encode())
    if changing:
        return size, '', safe, False
    return size, digest.hexdigest(), safe, True


def _service_process_modules() -> dict[str, str]:
    """Exact ``-m`` modules for the current runtime's services."""
    from ...install.entrypoints import ENTRY_MODULES, SERVICE_ROLES
    return {modules[role]: role for modules in ENTRY_MODULES.values() for role in SERVICE_ROLES}


def process_inventory(state: Path) -> tuple[list[dict], list[str], bool]:
    """Only observations. Commands and unrelated process details never escape."""
    rows, problems = observe_process_argv()
    known = not problems
    services = _service_process_modules()
    orphans, commands = [], []
    for process, argv in rows:
        pid = process.pid
        command = ' '.join(argv)
        commands.append(command)
        kind = next((services[argv[index + 1]] for index, token in enumerate(argv[:-1])
                     if token == '-m' and argv[index + 1] in services), None)
        if kind is None:
            continue
        observed_state = None
        if kind == 'execution':
            startup = next((argv[index + 1] for index, token in enumerate(argv[:-1])
                            if token == '--startup'), None)
            if startup:
                path = Path(startup)
                observed_state = next((str(parent.parent) for parent in path.parents
                                       if parent.name in {'local-node', 'harnesses'}), None)
        # Daemon argv can omit its state root. Control identity provides one exact
        # positive match, but no missing PID is interpreted as stopped.
        try:
            current = json.loads(private_files.read_text(state / 'control.json'))
            if pid == current.get('pid'):
                observed_state = str(state)
        except (OSError, ValueError, BoardError):
            pass
        if observed_state is None:
            try:
                roots = {str(Path(item.path).parent) for item in process.open_files()
                         if Path(item.path).name in {'board-owner.lock', 'control-daemon.lock'}}
                if len(roots) == 1:
                    observed_state = roots.pop()
            except psutil.NoSuchProcess:
                commands.pop()
                continue
            except (psutil.Error, OSError):
                known = False
        runtime = next((str(parent) for parent in Path(argv[0]).parents
                        if parent.parent.name == 'runtime'), None)
        if observed_state is not None:
            observed_state = str(Path(observed_state).resolve())
        if observed_state != str(state):
            orphans.append({'pid': pid, 'kind': kind, 'stateDir': observed_state,
                            'runtimeDir': runtime})
    return orphans, commands, known


def runtime_usage(directory: Path, commands: list[str], known: bool, *, reported: set[psutil.Process] | None = None) -> list[str]:
    if not known or os.name == 'nt':
        return ['process-inspection-unavailable']
    prefixes = {str(directory), str(directory.resolve())}
    if any(prefix in command for command in commands for prefix in prefixes):
        return ['runtime-in-use']
    opened, error, available, denied = observe_open_paths()
    if error or not available:
        return ['process-inspection-unavailable']
    if reported is None:
        reported = set()
    for observation in denied:
        if observation.process not in reported:
            print(f'hey_my_buddy.storage: {observation}', file=sys.stderr, flush=True)
            reported.add(observation.process)
    if any(path == prefix or path.startswith(prefix + os.sep)
           for paths in opened.values() for path in paths for prefix in prefixes):
        return ['runtime-in-use']
    return []


@contextmanager
def _runtime_removal_locks(path: Path, *, create: bool):
    lock_path = path.parent / INSTALL_LOCK
    if not create and not lock_path.exists() and not lock_path.is_symlink():
        yield
        return
    with installation_lock(lock_path, blocking=False, create=create):
        yield


def _runtime_lock_reasons(path: Path) -> list[str]:
    try:
        with _runtime_removal_locks(path, create=False):
            return []
    except BlockingIOError:
        return ['runtime-installation-active']
    except (BoardError, OSError):
        return ['runtime-lock-unproven']


def _runtime_leftover_recent(path: Path, now: float) -> bool:
    if now - path.lstat().st_mtime < GRACE_SECONDS:
        return True
    if path.is_dir():
        with os.scandir(path) as entries:
            for entry in entries:
                child = Path(entry.path)
                if private_dirs.linked(child):
                    if now - child.lstat().st_mtime < GRACE_SECONDS:
                        return True
                elif _runtime_leftover_recent(child, now):
                    return True
    return False


def _workspace_reference_rows(connection):
    """Physical references in retained facts, without filtering their state.

    Integration targets need not be a run's execution workspace: verifying a
    target ref can leave its checkout unchanged. Cleanup plans likewise retain
    their exact path and identity even after reservations have been released.
    Include durable inputs, results and receipts that can retain other physical
    locations.
    """
    for table in (
        'tasks', 'attempts', 'artifacts', 'macro_tasks', 'resource_claims', 'messages',
        'events', 'commands', 'decision_requests', 'harness_health',
        'workflow_runs', 'workspace_reservations',
        'workflow_continuations', 'workflow_turns', 'workflow_artifacts',
        'workflow_requests', 'workflow_scope_versions', 'workflow_workspace_conflicts',
        'workflow_integrations', 'workspace_cleanup_plans', 'workflow_cancellations'):
        for row in connection.execute('SELECT * FROM ' + table):
            yield table, row


def submission_references(connection, manifest: dict, request_id: str, directory: Path) -> list[str]:
    """Prove the new logical allocation is unregistered, including retained uses.

    Existing workspaces borrow their checkout, so its other readers do not own
    this request's records or refs. A worktree's checkout identity belongs to
    its allocation and protects references independently of path spelling.
    """
    return _allocation_reference_sets(_workspace_reference_rows(connection), [(manifest, request_id)],
                                      directories=[str(directory)])[0]


def _allocation_reference_sets(rows, allocations, *, directories=None, on_reference=None):
    """One streaming pass, one parse per structured field, bounded by a row.

    Exact tokens and normalized ancestor paths match every candidate together.
    No state filter is safe: historical receipts and malformed structured facts
    can still retain a location. Only the reason sets survive each input row.
    """
    if not allocations:
        return []
    reasons = [set() for _ in allocations]
    tokens, paths = {}, {}
    for index, (manifest, request_id) in enumerate(allocations):
        identities = [manifest['workspaceId'], request_id, manifest.get('manifestSha256')]
        for token in identities:
            if isinstance(token, str):
                tokens.setdefault(token, set()).add(index)
        directory = directories[index] if directories is not None else str(Path(manifest['checkoutRoot']).parent)
        paths.setdefault(directory, set()).add(index)

    def matches(value):
        if isinstance(value, dict):
            for item in value.values():
                yield from matches(item)
        elif isinstance(value, list):
            for item in value:
                yield from matches(item)
        elif isinstance(value, str):
            yield from tokens.get(value, ())
            if is_absolute_path(value):
                for path in {value, os.path.normpath(value)}:
                    while True:
                        yield from paths.get(path, ())
                        parent = os.path.dirname(path)
                        if parent == path:
                            break
                        path = parent

    for table, row in rows:
        referenced = set()
        unproven = False
        for field in row.keys():
            value = row[field]
            if isinstance(value, str) and field.endswith('_json'):
                try:
                    value = json.loads(value)
                except ValueError:
                    unproven = True
            referenced.update(matches(value))
        for index in referenced:
            reasons[index].add(table + '-reference')
            if on_reference is not None:
                on_reference(index, table, row)
        if unproven:
            for index, item in enumerate(reasons):
                item.add(table + '-reference-unproven')
                if on_reference is not None and index not in referenced:
                    on_reference(index, table, row)
    return [sorted(item) for item in reasons]


def _macro_allocations(connection, macro_id=None, node_id=None):
    return connection.execute(
        "SELECT w.*,COALESCE(n.alias,n.node_name) AS node_alias,n.ledger_id"
        " FROM remote_managed_workspaces w"
        " JOIN execution_nodes n USING(node_id) WHERE w.state!='cleaned'"
        " AND (? IS NULL OR w.macro_task_id=?) AND (? IS NULL OR w.node_id=?)"
        " ORDER BY w.macro_task_id,w.node_id,w.workspace_id",
        (macro_id, macro_id, node_id, node_id),
    ).fetchall()


def _remote_candidate(row):
    return {'id': row['workspace_id'], 'category': 'remote-workspaces',
            'workspaceId': row['workspace_id'], 'nodeId': row['node_id'], 'nodeAlias': row['node_alias'],
            'nodeLedgerId': row['node_ledger_id'] or row['ledger_id'],
            'macroTaskId': row['macro_task_id'], 'state': row['state'],
            'bytes': None, 'fingerprint': None, 'measuredAt': None, 'remoteState': 'unknown',
            'missingAtPath': False, 'eligible': False, 'reasons': ['retained-macro-workspace'],
            'warning': 'Files you place in the managed directory will also be removed when it is cleared.'}


def _macro_clear_blockers(connection, allocation):
    from .micro_task import ROUTING_TASKS_SQL, UNCONFIRMED_STOPS_SQL

    workspace_id = allocation['workspace_id']
    # Current bindings cover work that has yet to dispatch. Frozen turn
    # bindings cover the same allocation after a run loses its current slot.
    facts = connection.execute(
        "WITH runs AS (SELECT run_id,state FROM workflow_runs r WHERE r.macro_task_id=? AND r.target_node_id=?"
        " AND (r.workspace_id=? OR EXISTS (SELECT 1 FROM workflow_turns t"
        " WHERE t.run_id=r.run_id AND t.workspace_id=?))),"
        f" routing AS ({ROUTING_TASKS_SQL})"
        " SELECT EXISTS(SELECT 1 FROM runs WHERE state NOT IN ('accepted','cancelled')),"
        " EXISTS(SELECT 1 FROM workspace_reservations WHERE workspace_id=? AND state='held'),"
        " EXISTS(SELECT 1 FROM workflow_continuations JOIN runs USING(run_id)"
        " WHERE workflow_continuations.state IN ('recorded','queued')),"
        " EXISTS(SELECT 1 FROM workflow_routes JOIN runs USING(run_id) WHERE workflow_routes.state='pending'),"
        f" EXISTS({UNCONFIRMED_STOPS_SQL} AND (task.task_id IN (SELECT run_id FROM runs)"
        " OR task.task_id IN (SELECT task_id FROM routing JOIN runs USING(run_id)))),"
        " EXISTS(SELECT 1 FROM macro_task_deletions WHERE target_kind='macro-task' AND target_id=?)",
        (allocation['macro_task_id'], allocation['node_id'], workspace_id, workspace_id,
         workspace_id, allocation['macro_task_id']),
    ).fetchone()
    return [reason for found, reason in zip(facts, (
        'nonterminal-micro-tasks', 'workspace-reservations-held', 'continuations-pending',
        'routing-in-flight', 'stop-unconfirmed', 'macro-task-deleting',
    )) if found]


def _measure_macro_workspaces(store, macro_id, node_id):
    batches = defaultdict(list)
    rows = []
    with store.db.read() as connection:
        if connection.execute('SELECT 1 FROM macro_tasks WHERE macro_task_id=?', (macro_id,)).fetchone() is None:
            raise BoardError('NOT_FOUND', 'Unknown macro task', macroTaskId=macro_id)
        for allocation in _macro_allocations(connection, macro_id, node_id):
            row = _remote_candidate(allocation)
            row['reasons'] = _macro_clear_blockers(connection, allocation)
            row['neverDispatched'] = managed_never_dispatched(connection, allocation)
            rows.append(row)
            if row['neverDispatched']:
                row.update(bytes=0, eligible=not row['reasons'])
            elif not row['nodeLedgerId'] or (allocation['node_ledger_id'] is not None
                    and allocation['ledger_id'] not in (None, allocation['node_ledger_id'])):
                row['reasons'].append('node-ledger-unbound')
            else:
                batches[row['nodeId']].append(row)
    for node, candidates in batches.items():
        for offset in range(0, len(candidates), MAX_FACT_ITEMS):
            batch = candidates[offset:offset + MAX_FACT_ITEMS]
            try:
                if store.node_pool is None:
                    raise BoardError('C4_UNAVAILABLE', 'Execution node networking is unavailable')
                reply = store.node_pool.get(node).call(
                    'inspect_workspaces', allocationIds=[row['workspaceId'] for row in batch])
            except BoardError as error:
                timed_out = (error.code in {'TIMEOUT', 'NODE_TIMEOUT'}
                             or error.details.get('transportTimeout', False))
                for row in batch:
                    row['reasons'].append('measurement-timeout' if timed_out else 'node-offline')
                continue
            except OSError as error:
                for row in batch:
                    row['reasons'].append('measurement-timeout' if isinstance(error, TimeoutError) else 'node-offline')
                continue
            measured = {item['allocationId']: item for item in reply['workspaces']}
            for row in batch:
                item = measured.get(row['workspaceId'])
                if item is None:
                    row['reasons'].append('workspace-unknown')
                    continue
                row.update(remoteState=item['state'], bytes=item['bytes'], fingerprint=item['fingerprint'],
                           measuredAt=item['measuredAt'], missingAtPath=item['missingAtPath'])
                if row['remoteState'] == 'present':
                    if not _measured_fingerprint(row) and row['state'] != 'clearing':
                        row['reasons'].append('measurement-timeout')
                elif row['remoteState'] == 'missing' and row['missingAtPath']:
                    row['bytes'] = 0
                else:
                    row['reasons'].append('workspace-unmounted' if row['remoteState'] == 'unmounted'
                                          else 'workspace-unknown')
                row['eligible'] = not row['reasons']
    return rows


def _measured_fingerprint(row):
    return isinstance(row['fingerprint'], str) and re.fullmatch(SHA256_PATTERN, row['fingerprint']) is not None


def _local_leftovers(store, add):
    if store.local_node is None:
        return set()
    inventory = store.local_node.inbound_workspace_leftovers()
    included = set()
    for item in inventory['workspaces']:
        path = Path(item['path'])
        reasons = [] if item['eligible'] else ['stop-unconfirmed']
        row = add('inbound-workspaces', path, reasons, node_leftover=True, ledgerId=inventory['ledgerId'],
                  boardId=item['boardId'], workspaceId=item['allocationId'], state=item['state'],
                  authorizationEpoch=item['authorizationEpoch'])
        included.add(Path(row['path']))
    for item in inventory['caches']:
        path = Path(item['path'])
        row = add('repository-caches', path, [], node_leftover=True, ledgerId=inventory['ledgerId'],
                  boardId=item['boardId'], cacheId=item['cacheId'])
        included.add(Path(row['path']))
    return included


def _storage_view(rows, categories, *, orphaned=(), workspace_bytes=None):
    summaries = []
    for key in categories:
        members = [row for row in rows if row['category'] == key]
        total_bytes = sum(row['bytes'] or 0 for row in members)
        summaries.append({'id': key, 'bytes': workspace_bytes if key == 'workspaces' else total_bytes,
                          'reclaimableBytes': sum(row['bytes'] or 0 for row in members if row['eligible']),
                          'count': len(members), 'eligibleCount': sum(row['eligible'] for row in members),
                          'reasons': sorted({reason for row in members for reason in row['reasons']})})
    return {'createdAt': utc_now(), 'categories': summaries, 'candidates': rows, 'orphanProcesses': list(orphaned)}


def inspect(store) -> dict:
    from ... import workspace
    from ..routing import snapshot_files
    from .macro_tasks import RUN_GROUPS_SQL
    from .micro_task import ROUTING_TASKS_SQL
    from .workspace_bindings import MANIFEST_OWNERS_CTE, RUN_BINDINGS_CTE, effective_manifest
    from .workflow import repository_candidates
    state = store.directory.resolve()
    rows = []
    orphaned, commands, known = process_inventory(state)
    reported: set[psutil.Process] = set()
    now = time.time()
    def add(category, path, reasons, *, node_leftover=False, exclude=frozenset(), **metadata):
        if node_leftover:
            try:
                present = private_dirs.directory_chain(path)
            except BoardError:
                present = False
                reasons = [*reasons, 'linked-path']
            if not present:
                reasons = [*reasons, 'workspace-unavailable']
        else:
            present = native_path(path).exists() or private_dirs.linked(path)
            if not present:
                return
        if present:
            size, fingerprint, safe, stable = tree_info(path, exclude=exclude) if exclude else tree_info(path)
            if not safe:
                reasons = [*reasons, 'linked-path']
            if not stable:
                reasons = [*reasons, 'changing']
        else:
            size, fingerprint = 0, None
        row = {'id': hashlib.sha256(str(path).encode()).hexdigest()[:24], 'category': category,
               'path': str(path), 'bytes': size, 'eligible': not reasons, 'reasons': sorted(set(reasons)),
               'fingerprint': fingerprint, **metadata}
        rows.append(row)
        return row
    # Snapshot board facts first. Filesystem walks and Git inspection must never
    # hold an authoritative database transaction open.
    repository_check = object()
    workspace_inputs = []
    unproven_workspaces = []
    with store.db.read() as connection:
        rows.extend(_remote_candidate(row) for row in _macro_allocations(connection))
        snapshot_root = private_dirs.snapshot_root(state, "routing")
        retained_rounds = (snapshot_files.retained_rounds(connection, state)
                           if native_path(snapshot_root).is_dir() and not private_dirs.linked(snapshot_root) else set())
        session_records = {
            private_dirs.session_record_path(state, row['session_group_id'], row['attempt_id']): row
            for row in connection.execute(
                f'WITH groups AS MATERIALIZED ({RUN_GROUPS_SQL})'
                ' SELECT a.attempt_id,a.task_id,a.session_group_id,g.group_id FROM attempts a'
                f' LEFT JOIN ({ROUTING_TASKS_SQL}) route ON route.task_id=a.task_id'
                ' LEFT JOIN groups g ON g.run_id=COALESCE(route.run_id,a.task_id)'
                ' WHERE a.session_group_id IS NOT NULL')
        }
        for run in connection.execute('SELECT * FROM workflow_runs'):
            try:
                manifest = effective_manifest(state, connection, run)
            except BoardError as error:
                if error.code not in ('WORKSPACE_MANIFEST_CHANGED', 'INVALID_WORKSPACE'):
                    raise
                owner = connection.execute(
                    f'WITH manifest_owners AS ({MANIFEST_OWNERS_CTE}),'
                    f' run_bindings AS ({RUN_BINDINGS_CTE})'
                    ' SELECT o.workspace_kind,o.checkout_root,b.workspace_id'
                    ' FROM run_bindings b JOIN manifest_owners o'
                    ' ON o.workspace_id=b.workspace_id AND o.manifest_sha256=b.manifest_sha256'
                    ' WHERE b.run_id=?', (run['run_id'],)).fetchone()
                if owner is None:
                    raise
                unproven_workspaces.append((run['run_id'], dict(owner), error.code))
                continue
            retained = store.workflow._allocation_provenance(connection, run)
            reasons = None
            # An existing checkout is borrowed unless retained provenance ties
            # this run to a managed worktree at the same checkout root.
            managed_workspace = (manifest['kind'] == 'worktree' or any(
                item['kind'] == 'worktree' and item['checkoutRoot'] == manifest['checkoutRoot']
                for item in retained))
            if managed_workspace and run['state'] in ('accepted', 'cancelled'):
                plan = connection.execute(
                    "SELECT state FROM workspace_cleanup_plans WHERE run_id=? AND path=?"
                    " ORDER BY rowid DESC LIMIT 1", (run['run_id'], manifest['checkoutRoot'])).fetchone()
                if plan is None or plan['state'] != 'applied':
                    reasons = repository_check
            elif managed_workspace:
                task = connection.execute('SELECT * FROM tasks WHERE task_id=?', (run['run_id'],)).fetchone()
                reasons, _, _ = store.workflow._cleanup_reasons(connection, run, task, manifest)
            workspace_inputs.append((run['run_id'], manifest, retained, reasons))
    checked_inputs = []
    for run_id, manifest, retained, reasons in workspace_inputs:
        if reasons is repository_check:
            physical = next((item for item in (manifest, *retained)
                             if item['kind'] == 'worktree' and item['checkoutRoot'] == manifest['checkoutRoot']), manifest)
            try:
                repository = workspace.locate_repository(
                    physical, candidates=lambda: repository_candidates(store.db, physical), repair=False)
                reasons = ['repository-not-found'] if repository is None else None
            except BoardError as error:
                reasons = [error.code]
        checked_inputs.append((run_id, manifest, retained, reasons))
    workspace_inputs = checked_inputs
    from . import reclamation
    native = reclamation.native_roots(store)
    native_tasks = reclamation.native_task_ids(store) if native else {}
    with store.db.read() as connection:
        for path in native:
            task_id = native_tasks.get(path.name)
            owner = reclamation.native_owner(connection, task_id) if task_id is not None else None
            reasons = reclamation.native_reasons(store, connection, owner, datetime.fromisoformat(store.now()))
            if reasons or private_dirs.linked(path):
                add('harnesses', path, reasons, runId=reclamation.native_owner_run_id(owner),
                    adapter=path.parent.parent.name)
    harnesses = state / 'harnesses'
    sessions = state / 'sessions'
    def session_directories(directory):
        if private_dirs.linked(directory) or (
                native_path(directory).exists() and not native_path(directory).is_dir()):
            add('session-records', directory, ['owner-unproven'])
            return []
        try:
            return sorted(directory / entry.name for entry in native_path(directory).iterdir())
        except FileNotFoundError:
            return []

    for category in session_directories(sessions):
        if category.name not in ('macro-tasks', 'micro-tasks'):
            add('session-records', category, ['owner-unproven'])
            continue
        for group in session_directories(category):
            for path in session_directories(group):
                owner = session_records.get(path)
                if owner is None or private_dirs.linked(path) or not native_path(path).is_file():
                    add('session-records', path, ['owner-unproven'])
                else:
                    add('session-records', path, ['macro-task-deletion'],
                        groupId=owner['group_id'], sessionGroupId=owner['session_group_id'],
                        taskId=owner['task_id'], attemptId=owner['attempt_id'])
    seen = set()
    # Board knowledge is independent of whether physical ownership is proved.
    # Rejected/borrowed allocations must not fall through to the orphan path.
    recognized = set()
    for run_id, owner, code in unproven_workspaces:
        path = Path(os.path.normpath(owner['checkout_root']))
        recognized.add(path)
        if owner['workspace_kind'] == 'worktree' and workspace._workspace_identifier(owner['workspace_id']):
            recognized.add(state / 'workspaces' / owner['workspace_id'] / 'checkout')
            if workspace._path_present(path):
                add('workspaces', path, [code], runId=run_id)
    for _, manifest, retained, _ in workspace_inputs:
        for recorded in (manifest, *retained):
            root = recorded.get('checkoutRoot')
            if isinstance(root, str):
                recognized.add(Path(os.path.normpath(root)))
            identifier = recorded.get('workspaceId')
            if recorded.get('kind') == 'worktree' and workspace._workspace_identifier(identifier):
                recognized.add(state / 'workspaces' / identifier / 'checkout')
    for run_id, manifest, retained, reasons in workspace_inputs:
        if reasons is None:
            continue  # Terminal allocations belong to the service's reclamation loop.
        try:
            allocation = workspace.resolve_allocation(state, manifest, retained)
            if allocation is None:
                continue
            path = Path(allocation['path'])
            if path in seen:
                continue
            seen.add(path)
            if not workspace._path_present(path):
                add('workspaces', path.parent, [*reasons, 'checkout-missing'], runId=run_id)
            else:
                add('workspaces', path, reasons, runId=run_id)
        except BoardError:
            continue
    workspace_root = state / 'workspaces'
    if workspace_root.is_dir():
        directories = [directory for directory in sorted(workspace_root.iterdir())
                       if directory / 'checkout' not in seen and directory / 'checkout' not in recognized]
        for item in reclamation.allocation_inventory(store, directories):
            add('workspaces', item['path'], item['reasons'], orphan=True, runId=None)
    runtimes = runtime_root().absolute()
    from ...home import default_state_dir
    foreign_default_root = (runtimes.resolve() == Path(DEFAULT_RUNTIME_ROOT).resolve()
                            and state != default_state_dir().resolve())
    try:
        keep = json.loads(private_files.read_text(state / 'runtime-retention.json'))
        retained_ids = {keep['current'], keep['previous']}
    except (OSError, KeyError, ValueError, BoardError):
        retained_ids = None
    if private_dirs.linked(runtimes):
        add('runtimes', runtimes, ['linked-path'])
    elif runtimes.exists() and not runtimes.is_dir():
        add('runtimes', runtimes, ['runtime-format-unsupported'])
    elif runtimes.exists():
        for path in sorted(runtimes.iterdir()):
            if path.name == INSTALL_LOCK:
                continue  # Root-lifetime coordination file, never a reclamation candidate.
            if private_dirs.linked(path):
                add('runtimes', path, ['linked-path'])
                continue
            try:
                path_stat = path.lstat()
            except OSError:
                add('runtimes', path, ['runtime-identity-unproven'])
                continue
            build = _BUILD_DIRECTORY.fullmatch(path.name)
            incomplete = (stat.S_ISDIR(path_stat.st_mode) and
                          re.fullmatch(_RUNTIME_ID, path.name) is not None and
                          not (path / 'READY.json').exists() and not (path / 'READY.json').is_symlink())
            leftover = (stat.S_ISDIR(path_stat.st_mode) and
                        (build is not None or path.name.startswith('.build-') or incomplete))
            if leftover:
                identity = build[1] if build else path.name
                reasons = (['retention-history-unproven'] if retained_ids is None else
                           ['retained-runtime'] if identity in retained_ids else [])
                if foreign_default_root:
                    reasons.append('runtime-owned-by-default-state')
                if _runtime_leftover_recent(path, now):
                    reasons.append('retention-grace')
                reasons.extend(_runtime_lock_reasons(path))
                if stat.S_ISDIR(path_stat.st_mode) and not reasons:
                    reasons.extend(runtime_usage(path, commands, known, reported=reported))
                add('runtimes', path, reasons)
                continue
            if not stat.S_ISDIR(path_stat.st_mode):
                add('runtimes', path, ['runtime-format-unsupported'])
                continue
            ready = path / 'READY.json'
            if private_dirs.linked(ready):
                add('runtimes', path, ['runtime-format-unsupported'])
                continue
            try:
                ready_stat = ready.lstat()
            except OSError:
                add('runtimes', path, ['runtime-identity-unproven'])
                continue
            if not stat.S_ISREG(ready_stat.st_mode):
                add('runtimes', path, ['runtime-format-unsupported'])
                continue
            reasons = (['retention-history-unproven'] if retained_ids is None else
                       ['retained-runtime'] if path.name in retained_ids else [])
            if foreign_default_root:
                reasons.append('runtime-owned-by-default-state')
            try:
                current_ready = is_ready(path)
            except (BoardError, OSError, ValueError, TypeError, UnicodeError):
                current_ready = False
            if not current_ready:
                reasons.append('runtime-identity-unproven')
            if not reasons:
                reasons.extend(runtime_usage(path, commands, known, reported=reported))
                reasons.extend(_runtime_lock_reasons(path))
            add('runtimes', path, reasons)
    for path, reasons in snapshot_files.inventory(state):
        add('routing', path, [*reasons, 'routing-snapshot-in-use'] if path in retained_rounds else reasons)
    add('backup', state / 'backups', ['current-backup'])
    local_leftovers = _local_leftovers(store, add)
    for path in sorted(state.iterdir()):
        if path.name in {'workspaces','harnesses','sessions','backups','archives','routing'} or path == runtimes:
            continue
        add('durable', path, ['durable-record'], exclude=local_leftovers)
    if harnesses.exists():
        for path in sorted(harnesses.iterdir()):
            if path.name not in private_dirs.ADAPTERS:
                add('durable', path, ['durable-record'])
                continue
    return _storage_view(
        rows, ('harnesses', 'session-records', 'workspaces', 'runtimes', 'routing', 'backup',
               'durable', 'remote-workspaces', 'inbound-workspaces', 'repository-caches'),
        orphaned=orphaned, workspace_bytes=tree_info(state / 'workspaces')[0],
    )


def _read_storage_json(path: Path, *, missing_ok: bool = False) -> dict | None:
    try:
        fd = private_dirs.open_regular_fd(path, os.O_RDONLY)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise
    except BoardError as error:
        raise BoardError('STORAGE_UNSAFE', 'Storage record is unsafe', path=str(path)) from error
    with os.fdopen(fd, 'r', encoding='utf-8') as stream:
        try:
            value = json.load(stream)
        except ValueError as error:
            raise BoardError('STORAGE_UNSAFE', 'Storage record is invalid JSON', path=str(path)) from error
    if not isinstance(value, dict):
        raise BoardError('STORAGE_UNSAFE', 'Storage record must be an object', path=str(path))
    return value


def _atomic_storage_json(path: Path, value: dict) -> None:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
    try:
        private_files.publish_bytes(path, raw)
    except BoardError as error:
        raise BoardError('STORAGE_UNSAFE', 'Storage record is unsafe', path=str(path)) from error


def _validate_pending(result: dict, planned: dict, state: Path) -> None:
    pending = result.get('pending')
    if pending is None:
        return
    if result.get('complete') or not isinstance(pending, dict):
        raise BoardError('STORAGE_UNSAFE', 'Storage recovery journal is invalid')
    candidates = planned['candidates']
    matches = [row for row in candidates if isinstance(row, dict) and row.get('id') == pending.get('id')]
    if len(matches) != 1:
        raise BoardError('STORAGE_UNSAFE', 'Pending removal is absent from its original plan')
    candidate = matches[0]
    category = candidate.get('category')
    if (candidate.get('eligible') is not True or category not in {'runtimes', 'routing'} or
            any(pending.get(key) != candidate.get(key) for key in ('id', 'path', 'fingerprint', 'bytes')) or
            not isinstance(pending.get('path'), str) or not is_absolute_path(pending['path']) or
            pending['id'] != hashlib.sha256(pending['path'].encode()).hexdigest()[:24]):
        raise BoardError('STORAGE_UNSAFE', 'Pending removal does not match its eligible plan candidate')
    original = Path(pending['path'])
    if '..' in original.parts:
        raise BoardError('STORAGE_UNSAFE', 'Pending removal path is not a live candidate')
    if category == 'routing':
        root = private_dirs.snapshot_root(state.resolve(), 'routing')
        allowed = (original.parent.parent == root and re.fullmatch(r'[0-9a-f]{64}', original.parent.name)
                   and re.fullmatch(r'[1-9][0-9]*', original.name))
    else:
        allowed = original.parent == runtime_root().absolute()
    tomb = original.with_name('.reclaim-' + planned['planId'] + '-' + original.name)
    if (not allowed or pending.get('tomb') != str(tomb) or
            type(pending.get('device')) is not int or type(pending.get('inode')) is not int):
        raise BoardError('STORAGE_UNSAFE', 'Pending removal path is outside its fixed storage boundary')


@contextmanager
def locked(store: BoardStore | Path, *, blocking: bool = False):
    path = (store if isinstance(store, Path) else store.directory) / 'storage'
    try:
        path = private_dirs.ensure_private_dir(path)
    except BoardError as error:
        raise BoardError('STORAGE_UNSAFE', 'Storage plan root must be a directory', path=str(path)) from error
    lock_path = path / '.lock'
    try:
        fd = private_dirs.open_lock_fd(lock_path, blocking=blocking)
    except BoardError as error:
        raise BoardError('STORAGE_UNSAFE', 'Storage lock is unsafe', path=str(lock_path)) from error
    except BlockingIOError as error:
        if blocking:
            raise
        raise BoardError('STORAGE_BUSY', 'A storage operation is already running') from error
    try:
        yield path
    finally:
        os.close(fd)


def plan(store, params: dict) -> dict:
    macro_id = params.get('macroTaskId')
    if macro_id is not None:
        rows = _measure_macro_workspaces(store, macro_id, params.get('nodeId'))
        result = _storage_view(rows, ('remote-workspaces',))
        result['macroTaskId'] = macro_id
    with locked(store) as directory:
        if macro_id is None:
            result = inspect(store)
        result.update(planId='stg-' + uuid.uuid4().hex,
                      expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat())
        _atomic_storage_json(directory / (result['planId'] + '.json'), result)
        return result


@contextmanager
def _routing_removal(store, original):
    from ..routing import snapshot_files

    with store.db.write() as connection:
        if (private_dirs.linked(original.parent.parent) or private_dirs.linked(original.parent)
                or original in snapshot_files.retained_rounds(connection, store.directory.resolve())):
            raise BoardError('STORAGE_CHANGED', 'Routing snapshot ownership changed')
        yield


def _journal_removal(result, receipt, original, candidate):
    tomb = original.with_name('.reclaim-' + result['planId'] + '-' + original.name)
    identity = native_path(original).lstat()
    result['pending'] = {'id': candidate['id'], 'path': str(original), 'tomb': str(tomb),
                         'bytes': candidate['bytes'], 'fingerprint': candidate['fingerprint'],
                         'device': identity.st_dev, 'inode': identity.st_ino}
    _save_receipt(receipt, result)
    _finish_pending(result, receipt)

@contextmanager
def _storage_operation_lock(path):
    try:
        fd = private_dirs.open_lock_fd(path, blocking=False)
    except BlockingIOError as error:
        raise BoardError('STORAGE_BUSY', 'This storage operation is already running') from error
    except BoardError as error:
        raise BoardError('STORAGE_UNSAFE', 'Storage operation lock is unsafe') from error
    try:
        yield
    finally:
        os.close(fd)


def apply(store, params: dict) -> dict:
    plan_id = params['planId']
    command = params['commandId']
    key = hashlib.sha256(command.encode()).hexdigest()
    # The command lock follows its receipt across off-lock RPC. The global
    # storage lock still serializes the existing local filesystem operations.
    with ExitStack() as command_lock:
        with locked(store) as directory:
            command_lock.enter_context(_storage_operation_lock(directory / ('command-' + key + '.lock')))
            receipt = directory / ('receipt-' + key + '.json')
            planned, result = _load_apply(plan_id, directory, receipt, store.directory)
            if result['complete']:
                return result
            if 'macroTaskId' not in planned:
                return _apply_local(store, planned, result, receipt)
        return _apply_remote(store, planned, result, receipt)


def _load_apply(plan_id, directory, receipt, state):
    saved = _read_storage_json(receipt, missing_ok=True)
    if saved is not None and saved.get('planId') != plan_id:
        raise BoardError('CONFLICT', 'This commandId belongs to another storage plan')
    try:
        planned = _read_storage_json(directory / (plan_id + '.json'))
    except OSError:
        raise BoardError('NOT_FOUND', 'Storage plan is unavailable') from None
    if planned.get('planId') != plan_id or not isinstance(planned.get('candidates'), list):
        raise BoardError('STORAGE_UNSAFE', 'Storage plan identity is invalid')
    if saved is not None:
        _validate_pending(saved, planned, state)
        return planned, saved
    if datetime.fromisoformat(planned['expiresAt']).timestamp() < time.time():
        raise BoardError('PLAN_EXPIRED', 'Storage plan expired; inspect again')
    return planned, {'planId': plan_id, 'removedBytes': 0, 'removed': [], 'skipped': [], 'complete': False}


def _remove_local_leftover(store, row):
    node = store.local_node
    if row['category'] == 'inbound-workspaces':
        reply = node.cleanup_inbound_workspace(row['boardId'], row['workspaceId'], row['ledgerId'],
                                               row['authorizationEpoch'])
        cleaned = reply['accepted'] and reply['cleaned']
    else:
        cleaned = node.cleanup_old_cache(row['boardId'], row['cacheId'], row['ledgerId'])
    if not cleaned:
        raise BoardError('STORAGE_CHANGED', 'Local node did not confirm cleanup; inspect again')


def _apply_local(store, planned, result, receipt):
    plan_id = planned['planId']
    if result.get('pending'):
        pending = result['pending']
        original, tomb = Path(pending['path']), Path(pending['tomb'])
        category = next(row['category'] for row in planned['candidates'] if row['id'] == pending['id'])
        if category == 'routing':
            with _routing_removal(store, original):
                _finish_pending(result, receipt)
        else:
            with _runtime_removal_locks(original, create=True):
                remaining = original if original.exists() else tomb
                if remaining.is_dir():
                    _, commands, known = process_inventory(store.directory.resolve())
                    if runtime_usage(remaining, commands, known):
                        raise BoardError('STORAGE_CHANGED', 'Runtime usage changed')
                _finish_pending(result, receipt)
    # The plan proved Git state before confirmation. The removal paths prove
    # it again under their own deletion fences, after this board inventory.
    current = {row['id']: row for row in inspect(store)['candidates']}
    done = {row['id'] for row in result['removed'] + result['skipped']}
    for candidate in planned['candidates']:
        if candidate['id'] in done:
            continue
        if not candidate['eligible']:
            if candidate['category'] in {'runtimes', 'inbound-workspaces', 'repository-caches'}:
                result['skipped'].append({'id': candidate['id'], 'path': candidate['path'],
                                          'reasons': candidate['reasons']})
                _save_receipt(receipt, result)
            continue
        fresh = current.get(candidate['id'])
        try:
            if (fresh is None or not fresh['eligible'] or
                    any(fresh.get(key) != candidate.get(key) for key in (
                        'category', 'path', 'fingerprint', 'ledgerId', 'authorizationEpoch', 'boardId',
                        'workspaceId', 'cacheId'))):
                reasons = fresh['reasons'] if fresh and not fresh['eligible'] else ['candidate-changed']
                result['skipped'].append({'id': candidate['id'], 'path': candidate['path'], 'reasons': reasons})
                continue
            if candidate['category'] == 'runtimes':
                # Recheck immediately before atomic removal from the live name.
                original = Path(fresh['path'])
                with ExitStack() as removal:
                    removal.enter_context(_runtime_removal_locks(original, create=True))
                    if original.is_dir():
                        _, commands, known = process_inventory(store.directory.resolve())
                        if runtime_usage(original, commands, known):
                            raise BoardError('STORAGE_CHANGED', 'Runtime usage changed')
                    if tree_info(original)[1:] != (fresh['fingerprint'], True, True):
                        raise BoardError('STORAGE_CHANGED', 'Candidate changed')
                    _journal_removal(result, receipt, original, fresh)
                continue
            elif candidate['category'] == 'routing':
                original = Path(fresh['path'])
                with _routing_removal(store, original):
                    if tree_info(original)[1:] != (fresh['fingerprint'], True, True):
                        raise BoardError('STORAGE_CHANGED', 'Routing snapshot changed')
                    _journal_removal(result, receipt, original, fresh)
                continue
            elif candidate['category'] in {'inbound-workspaces', 'repository-caches'}:
                _remove_local_leftover(store, fresh)
                result['removed'].append({key: fresh[key] for key in ('id', 'path', 'bytes')})
                result['removedBytes'] += fresh['bytes']
            else:
                raise BoardError('STORAGE_PROTECTED', 'Durable storage cannot be reclaimed')
        except (BoardError, OSError) as error:
            if result.get('pending'):
                raise BoardError('STORAGE_INCOMPLETE', 'Removal is incomplete; retry the same commandId and planId', planId=plan_id) from error
            if isinstance(error, BoardError):
                reasons = (error.details.get('reasons') or [error.code]) if error.code == 'NOT_READY' else [error.code]
            else:
                reasons = ['filesystem-error']
            result['skipped'].append({'id': candidate['id'], 'path': candidate['path'], 'reasons': reasons})
        _save_receipt(receipt, result)
    result['complete'] = True
    _save_receipt(receipt, result)
    return result


def _prepare_remote_clear(store, planned, candidate, result, receipt):
    identifier = candidate['workspaceId']
    with store.db.write() as connection:
        allocation = connection.execute(
            "SELECT w.*,n.ledger_id FROM remote_managed_workspaces w JOIN execution_nodes n USING(node_id)"
            " WHERE w.workspace_id=? AND w.macro_task_id=? AND w.node_id=?",
            (identifier, planned['macroTaskId'], candidate['nodeId']),
        ).fetchone()
        pending = result.get('remotePending')
        if allocation is None or allocation['state'] == 'cleaned':
            return ['candidate-changed']
        if allocation['state'] == 'clearing' and candidate['state'] != 'clearing' and pending is None:
            return ['workspace-clearing']
        never_dispatched = managed_never_dispatched(connection, allocation)
        ledger_id = allocation['node_ledger_id'] or allocation['ledger_id']
        if (never_dispatched != candidate['neverDispatched'] or (not never_dispatched and
                (not ledger_id or ledger_id != candidate['nodeLedgerId']))):
            return ['candidate-changed']
        reasons = _macro_clear_blockers(connection, allocation)
        if reasons:
            return reasons
        if pending is None:
            # Bind the command to its original candidate before committing the
            # board fence. A crash before commit revalidates everything on replay.
            result['remotePending'] = {'id': identifier, 'confirmed': False,
                                       'fromActive': allocation['state'] == 'active'}
            _save_receipt(receipt, result)
        connection.execute("UPDATE remote_managed_workspaces SET state='clearing',node_ledger_id=?"
                           " WHERE workspace_id=? AND state='active'", (ledger_id, identifier))
    return []


def _remote_clear_changed(store, candidate, fingerprint):
    node = store.node_pool.get(candidate['nodeId'])
    reply = node.call('inspect_workspaces', allocationIds=[candidate['workspaceId']])
    for item in reply['workspaces']:
        if item['allocationId'] != candidate['workspaceId']:
            continue
        if candidate['missingAtPath']:
            return item['state'] != 'missing'
        return ((item['state'] == 'present' and item['fingerprint'] is not None and item['fingerprint'] != fingerprint)
                or (item['state'] == 'missing' and item['missingAtPath']))
    return False


def _restore_remote_active(store, planned, candidate):
    with store.db.write() as connection:
        connection.execute(
            "UPDATE remote_managed_workspaces SET state='active'"
            " WHERE workspace_id=? AND state='clearing' AND NOT EXISTS ("
            "SELECT 1 FROM macro_task_deletions WHERE target_kind='macro-task' AND target_id=?)",
            (candidate['workspaceId'], planned['macroTaskId']),
        )


def _clear_remote(store, planned, candidate, result, receipt):
    pending = result.get('remotePending')
    if not (pending and pending['confirmed']):
        reasons = _prepare_remote_clear(store, planned, candidate, result, receipt)
        if reasons:
            return reasons
        if not candidate['neverDispatched']:
            fingerprint = candidate['fingerprint']
            if candidate['remoteState'] == 'present' and not _measured_fingerprint(candidate):
                # Present without a digest can also mean measurement timed out.
                # Permit this recovery only if the Node's own durable fence
                # already passed fingerprint validation on an earlier call.
                fingerprint = '0' * 64
            try:
                try:
                    # The Node checks this only while its allocation is active.
                    # Keeping it on replay also protects a request lost before
                    # the Node received it.
                    cleanup_node_workspace(store, candidate['nodeId'], candidate['workspaceId'],
                                           ledger_id=candidate['nodeLedgerId'], fingerprint=fingerprint,
                                           expect_missing=candidate['missingAtPath'])
                except BoardError as error:
                    from_active = result['remotePending']['fromActive']
                    if error.code == 'WORKSPACE_BUSY' and from_active:
                        # The node issues this refusal only after rolling back its
                        # own fence, before any part of the directory was deleted.
                        _restore_remote_active(store, planned, candidate)
                        return [error.code]
                    if (error.code == 'NODE_WORKSPACE_CLEANUP_PENDING' and not error.details['accepted']
                            and (fingerprint or candidate['missingAtPath'])
                            and _remote_clear_changed(store, candidate, fingerprint)):
                        if from_active:
                            _restore_remote_active(store, planned, candidate)
                        return ['workspace-changed-replan']
                    raise
            except (BoardError, OSError) as error:
                if isinstance(error, BoardError) and error.code not in NODE_CLEANUP_RETRYABLE:
                    return [error.code]
                raise BoardError('STORAGE_INCOMPLETE', 'Workspace cleanup is incomplete; retry the same commandId and planId',
                                 planId=planned['planId'], workspaceId=candidate['workspaceId']) from error
        result['remotePending']['confirmed'] = True
        _save_receipt(receipt, result)
    with store.db.write() as connection:
        mark_workspace_cleaned(connection, candidate['workspaceId'], store.now())
    return []


def _apply_remote(store, planned, result, receipt):
    if result.get('pending'):
        raise BoardError('STORAGE_UNSAFE', 'Remote storage plan cannot remove a local path')
    pending = result.get('remotePending')
    candidates = planned['candidates']
    if pending is not None:
        if (not isinstance(pending, dict) or type(pending.get('confirmed')) is not bool
                or type(pending.get('fromActive')) is not bool
                or sum(row['id'] == pending.get('id') and row['eligible'] for row in candidates) != 1):
            raise BoardError('STORAGE_UNSAFE', 'Remote recovery does not match its eligible plan candidate')
        candidates = sorted(candidates, key=lambda row: row['id'] != pending['id'])
    done = {row['id'] for row in result['removed'] + result['skipped']}
    for candidate in candidates:
        if (candidate['category'] != 'remote-workspaces' or candidate['id'] != candidate['workspaceId']
                or candidate['macroTaskId'] != planned['macroTaskId']):
            raise BoardError('STORAGE_UNSAFE', 'Candidate is outside the selected macro task')
        if candidate['id'] in done:
            continue
        identity = {key: candidate[key] for key in ('id', 'workspaceId', 'nodeId', 'macroTaskId')}
        reasons = candidate['reasons']
        if candidate['eligible']:
            key = hashlib.sha256(candidate['workspaceId'].encode()).hexdigest()
            with _storage_operation_lock(receipt.parent / ('workspace-' + key + '.lock')):
                reasons = _clear_remote(store, planned, candidate, result, receipt)
        if reasons:
            result['skipped'].append(identity | {'reasons': reasons})
        else:
            size = 0 if candidate['missingAtPath'] else candidate['bytes'] or 0
            result['removed'].append(identity | {'bytes': size, 'missingAtPath': candidate['missingAtPath']})
            result['removedBytes'] += size
        result.pop('remotePending', None)
        _save_receipt(receipt, result)
    result['complete'] = True
    _save_receipt(receipt, result)
    return result


def _finish_pending(result: dict, receipt: Path) -> None:
    """Resume only a previously journaled exact tomb; never count it as skipped."""
    pending = result['pending']
    original, tomb = Path(pending['path']), Path(pending['tomb'])
    original_exists = native_path(original).exists()
    tomb_exists = native_path(tomb).exists()
    if original_exists:
        identity = native_path(original).lstat()
        if (tomb_exists or
                (identity.st_dev != pending['device'] or identity.st_ino != pending['inode']) or
                tree_info(original)[1:] != (pending['fingerprint'], True, True)):
            raise BoardError('STORAGE_CHANGED', 'Pending removal no longer matches its candidate')
        os.rename(native_path(original), native_path(tomb))
        private_files.sync_directory(original.parent)
        tomb_exists = True
    if tomb_exists:
        identity = native_path(tomb).lstat()
        if identity.st_dev != pending['device'] or identity.st_ino != pending['inode']:
            raise BoardError('STORAGE_CHANGED', 'Pending tomb no longer matches its candidate')
        if native_path(tomb).is_dir():
            private_dirs.remove_tree(tomb)
        else:
            native_path(tomb).unlink()
        private_files.sync_directory(tomb.parent)
    result['removed'].append({k:pending[k] for k in ('id','path','bytes')})
    result['removedBytes'] += pending['bytes']
    del result['pending']
    _save_receipt(receipt, result)


def prune_old_runtimes(store) -> dict:
    """Upgrade-authorized retention; other storage categories remain untouched."""
    planned = plan(store, {})
    for candidate in planned['candidates']:
        if candidate['category'] != 'runtimes':
            candidate['eligible'] = False
    _atomic_storage_json(store.directory / 'storage' / (planned['planId'] + '.json'), planned)
    return apply(store, {'planId':planned['planId'], 'commandId':'upgrade-' + planned['planId'], 'confirm':True})


def _save_receipt(path: Path, result: dict) -> None:
    _atomic_storage_json(path, result)
