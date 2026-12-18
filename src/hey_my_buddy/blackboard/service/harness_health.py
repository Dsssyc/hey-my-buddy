"""Service-owned, generation-fenced harness health; discovery never holds SQLite."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from collections import ChainMap
import json
import os
from pathlib import Path
import threading

from c_two.error import CCBaseError

from ...paths import is_absolute_path
from ...json_codec import canonical_json
from ..store.db import local_node_id, utc_now
from ...errors import BoardError, CodexProtocolError
from ...protocol.billing import UNKNOWN, fact
from ...protocol.node_control import remote_discovery_view
from ...protocol.reasons import reason as make_reason
from ...protocol.harness_names import HARNESS_NAMES as HARNESSES

SCAN_SECONDS = 180
READY_SECONDS = 3600
MAX_PATH_HINTS = 64


def _not_checked():
    return make_reason('harness.not-checked', operation='probe')


def _later(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _snapshot(name, manual, environment=None):
    from ...harness_locations import candidate_snapshot
    return candidate_snapshot(name, manual_path=manual, environment=environment)


def _discover(name, manual, environment=None, *, state_dir: Path):
    from ...buddy.harnesses.discovery import discover
    return discover(name, state_dir=state_dir, manual_path=manual, environment=environment)


def _name(name):
    if name not in HARNESSES:
        raise BoardError('UNSUPPORTED_HARNESS', 'Expected dsh, zcode, codex or claude')
    return name


def read_health(connection, harness, *, node_id=None):
    local = local_node_id(connection)
    node_id = local if node_id is None else node_id
    from ...protocol.capabilities import PERMISSION_LEVELS, PERMISSIONS_VERIFIED_VERSIONS
    from ..catalog.accounts import view as account_view
    permissions = dict(PERMISSION_LEVELS[harness])
    account = account_view(connection, harness, node_id=node_id)
    row = connection.execute('SELECT * FROM harness_health WHERE node_id=? AND harness=?', (node_id, harness)).fetchone()
    manual = {'manualPath': row['manual_path'] if row is not None else None} if node_id == local else {}
    if row is None:
        record = {'harness': harness, 'nodeId': node_id, 'status': 'unknown', 'revision': 0,
                  'reason': _not_checked(), **manual}
        return {**record, 'providers': [], 'account': account, 'permissions': permissions,
                'permissionsVerifiedVersion': PERMISSIONS_VERIFIED_VERSIONS[harness]}
    from ..routing.cooling import providers
    record = json.loads(row['record_json'])
    if node_id != local:
        record = remote_discovery_view(record)
    billing = record.get('billingByProvider') or {}
    if harness == "dsh":
        from ...protocol.billing import dsh_provider
        catalog = connection.execute("SELECT updated_at FROM catalog_current WHERE node_id=? AND harness='dsh' AND status='complete'", (node_id,)).fetchone()
        if catalog:
            billing = {entry["provider"]: dsh_provider(entry["provider"], catalog["updated_at"])
                       for entry in connection.execute("SELECT DISTINCT provider FROM model_services WHERE node_id=? AND harness='dsh' "
                                                       "AND pending_since IS NULL AND confirmed_absent_at IS NULL", (node_id,))}
    status = row['status']
    record = {**record, "billingByProvider": billing, "providers": providers(connection, harness, node_id=node_id), 'harness': harness,
            'status': status, 'account': account, 'revision': row['revision'], 'nodeId': node_id, **manual,
            'checkedAt': row['checked_at'], 'expiresAt': row['expires_at'], 'scanAfter': row['scan_after']}
    return {**record, 'permissions': permissions,
            'permissionsVerifiedVersion': PERMISSIONS_VERIFIED_VERSIONS[harness]}


def for_provider(connection, harness: str, provider: str, *, node_id=None) -> dict:
    """Only native metadata for this exact buddy may establish a label."""
    health = read_health(connection, harness, node_id=node_id)
    row = health.get("billingByProvider") or {}
    if isinstance(row, dict) and isinstance(row.get(provider), dict):
        return row[provider]
    return fact(UNKNOWN, "unverified", health.get("checkedAt") or "")


class HarnessHealth:
    def __init__(self, board, *, catalog_refresh=None, node=None, nodes=None):
        self.board = board
        self.node = node
        self.nodes = nodes
        self.catalog_refresh = catalog_refresh
        self._locks = {}
        self._lock_index = threading.Lock()
        self._pending = threading.Lock()
        self._closed = False
        self._thread = None
        self._path_hints = ()
        self._path_hint_lock = threading.Lock()

    def add_path_hint(self, path):
        """PATH is an ephemeral low-priority hint, never a stored environment."""
        if not isinstance(path, str) or len(path) > 32768:
            return
        from ...harness_locations import has_candidate
        parts = dict.fromkeys(part for part in path.split(os.pathsep) if part and is_absolute_path(part))
        with self._path_hint_lock:
            hints = list(self._path_hints)
            for part in parts:
                if len(hints) == MAX_PATH_HINTS:
                    break
                if part not in hints and has_candidate(Path(part)):
                    hints.append(part)
            self._path_hints = tuple(hints)

    def environment(self):
        if not self._path_hints:
            return os.environ
        path = os.pathsep.join([*self._path_hints, os.environ.get('PATH', '')])
        return ChainMap({'PATH': path}, os.environ)

    def _node_ids(self, node_id):
        with self.board.db.read() as db:
            local = local_node_id(db)
        return local, local if node_id is None else node_id

    def for_node(self, node_id):
        return self.all(node_id=node_id)

    def all_nodes(self):
        ids = self.nodes.active_ids() if self.nodes is not None else (self._node_ids(None)[0],)
        return {node_id: self.for_node(node_id) for node_id in ids}

    def initialize(self, *, node_id=None):
        """An upgraded board starts unverified without rewriting user settings."""
        with self.board.db.write() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            for name in HARNESSES:
                if db.execute('SELECT 1 FROM harness_health WHERE node_id=? AND harness=?', (node_id, name)).fetchone() is None:
                    db.execute('INSERT INTO harness_health(node_id,harness,record_json) VALUES(?,?,?)',
                               (node_id, name, canonical_json({'lastProbe': None, 'reason': _not_checked()})))

    def get(self, name, *, node_id=None):
        with self.board.db.read() as db:
            return read_health(db, _name(name), node_id=node_id)

    def invalidate(self, name, revision, *, account_read_failure=None, cause=None, node_id=None):
        if cause is None:
            cause = (make_reason('harness.shutdown-unverified', operation='account-read')
                     if account_read_failure is not None else make_reason('harness.launch-failed', operation='probe'))
        with self.board.db.write() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            row = read_health(db, _name(name), node_id=node_id)
            if account_read_failure is not None and (self._closed or self.board.upgrading()):
                return row
            if row['revision'] != revision:
                if account_read_failure is None:
                    return row
                self.board._append_event(db, 'harness.account_read_failed', payload={
                    'harness': name, 'reason': cause, 'revision': revision,
                    'currentRevision': row['revision'], 'accountReadFailure': account_read_failure})
            else:
                record = json.loads(db.execute('SELECT record_json FROM harness_health WHERE node_id=? AND harness=?', (node_id, name)).fetchone()[0])
                record['reason'] = cause
                if account_read_failure is not None:
                    record['accountReadFailure'] = account_read_failure
                db.execute("UPDATE harness_health SET status='unhealthy',record_json=?,expires_at=NULL,scan_after=NULL,revision=revision+1 WHERE node_id=? AND harness=?", (canonical_json(record), node_id, name))
                self.board._append_event(db, 'harness.invalidated', payload={'nodeId': node_id, 'harness': name, 'reason': cause,
                    **({'accountReadFailure': account_read_failure} if account_read_failure is not None else {})})
            head = self.board._head_of(db)
        self.board._notify(head)
        return self.get(name, node_id=node_id)

    def all(self, *, node_id=None):
        with self.board.db.read() as db:
            return [read_health(db, name, node_id=node_id) for name in HARNESSES]

    def set_path(self, name, path, *, node_id=None):
        name = _name(name)
        local, node_id = self._node_ids(node_id)
        if node_id != local:
            raise BoardError("REMOTE_HARNESS_PATH_FORBIDDEN", "Executable paths can only be configured on the local execution node",
                             nodeId=node_id, harness=name)
        if path is not None:
            if not isinstance(path, str) or len(path) > 4096 or "\0" in path:
                raise BoardError('INVALID_ARGUMENT', 'path must be an absolute executable path, or null for automatic detection')
            path = str(Path(path).expanduser())
            if not is_absolute_path(path):
                raise BoardError('INVALID_ARGUMENT', 'path must be an absolute executable path, or null for automatic detection')
        with self.board.db.write() as db:
            db.execute(
                "INSERT INTO harness_health(node_id,harness,manual_path,revision,record_json) VALUES(?,?,?,1,?)"
                " ON CONFLICT(node_id,harness) DO UPDATE SET manual_path=excluded.manual_path,"
                " revision=revision+1,scan_after=NULL,expires_at=NULL,"
                " status='unknown',record_json=excluded.record_json,checked_at=NULL",
                (node_id, name, path, canonical_json({'lastProbe': None, 'reason': _not_checked()})),
            )
            self.board._append_event(db, 'harness.path_changed', payload={'nodeId': node_id, 'harness': name, 'manualPath': path})
            head = self.board._head_of(db)
        self.board._notify(head)
        return self.refresh(name, force=True, node_id=node_id)

    def refresh(self, name, *, force=False, preflight=False, catalog_scan_claimed=False, node_id=None):
        name = _name(name)
        local, node_id = self._node_ids(node_id)
        remote = node_id != local
        with self._lock_index:
            lock = self._locks.setdefault((node_id, name), threading.RLock())
        with lock:
            old = self.get(name, node_id=node_id)
            if self.board.upgrading():
                return old
            if remote:
                return self._refresh_remote(name, old, node_id)
            now = utc_now()
            if (not force and (old.get('lastProbe') or {}).get('status') == 'unknown'
                    and (old.get('scanAfter') or '') > now and not catalog_scan_claimed):
                return old
            if not force and not preflight:
                if (old.get('scanAfter') or '') > now:
                    return old
                if old['status'] != 'ready' and (old.get('expiresAt') or '') > now:
                    return old
            stale_catalog_due = not (force or preflight) and self._stale_catalog(name, now, node_id=node_id)
            signature = None
            unchanged = False
            environment = self.environment()
            snapshot = _snapshot(name, old['manualPath'], environment)
            from ...harness_locations import location_fingerprint
            signature = location_fingerprint(snapshot)
            unchanged = old.get('locationFingerprint') == signature
            if (not force and unchanged and (old.get('expiresAt') or '') > now
                    and (old.get('lastProbe') or {}).get('status') != 'unknown'):
                if name == "codex":
                    self._codex_account_read(old)
                if stale_catalog_due:
                    current = self.get(name, node_id=node_id)
                    if current['status'] == 'ready':
                        self._shared_stale_catalog_read(name, current)
                return self.get(name, node_id=node_id)
            with self.board.db.write() as db:
                if self._closed or self.board.upgrading():
                    return read_health(db, name, node_id=node_id)
                current = read_health(db, name, node_id=node_id)
                if current['revision'] != old['revision']:
                    return current
                generation = old['revision'] + 1
                db.execute('INSERT INTO harness_health(node_id,harness,revision,record_json) VALUES(?,?,?,?) '
                           'ON CONFLICT(node_id,harness) DO UPDATE SET revision=excluded.revision',
                           (node_id, name, generation, canonical_json({'reason': _not_checked()})))
            native = None
            stage = f'harness-discovery:{name}'
            try:
                if self.node is None:
                    record = _discover(name, old['manualPath'], environment, state_dir=self.board.directory)
                else:
                    record = self.node.discover(name, manual_path=old['manualPath'],
                                                search_path=environment.get('PATH'))['discovery']
            except Exception as error:
                self.board.record_service_issue(stage, error)
                record = {'harness': name, 'status': 'unknown' if self.node is not None else 'unhealthy',
                          'reason': make_reason('harness.probe-failed', operation='probe')}
            else:
                self.board.clear_service_issue(stage)
            if record.get('status') == 'unknown':
                with self.board.db.write() as db:
                    if self._closed or self.board.upgrading():
                        return read_health(db, name, node_id=node_id)
                    current = db.execute('SELECT revision,record_json FROM harness_health WHERE node_id=? AND harness=?', (node_id, name)).fetchone()
                    if current['revision'] != generation:
                        return read_health(db, name, node_id=node_id)
                    retained = json.loads(current['record_json'])
                    retained['lastProbe'] = {'status': 'unknown', 'reason': record.get('reason'),
                                             'observedAt': now, 'candidates': record.get('candidates', [])}
                    db.execute('UPDATE harness_health SET record_json=?,scan_after=? WHERE node_id=? AND harness=?',
                               (canonical_json(retained), _later(SCAN_SECONDS), node_id, name))
                    self.board._append_event(db, 'harness.probe_unknown', payload={
                        'nodeId': node_id, 'harness': name, 'revision': generation, 'reason': record.get('reason')})
                    head = self.board._head_of(db)
                self.board._notify(head)
                return self.get(name, node_id=node_id)
            retained = {key: old[key] for key in ("billingByProvider", "accountReadFailure") if key in old}
            if record.get("status") != "ready" or old.get("fingerprint") != record.get("fingerprint"):
                retained.pop("billingByProvider", None)
            record = {**retained, **record,
                      'lastProbe': {'status': 'complete', 'observedAt': now,
                                    'reason': record.get('reason')}}
            record['locationFingerprint'] = signature
            status = record.get('status')
            native_ready = status == 'ready'
            if native_ready and (record.get('accountReadFailure', {}).get('reason') or {}).get('code') == 'harness.shutdown-unverified':
                status = 'unhealthy'
                record['reason'] = record['accountReadFailure']['reason']
            if status not in ('ready', 'missing', 'login-required', 'unhealthy'):
                raise BoardError('HARNESS_INVALID_RESULT', 'Discovery returned an invalid health status')
            if len(canonical_json(record).encode()) > 65536:
                raise BoardError('HARNESS_INVALID_RESULT', 'Discovery diagnostics exceeded their bound')
            stored_record = canonical_json({key: value for key, value in record.items()
                                            if key not in ('harness', 'status', 'available')})
            with self.board.db.write() as db:
                if self.board.upgrading():
                    return read_health(db, name, node_id=node_id)
                if read_health(db, name, node_id=node_id)['revision'] != generation:
                    return read_health(db, name, node_id=node_id)
                db.execute('UPDATE harness_health SET status=?,record_json=?,checked_at=?,expires_at=? WHERE node_id=? AND harness=? AND revision=?',
                           (status, stored_record, now, _later(READY_SECONDS if status == 'ready' else SCAN_SECONDS), node_id, name, generation))
                self.board._append_event(db, 'harness.checked', payload={'nodeId': node_id, 'harness': name, 'status': status, 'revision': generation,
                                          'version': record.get('version'), 'reason': record.get('reason')})
                head = self.board._head_of(db)
            self.board._notify(head)
            current = self.get(name, node_id=node_id)
            if name == "codex" and native_ready:
                self._codex_account_read(current)
                current = self.get(name, node_id=node_id)
                status = current['status']
            # Necessary eager reads (manual force, a status or version change, a
            # moved binary) stay outside the shared window; only the stale-catalog
            # read shares rule 3's claim and single flight.
            if not self._closed and status == 'ready' and self.catalog_refresh:
                if force or old['status'] != 'ready' or old.get('version') != record.get('version') or not unchanged:
                    self.catalog_refresh(name, current, catalog_scan_claimed=catalog_scan_claimed)
                    if not catalog_scan_claimed:
                        self._note_catalog_scan(name)
                elif stale_catalog_due:
                    self._shared_stale_catalog_read(name, current)
            return self.get(name, node_id=node_id)

    def _refresh_remote(self, name, old, node_id):
        """Refresh through the target node's own coordinator and mirror its snapshot."""
        stage = f'harness-discovery:{node_id}:{name}'
        now = utc_now()
        try:
            if self.nodes is None:
                raise BoardError('C4_UNAVAILABLE', 'Board networking is unavailable', nodeId=node_id)
            handle = self.nodes.get(node_id)
            snapshot = handle.refresh_harnesses([name])
            from ..catalog import catalog_store
            catalog_store.apply_remote_catalog_snapshot(self.board, node_id, snapshot)
        except Exception as error:
            diagnostic_code = str(getattr(error, 'code', type(error).__name__))
            self.board.record_service_issue(stage, error)
            return self._remote_probe_unknown(name, node_id, now, diagnostic_code)
        self.board.clear_service_issue(stage)
        return self.get(name, node_id=node_id)

    def _remote_probe_unknown(self, name, node_id, now, diagnostic_code):
        """Keep the mirrored catalog and health; record only the failed probe."""
        with self.board.db.write() as db:
            if self._closed or self.board.upgrading():
                return read_health(db, name, node_id=node_id)
            row = db.execute('SELECT revision,record_json FROM harness_health WHERE node_id=? AND harness=?',
                             (node_id, name)).fetchone()
            if row is None:
                return read_health(db, name, node_id=node_id)
            retained = json.loads(row['record_json'])
            reason = make_reason('harness.probe-failed', operation='probe')
            retained['lastProbe'] = {'status': 'unknown', 'reason': reason, 'observedAt': now, 'candidates': []}
            if diagnostic_code:
                retained['lastProbe']['diagnosticCode'] = diagnostic_code
            db.execute('UPDATE harness_health SET record_json=?,scan_after=? WHERE node_id=? AND harness=?',
                       (canonical_json(retained), _later(SCAN_SECONDS), node_id, name))
            self.board._append_event(db, 'harness.probe_unknown', payload={
                'nodeId': node_id, 'harness': name, 'revision': row['revision'], 'reason': reason})
            head = self.board._head_of(db)
        self.board._notify(head)
        return self.get(name, node_id=node_id)

    def _stale_catalog(self, name, now, *, node_id=None):
        """True when this harness owes one bounded stale-catalog re-read now."""
        return (not self._closed and self.catalog_refresh is not None
                and self._catalog_scan_due(name, now, node_id=node_id)
                and self._catalog_expired(name, now, node_id=node_id))

    def _shared_stale_catalog_read(self, name, current, *, node_id=None):
        """Claim or skip the one bounded stale-catalog read, jointly with rule 3.

        The claim, its window and its in-process flight are the same mechanism
        an explicit validation rejection uses, so a health scan and an explicit
        request never start two native reads for one harness inside one window.
        An in-flight read is not waited for here — this refresh already holds the
        per-harness lock, and the explicit side's reader borrows that same lock;
        the facts arrive with the in-flight read, and the next scan window
        retries on its own cadence. Necessary eager reads (manual force, status
        or version changes) stay outside this boundary.
        """
        from ..catalog.catalog import coordinate_catalog_reread
        reader = (lambda: self.catalog_refresh(name, current, catalog_scan_claimed=True)) if node_id is None else (
            lambda: self.refresh(name, force=True, catalog_scan_claimed=True, node_id=node_id))
        coordinate_catalog_reread(self.board.directory, name, reader=reader, wait=False, node_id=node_id)

    def _catalog_scan_due(self, name, now, *, node_id=None):
        from ..routing.cooling import _time
        with self.board.db.read() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            row = db.execute('SELECT scan_after FROM harness_health WHERE node_id=? AND harness=?', (node_id, name)).fetchone()
        if row is None:
            return True
        moment, due = _time(now), _time(row['scan_after'])
        return due is None or moment is None or moment >= due

    def _note_catalog_scan(self, name, *, node_id=None):
        with self.board.db.write() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            db.execute('UPDATE harness_health SET scan_after=? WHERE node_id=? AND harness=?', (_later(SCAN_SECONDS), node_id, name))

    def _catalog_expired(self, name, now, *, node_id=None):
        """ADR-027 rule 4: a catalog past its shelf life needs a confirmed re-read.

        Only a confirmed (trusted) reading advances the confirmed-read time, so
        a streak of unknown readings never extends that deadline. A board with
        no confirmed reading yet — cold start, or an explicit upgrade —
        measures the shelf life from the last recorded observation instead, and
        a harness with no completed reading has nothing stale to re-read. An unread reservation is not an observation and never starts the shelf clock.
        """
        from ..catalog.catalog import CATALOG_SHELF_SECONDS, catalog_read_at
        from ..routing.cooling import _time
        with self.board.db.read() as db:
            node_id = local_node_id(db) if node_id is None else node_id
            read_at = catalog_read_at(db, name, node_id=node_id)
            if read_at is None:
                row = db.execute("SELECT updated_at FROM catalog_current WHERE node_id=? AND harness=? AND status!='unread'", (node_id, name)).fetchone()
                read_at = row['updated_at'] if row is not None else None
        if read_at is None:
            return False
        read, moment = _time(read_at), _time(now)
        return read is None or moment is None or (moment - read).total_seconds() >= CATALOG_SHELF_SECONDS

    def _codex_account_read(self, health):
        """One on-demand native read per harness every 180 seconds."""
        stop_unconfirmed = (health.get('accountReadFailure', {}).get('reason') or {}).get('code') == 'harness.shutdown-unverified'
        if (health.get('status') != 'ready' and not stop_unconfirmed) or not health.get('command'):
            return
        if self._closed or self.board.upgrading():
            return
        from ..routing.cooling import _time
        with self.board.db.write() as db:
            node_id = local_node_id(db)
            row = db.execute("SELECT checked_at FROM harness_account_reads WHERE node_id=? AND harness='codex'", (node_id,)).fetchone()
            now = utc_now()
            checked, moment = _time(row[0]) if row else None, _time(now)
            if checked and 0 <= (moment - checked).total_seconds() < SCAN_SECONDS:
                return
            db.execute('INSERT INTO harness_account_reads(node_id,harness,checked_at) VALUES(?,?,?) '
                       'ON CONFLICT(node_id,harness) DO UPDATE SET checked_at=excluded.checked_at', (node_id, 'codex', now))
        billing = failure = None
        try:
            from ...buddy.harnesses.codex.account_probe import read
            billing = read(health['command'], self.environment(), entry=health.get('executable'))
        except (BoardError, CodexProtocolError, OSError, ValueError, RuntimeError) as error:
            diagnostic_code = error.code if isinstance(error, (BoardError, CodexProtocolError)) else None
            cause = (make_reason('harness.shutdown-unverified', operation='account-read')
                     if diagnostic_code == 'HARNESS_ACCOUNT_STOP_UNCONFIRMED'
                     else make_reason('harness.account-read-failed', operation='account-read'))
            failure = {'reason': cause, 'errorType': type(error).__name__, 'message': str(error)[:512],
                       'diagnosticCode': diagnostic_code, 'observedAt': utc_now(),
                       'status': 'unknown' if diagnostic_code == 'deadline' else 'failed'}
            if diagnostic_code == 'HARNESS_ACCOUNT_STOP_UNCONFIRMED':
                self.invalidate('codex', health['revision'], account_read_failure=failure)
                return
        account_observed = failure is None or billing is not None
        with self.board.db.write() as db:
            node_id = local_node_id(db)
            if self._closed or self.board.upgrading():
                return
            row = db.execute("SELECT record_json,revision FROM harness_health WHERE node_id=? AND harness='codex'", (node_id,)).fetchone()
            if row is None:
                return
            if failure is not None:
                self.board._append_event(db, 'harness.account_read_unknown' if failure['status'] == 'unknown' else 'harness.account_read_failed', payload={
                    'harness': 'codex', 'reason': failure['reason'], 'revision': health['revision'],
                    'currentRevision': row['revision'], 'accountReadFailure': failure})
            if row['revision'] == health['revision']:
                record = json.loads(row['record_json'])
                previous_failure = record.pop('accountReadFailure', None)
                recovered_stop = previous_failure is not None and (previous_failure.get('reason') or {}).get('code') == 'harness.shutdown-unverified'
                if recovered_stop:
                    record['reason'] = None
                if failure is not None:
                    record['accountReadFailure'] = failure
                observed_at = utc_now()
                billing_read = billing is not None
                if billing is None:
                    billing = fact('unknown', 'codex/account-read', observed_at)
                provider = billing.get('provider', 'unknown')
                billing = {key: value for key, value in billing.items() if key != 'provider'}
                if failure is None or failure['status'] != 'unknown' or billing_read:
                    record['billingByProvider'] = {provider: billing}
                db.execute("UPDATE harness_health SET record_json=? WHERE node_id=? AND harness='codex'", (canonical_json(record), node_id))
                if recovered_stop:
                    db.execute("UPDATE harness_health SET status='ready',expires_at=? WHERE node_id=? AND harness='codex'", (_later(READY_SECONDS), node_id))
                if account_observed:
                    self.board._append_event(db, 'harness.account_observed', payload={'harness': 'codex',
                        'observedAt': observed_at, 'billing': record['billingByProvider']})
            head = self.board._head_of(db)
        self.board._notify(head)

    def kick(self):
        """One rate-limited scan borrowed from a Host call; no timer or polling loop."""
        if self._closed or not self._pending.acquire(blocking=False):
            return
        def run():
            try:
                for name in HARNESSES:
                    if self._closed:
                        break
                    try:
                        self.refresh(name)
                    except (BoardError, OSError) as error:
                        self.board.record_service_issue(f'harness-scan:{name}', error)
                    else:
                        self.board.clear_service_issue(f'harness-scan:{name}')
            finally:
                self._pending.release()
        self._thread = threading.Thread(target=run, name='harness-discovery', daemon=True)
        self._thread.start()

    def close(self):
        self._closed = True
        if self._thread:
            self._thread.join(timeout=55)
