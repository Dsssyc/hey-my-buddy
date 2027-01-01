"""Current native readings and normalized model-service facts."""
from __future__ import annotations

import json
from datetime import timedelta
from itertools import islice
import uuid

from ..evaluation import user_policy
from ..store.db import local_node_id
from . import buddy_state
from .catalog import CatalogView, discovered_buddy_id

from ...json_codec import canonical_json
from ...errors import BoardError
from ...protocol import schemas
from ...protocol.node_control import (
    canonical_catalog_facts, catalog_snapshot_digest, remote_discovery_view, validate_catalog_snapshot,
)
from ...protocol.reasons import reason, reason_from_json


REMOVAL_REASONS = {
    0: 'buddy-removal.in-router-list',
    1: 'buddy-removal.is-maintenance-buddy',
    2: 'buddy-removal.is-profile-buddy',
    3: 'buddy-removal.has-maintenance-runs',
    4: 'buddy-removal.has-profile-runs',
    5: 'buddy-removal.active-execution',
}


def removal_references(db):
    """Read removal blockers in priority order for all buddies and model services."""
    references = {}
    for priority, buddy_id, node_id, harness, provider, model in db.execute(
        'SELECT 0 AS priority, buddy_id, NULL, NULL, NULL, NULL FROM router_buddies'
        ' UNION ALL SELECT 1, maintenance_buddy_id, NULL, NULL, NULL, NULL FROM router_settings'
        ' WHERE maintenance_buddy_id IS NOT NULL'
        ' UNION ALL SELECT 2, profile_buddy_id, NULL, NULL, NULL, NULL FROM router_settings'
        ' WHERE profile_buddy_id IS NOT NULL'
        ' UNION ALL SELECT DISTINCT 3, buddy_id, NULL, NULL, NULL, NULL FROM maintenance_runs'
        ' UNION ALL SELECT DISTINCT 4, buddy_id, NULL, NULL, NULL, NULL FROM profile_runs'
        ' UNION ALL SELECT DISTINCT 5, NULL, node_id, model_harness, model_provider, model_model FROM attempts'
        " WHERE model_model IS NOT NULL AND (execution_state != 'finished' OR shutdown_confirmed != 1)"
        ' ORDER BY priority'
    ):
        key = buddy_id if buddy_id is not None else (node_id, harness, provider, model)
        references.setdefault(key, priority)
    return references


def is_removal_candidate(row):
    return row['retired'] == 1 or row['confirmed_absent_at'] is not None


def removal_blocker(row, references):
    service = (row['node_id'], row['harness'], row['provider'], row['model'])
    priority = references.get(row['buddy_id'], references.get(service))
    return reason(REMOVAL_REASONS[priority]) if priority is not None else None


def begin(evaluation, *, harnesses=None, node_id=None):
    """Reserve an ordered reading without retaining its request or payload."""
    from ...protocol.harness_names import HARNESS_NAMES
    from ..service.harness_health import read_health
    with evaluation.db.write() as db:
        node_id = local_node_id(db) if node_id is None else node_id
        if not evaluation.board.node_is_active(node_id, connection=db):
            raise BoardError('NODE_REVOKED', 'Execution node is not trusted', nodeId=node_id)
        records = harnesses if harnesses is not None else [read_health(db, name, node_id=node_id) for name in HARNESS_NAMES]
        sequence = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM catalog_current WHERE node_id=?', (node_id,)).fetchone()[0]
        for record in records:
            name = record['harness']
            db.execute('INSERT INTO catalog_current(node_id,harness,sequence,status,reason,updated_at) VALUES(?,?,?,?,?,?) '
                       'ON CONFLICT(node_id,harness) DO UPDATE SET sequence=excluded.sequence',
                       (node_id, name, sequence, 'unread', None, evaluation._now()))
        return {'sequence': sequence, 'harnesses': records}


def current(db, *, node_id=None):
    """Reconstruct the catalog view solely from current normalized facts."""
    node_id = local_node_id(db) if node_id is None else node_id
    providers, discoveries = {}, []
    for reading in db.execute("SELECT * FROM catalog_current WHERE node_id=? AND status!='unread' ORDER BY harness", (node_id,)):
        discoveries.append({'harness': reading['harness'], 'status': reading['status'],
                            'accountStatus': reading['account_status'],
                            'reason': json.loads(reading['reason']) if reading['reason'] else None,
                            'content': reading['content']})
    if not discoveries:
        return None
    states = {}
    for buddy in buddy_state.rows(db, node_id=node_id):
        if not buddy['retired']:
            states.setdefault(tuple(buddy[key] for key in ('harness', 'provider', 'model')), []).append(buddy)
    for model in db.execute('SELECT * FROM model_services WHERE node_id=? AND pending_since IS NULL AND confirmed_absent_at IS NULL ORDER BY harness,provider,model', (node_id,)):
        key = (model['harness'], model['provider'])
        efforts = sorted(states.get(key + (model['model'],), []), key=lambda buddy: (buddy['effort_rank'], buddy['buddy_id']))
        if not efforts:
            continue
        state = efforts[0]
        provider = providers.setdefault(key, {'harness': key[0], 'provider': key[1], 'displayName': key[1], 'models': []})
        provider['models'].append({
            'id': model['model'], 'name': model['model'], 'description': state['description'],
            'contextWindow': state['context_window'], 'inputModalities': json.loads(model['input_modalities_json']),
            'efforts': [item['effort'] for item in efforts],
            'available': bool(state['available']),
            'unavailableReason': reason_from_json(state['unavailable_code'], state['unavailable_params_json']),
            'unavailableContent': state['unavailable_content'],
        })
    return CatalogView({'source': 'current-native-observations', 'harnessVersion': None,
                        'discoveredAt': None, 'providers': list(providers.values()),
                        'discoveries': discoveries, 'warnings': []})


def _content(db, node_id):
    # Reading provenance is evidence, not a change to selection facts.
    buddies = {row['buddy_id']: {key: value for key, value in row.items() if key not in ('source', 'source_sequence', 'catalog_state', 'catalog_reason')}
               for row in buddy_state.rows(db, node_id=node_id)}
    models = [tuple(row) for row in db.execute(
        'SELECT harness,provider,model,description,context_window,input_modalities_json,unavailable_code,'
        'unavailable_params_json,unavailable_content,pending_since,confirmed_absent_at '
        'FROM model_services WHERE node_id=? ORDER BY harness,provider,model', (node_id,))]
    health = {}
    for row in db.execute('SELECT harness,status,record_json FROM harness_health WHERE node_id=?', (node_id,)):
        billing = json.loads(row['record_json']).get('billingByProvider', {})
        health[row['harness']] = (row['status'], {provider: (fact['kind'], fact['source'])
                                                 for provider, fact in billing.items()})
    return buddies, models, health


def _response(db, *, applied, stale, node_id):
    view = current(db, node_id=node_id)
    if view is None:
        from ..service.harness_health import read_health
        from ...protocol.harness_names import HARNESS_NAMES
        view = CatalogView({'source': 'harness-health', 'harnessVersion': None, 'discoveredAt': None,
                            'providers': [], 'discoveries': [
                                {'harness': name, 'status': 'unknown', 'accountStatus': 'unknown',
                                 'reason': read_health(db, name, node_id=node_id)['reason']} for name in HARNESS_NAMES], 'warnings': []})
    payload = view.payload
    proposals = [{**entry, 'nodeId': node_id,
                  'buddyId': discovered_buddy_id(db, (node_id, *(entry[key] for key in schemas.BUDDY_MODEL_FIELDS)))}
                 for entry in view.proposed_buddies()]
    return {'catalog': payload, 'buddies': proposals,
            'appliedHarnesses': applied, 'staleHarnesses': stale}


def response(evaluation, *, node_id=None):
    """Read the current refresh reply after native health refreshes finish."""
    with evaluation.db.read() as db:
        return _response(db, applied=[], stale=[], node_id=local_node_id(db) if node_id is None else node_id)


def default_concurrency_group(db, node_id, harness, provider, model, now):
    """Assign a newly discovered service to the preferred existing group.

    A ``separate`` node keeps its own account-scoped default group and never
    merges into a shared group. A ``shared`` node only borrows an existing
    member from another ``shared`` node.
    """
    identity = harness, provider, model
    scope = db.execute("SELECT account_scope, COALESCE(alias, node_name) AS name FROM execution_nodes WHERE node_id=?",
                       (node_id,)).fetchone()
    if scope is None:
        raise BoardError('NOT_FOUND', 'Unknown execution node', nodeId=node_id)
    if scope['account_scope'] == 'separate':
        key = canonical_json((node_id, harness, provider, model))
        group = db.execute("SELECT group_id FROM concurrency_groups WHERE default_key=?", (key,)).fetchone()
        if group is not None:
            return group[0]
        name = " / ".join((scope['name'], *identity))
    else:
        member = db.execute(
            "SELECT ms.concurrency_group_id FROM model_services ms JOIN execution_nodes n ON n.node_id=ms.node_id"
            " WHERE (ms.harness,ms.provider,ms.model)=(?,?,?) AND n.account_scope='shared'"
            " AND NOT EXISTS (SELECT 1 FROM model_services other JOIN execution_nodes onode"
            "  ON onode.node_id=other.node_id WHERE other.concurrency_group_id=ms.concurrency_group_id"
            "  AND onode.account_scope='separate')"
            " ORDER BY n.is_local DESC,ms.concurrency_group_id LIMIT 1", identity,
        ).fetchone()
        if member is not None:
            return member[0]
        key = canonical_json(identity)
        group = db.execute(
            "SELECT group_id FROM concurrency_groups WHERE default_key=?"
            " AND NOT EXISTS (SELECT 1 FROM model_services ms JOIN execution_nodes n ON n.node_id=ms.node_id"
            "  WHERE ms.concurrency_group_id=concurrency_groups.group_id AND n.account_scope='separate')",
            (key,),
        ).fetchone()
        if group is not None:
            return group[0]
        name = " / ".join(identity)
    while db.execute("SELECT 1 FROM concurrency_groups WHERE name=?", (name,)).fetchone():
        name += f" ({uuid.uuid4().hex[:8]})"
    group_id = str(uuid.uuid4())
    db.execute(
        "INSERT INTO concurrency_groups(group_id,name,default_key,created_at,updated_at) VALUES(?,?,?,?,?)",
        (group_id, name, key, now, now),
    )
    return group_id


def record(evaluation, discovered, sequence=None, *, health_generation=None, node_id=None):
    if sequence is None:
        sequence = begin(evaluation, node_id=node_id)['sequence']
    from .catalog import CONFIRMATION_SECONDS, TRUSTED_ACCOUNT_STATUSES, _parse_time
    from ..evaluation.models import ensure_model_service
    from ..service.harness_health import SCAN_SECONDS, read_health
    with evaluation.db.write() as db:
        node_id = local_node_id(db) if node_id is None else node_id
        if (evaluation.board.directory / 'upgrade.json').exists():
            raise BoardError('UPGRADE_IN_PROGRESS', 'Catalog publication is fenced until upgrade verification finishes')
        if not evaluation.board.node_is_active(node_id, connection=db):
            raise BoardError('NODE_REVOKED', 'Execution node is not trusted', nodeId=node_id)
        if health_generation is not None:
            name, generation = health_generation
            health = db.execute('SELECT revision,status FROM harness_health WHERE node_id=? AND harness=?', (node_id, name,)).fetchone()
            if health is None or health['revision'] != generation or health['status'] != 'ready':
                return {'staleHarnesses': [name], 'appliedHarnesses': []}
        before = _content(db, node_id)
        now = evaluation._now()
        applied, stale, transitions = [], [], []
        for result in discovered['discoveries']:
            name = result['harness']
            prior = db.execute('SELECT * FROM catalog_current WHERE node_id=? AND harness=?', (node_id, name,)).fetchone()
            if prior is None or prior['sequence'] != sequence:
                stale.append(name)
                continue
            trusted = result['status'] == 'complete' and result.get('accountStatus') in TRUSTED_ACCOUNT_STATUSES
            stored_reason = None if trusted else (
                reason('catalog.account-status-unknown', harness=name) if result['status'] == 'complete'
                else result.get('reason') or reason('catalog.native-unknown', harness=name))
            db.execute('UPDATE catalog_current SET status=?,reason=?,content=?,updated_at=? WHERE node_id=? AND harness=?',
                       ('complete' if trusted else 'unknown', canonical_json(stored_reason) if stored_reason else None,
                        result.get('content'), now, node_id, name))
            applied.append(name)
            if not trusted:
                if stored_reason['code'] == 'harness.login-required':
                    health_row = db.execute(
                        "SELECT record_json FROM harness_health WHERE node_id=? AND harness=? AND status='ready'", (node_id, name,)
                    ).fetchone()
                    if health_row is not None:
                        health_record = json.loads(health_row['record_json'])
                        health_record['reason'] = stored_reason
                        health_record.pop('billingByProvider', None)
                        expiry = (_parse_time(now) + timedelta(seconds=SCAN_SECONDS)).isoformat(
                            timespec='milliseconds').replace('+00:00', 'Z')
                        db.execute("UPDATE harness_health SET status='login-required',record_json=?,"
                                   "checked_at=?,expires_at=? WHERE node_id=? AND harness=?",
                                   (canonical_json(health_record), now, expiry, node_id, name))
                continue
            db.execute('UPDATE catalog_current SET read_at=?,account_status=? WHERE node_id=? AND harness=?',
                       (now, result['accountStatus'], node_id, name))
            native = [p for p in discovered['providers'] if p['harness'] == name]
            # Each provider's billing label is the one its entry carried (a native fact the
            # reading established); ZCode's is derived from the access type of its entry.
            billing = {p['provider']: p['billing'] for p in native if 'billing' in p}
            if name == 'zcode':
                from ...protocol.billing import zcode_access
                billing.update({p['provider']: zcode_access(p.get('accessType'), now) for p in native})
            if name == 'zcode' or billing:
                health_row = db.execute('SELECT record_json FROM harness_health WHERE node_id=? AND harness=?', (node_id, name,)).fetchone()
                if health_row:
                    health_record = json.loads(health_row['record_json'])
                    health_record['billingByProvider'] = billing
                    db.execute('UPDATE harness_health SET record_json=? WHERE node_id=? AND harness=?', (canonical_json(health_record), node_id, name))
            listed = {(p['provider'], m['id']): m for p in native for m in p['models']}
            existing = db.execute('SELECT * FROM model_services WHERE node_id=? AND harness=?', (node_id, name,)).fetchall()
            for old in existing:
                key = (old['provider'], old['model'])
                if key in listed or old['confirmed_absent_at'] is not None:
                    continue
                if old['pending_since'] is None:
                    # Without an adopted available reading there is no legal
                    # model state to retain during a confirmation window.
                    if old['source_sequence'] is None or old['unavailable_code'] is not None:
                        db.execute('UPDATE model_services SET confirmed_absent_at=? WHERE node_id=? AND harness=? AND provider=? AND model=?', (now, node_id, name, *key))
                    else:
                        db.execute('UPDATE model_services SET pending_since=? WHERE node_id=? AND harness=? AND provider=? AND model=?', (now, node_id, name, *key))
                        transitions.append({'kind': 'catalog.model_pending', 'harness': name,
                                            'provider': key[0], 'model': key[1], 'pendingSince': now})
                else:
                    first, moment = _parse_time(old['pending_since']), _parse_time(now)
                    if first is not None and moment is not None and (moment - first).total_seconds() >= CONFIRMATION_SECONDS:
                        db.execute('UPDATE model_services SET pending_since=NULL,confirmed_absent_at=? WHERE node_id=? AND harness=? AND provider=? AND model=?', (now, node_id, name, *key))
                        transitions.append({'kind': 'catalog.model_unavailable', 'harness': name,
                                            'provider': key[0], 'model': key[1], 'pendingSince': old['pending_since'], 'confirmedAt': now})
            old_by_key = {(row['provider'], row['model']): row for row in existing}
            view = CatalogView({**discovered, 'providers': native})
            entries = view.proposed_buddies()
            for (provider, model), metadata in listed.items():
                unavailable = metadata['unavailableReason']
                facts = {
                    'description': metadata['description'], 'context_window': metadata['contextWindow'],
                    'input_modalities_json': canonical_json(metadata['inputModalities']),
                    'unavailable_code': unavailable['code'] if unavailable else None,
                    'unavailable_params_json': canonical_json(unavailable['params']) if unavailable else None,
                    'unavailable_content': metadata['unavailableContent'],
                    'pending_since': None, 'confirmed_absent_at': None,
                }
                old = old_by_key.get((provider, model))
                efforts = [row['effort'] for row in db.execute(
                    'SELECT effort FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=? AND retired=0 ORDER BY effort_rank,buddy_id',
                    (node_id, name, provider, model))]
                if (old is None or old['source_sequence'] is None
                        or any(old[field] != value for field, value in facts.items())
                        or efforts != metadata['efforts']):
                    group_id = (old['concurrency_group_id'] if old is not None
                                else default_concurrency_group(db, node_id, name, provider, model, now))
                    db.execute('INSERT INTO model_services(node_id,harness,provider,model,description,context_window,input_modalities_json,'
                               'unavailable_code,unavailable_params_json,unavailable_content,pending_since,confirmed_absent_at,source_sequence,concurrency_group_id) '
                               'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                               'ON CONFLICT(node_id,harness,provider,model) DO UPDATE SET description=excluded.description,context_window=excluded.context_window,'
                               'input_modalities_json=excluded.input_modalities_json,unavailable_code=excluded.unavailable_code,'
                               'unavailable_params_json=excluded.unavailable_params_json,unavailable_content=excluded.unavailable_content,'
                               'pending_since=NULL,confirmed_absent_at=NULL,source_sequence=excluded.source_sequence',
                               (node_id, name, provider, model, *facts.values(), sequence, group_id))
                marks = ','.join('?' for _ in metadata['efforts'])
                db.execute('UPDATE buddies SET retired=1 WHERE node_id=? AND harness=? AND provider=? AND model=? '
                           f'AND retired=0 AND effort NOT IN ({marks})', (node_id, name, provider, model, *metadata['efforts']))
                if old is not None and (old['pending_since'] is not None or old['confirmed_absent_at'] is not None):
                    if metadata['available'] and read_health(db, name, node_id=node_id)['status'] == 'ready':
                        transition = {'kind': 'catalog.model_recovered', 'harness': name, 'provider': provider,
                                      'model': model, 'recoveredAt': now}
                        if old['pending_since'] is not None:
                            transition['pendingSince'] = old['pending_since']
                        transitions.append(transition)
            ranks = view.effort_ranks()
            for entry in entries:
                identity = tuple(entry[key] for key in ('harness', 'provider', 'model', 'effort'))
                db.execute('INSERT INTO buddies(node_id,buddy_id,harness,provider,model,effort,effort_rank,retired,enabled)'
                           ' VALUES(?,?,?,?,?,?,?,0,0) ON CONFLICT(buddy_id) DO UPDATE SET effort_rank=excluded.effort_rank,retired=0'
                           ' WHERE buddies.effort_rank!=excluded.effort_rank OR buddies.retired!=0',
                           (node_id, discovered_buddy_id(db, (node_id, *identity)), *identity, ranks[identity[:3]][entry['effort']]))
                ensure_model_service(db, *identity[:3], now, node_id=node_id)
            # Retired efforts follow all efforts in the current native order.
            for provider, model in listed:
                offset = len(listed[(provider, model)]['efforts'])
                retired = db.execute('SELECT buddy_id FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=? AND retired=1 ORDER BY effort_rank,buddy_id', (node_id, name, provider, model)).fetchall()
                for rank, old in enumerate(retired, offset):
                    db.execute('UPDATE buddies SET effort_rank=? WHERE buddy_id=? AND effort_rank!=?', (rank, old['buddy_id'], rank))
        changed = before != _content(db, node_id)
        for transition in transitions:
            kind = transition.pop('kind')
            evaluation.board._append_event(db, kind, payload=transition)
        response = _response(db, applied=applied, stale=stale, node_id=node_id)
        if changed:
            evaluation.board._append_event(db, 'evaluation.catalog_discovered', payload={
                'appliedHarnesses': applied, 'staleHarnesses': stale})
        head = evaluation.board._head_of(db)
    if changed:
        evaluation.board._notify(head)
    return response


def buddies(evaluation, params):
    schemas.reject_unknown(params, {'limit', 'after', 'includeUnavailable', 'query', 'harness', 'enabled', 'nodeId'}, 'buddy.list')
    limit = params.get('limit', 100)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise BoardError('INVALID_ARGUMENT', 'limit must be between 1 and 200')
    after = params.get('after', '')
    if not isinstance(after, str) or len(after) > 128:
        raise BoardError('INVALID_ARGUMENT', 'after must be a buddy cursor')
    include = schemas.optional_bool(params, 'includeUnavailable', False)
    query = schemas.optional_string(params, 'query', max_length=200) or ''
    harness = schemas.optional_string(params, 'harness', max_length=32)
    node_id = schemas.optional_string(params, 'nodeId', max_length=36)
    enabled = schemas.optional_bool(params, 'enabled', False)
    complete_query = query.casefold() if len(query.split(" / ")) == len(schemas.BUDDY_NAME_FIELDS) else None
    terms = [term.casefold() for term in query.split()]
    if complete_query is None and len(terms) > 8:
        raise BoardError('INVALID_ARGUMENT', 'query accepts at most 8 search terms')
    with evaluation.db.read() as db:
        def matches(row):
            if row['buddy_id'] <= after or (not include and not row['available']):
                return False
            if enabled and not row['enabled']:
                return False
            fields = tuple(str(row[field] or '').casefold() for field in
                           ('alias', 'node_alias', 'model', 'provider', 'harness', 'effort'))
            identity = {"nodeAlias": row["node_alias"], **schemas.buddy_constraints(row)}
            complete_name = schemas.buddy_name(identity).casefold()
            if complete_query is not None:
                named_with_alias = schemas.buddy_name({**identity, "alias": row["alias"]}).casefold()
                return complete_query in (complete_name, named_with_alias)
            return all(any(term in field for field in (*fields, complete_name)) for term in terms)
        candidates = sorted(buddy_state.rows(db, harness=harness, node_id=node_id), key=lambda row: row['buddy_id'])
        rows = list(islice((row for row in candidates if matches(row)), limit + 1))
        references = removal_references(db)
        values = [evaluation._buddy_view(row, references) for row in rows[:limit]]
        from ..service.harness_health import for_provider
        from ..routing.cooling import cooling
        for value in values:
            value['billing'] = for_provider(db, value['harness'], value['provider'], node_id=value['nodeId'])
            value['providerCooling'] = cooling(db, value)
        ids = [value['buddyId'] for value in values]
        model_services = {(value['nodeId'], value['harness'], value['provider'], value['model']) for value in values}
        return {'buddies': values, **user_policy.policy_view(db, ids),
                'modelServiceConcurrency': evaluation.board.model_capacity_rows(db, model_services),
                'nextCursor': rows[limit - 1]['buddy_id'] if len(rows) > limit else None}


def remove_buddies(evaluation, params):
    """Remove retired or confirmed absent entries while retaining evaluation history."""
    user_policy.require_console()
    operation = 'buddy.remove'
    schemas.reject_unknown(params, {'commandId', 'buddyIds'}, operation)
    command_id = schemas.required_string(params, 'commandId', max_length=128)
    buddy_ids = params.get('buddyIds')
    if not isinstance(buddy_ids, list) or not 1 <= len(buddy_ids) <= 200:
        raise BoardError('INVALID_ARGUMENT', 'buddyIds must contain between 1 and 200 buddy IDs')
    if any(not isinstance(buddy_id, str) or not schemas.IDENTIFIER_PATTERN.fullmatch(buddy_id)
           for buddy_id in buddy_ids):
        raise BoardError('INVALID_ARGUMENT', 'buddyIds contains an invalid buddy ID')
    if len(set(buddy_ids)) != len(buddy_ids):
        raise BoardError('INVALID_ARGUMENT', 'buddyIds must not contain duplicates')
    request = {'buddyIds': buddy_ids}
    board = evaluation.board
    with evaluation.db.write() as db:
        receipt = board._receipt(db, command_id, operation, request)
        if receipt is not None:
            return {**receipt, 'duplicate': True}
        if board.upgrading():
            raise BoardError('UPGRADE_IN_PROGRESS', 'Buddy removal is fenced until upgrade verification finishes')

        marks = ','.join('?' for _ in buddy_ids)
        rows = {row['buddy_id']: row for row in db.execute(
            'SELECT b.buddy_id, b.node_id, b.harness, b.provider, b.model, b.retired, m.confirmed_absent_at'
            ' FROM buddies b JOIN model_services m USING (node_id, harness, provider, model)'
            f' WHERE b.buddy_id IN ({marks})', buddy_ids)}
        references = removal_references(db)
        affected_services = {}
        for buddy_id in buddy_ids:
            row = rows.get(buddy_id)
            if row is None:
                raise BoardError('NOT_FOUND', 'Unknown buddy ID', buddyId=buddy_id)
            if not is_removal_candidate(row):
                raise BoardError('BUDDY_NOT_REMOVABLE', 'Buddy is neither retired nor confirmed absent',
                                 buddyId=buddy_id, reason=reason('buddy-removal.not-retired'))
            blocker = removal_blocker(row, references)
            if blocker is not None:
                raise BoardError('BUDDY_IN_USE', 'Buddy still has references that prevent removal',
                                 buddyId=buddy_id, reason=blocker)
            affected_services[(row['node_id'], row['harness'], row['provider'], row['model'])] = None

        db.execute(f'DELETE FROM evaluation_preferences WHERE buddy_id IN ({marks})', buddy_ids)
        db.execute(f'DELETE FROM buddies WHERE buddy_id IN ({marks})', buddy_ids)
        removed_model_services = []
        for service in affected_services:
            deleted = db.execute(
                'DELETE FROM model_services WHERE node_id=? AND harness=? AND provider=? AND model=?'
                ' AND confirmed_absent_at IS NOT NULL'
                ' AND NOT EXISTS (SELECT 1 FROM buddies WHERE node_id=? AND harness=? AND provider=? AND model=?)',
                (*service, *service))
            if deleted.rowcount:
                node_id, harness, provider, model = service
                removed_model_services.append({'nodeId': node_id, 'harness': harness, 'provider': provider, 'model': model})

        board._append_event(db, 'catalog.buddies_removed',
                            payload={'buddyIds': buddy_ids, 'modelServices': removed_model_services})
        response = {'removedBuddyIds': buddy_ids, 'removedModelServices': removed_model_services, 'duplicate': False}
        board._store_receipt(db, command_id, operation, request, response)
        head = board._head_of(db)
    board._notify(head)
    return response


# -- single-source catalog snapshot and mirror ingestion --------------------

def catalog_digest(connection, *, node_id=None) -> str:
    """The canonical digest of one node's syncable catalog facts."""
    node_id = local_node_id(connection) if node_id is None else node_id
    return catalog_snapshot_digest(local_catalog_facts(connection, node_id=node_id))


def _sanitized_harness_fact(row) -> dict:
    record = json.loads(row['record_json']) if row['record_json'] else {}
    record = {**record, 'harness': row['harness'], 'status': row['status']}
    view = remote_discovery_view(record)
    view = {key: view[key] for key in view if key in {
        'harness', 'status', 'available', 'version', 'source', 'permissions',
        'permissionsVerifiedVersion', 'account', 'billingByProvider', 'reason',
        'accountReadFailure', 'candidates', 'lastProbe',
    }}
    # Timestamps and local paths are never part of the syncable catalog facts.
    def strip(value):
        if isinstance(value, dict):
            return {key: strip(item) for key, item in value.items()
                    if key not in {'observedAt', 'checkedAt', 'expiresAt', 'scanAfter', 'updatedAt', 'readAt',
                                   'updated_at', 'read_at'}}
        if isinstance(value, list):
            return [strip(item) for item in value]
        return value
    return strip(view)


def local_catalog_facts(connection, *, node_id=None) -> dict:
    node_id = local_node_id(connection) if node_id is None else node_id
    harnesses = [_sanitized_harness_fact(row) for row in connection.execute(
        'SELECT harness,status,record_json FROM harness_health WHERE node_id=? ORDER BY harness', (node_id,))]
    current_rows = []
    for row in connection.execute(
        "SELECT harness,status,account_status,reason,content FROM catalog_current"
        " WHERE node_id=? AND status!='unread' ORDER BY harness", (node_id,)):
        current_rows.append({
            'harness': row['harness'], 'status': row['status'], 'accountStatus': row['account_status'],
            'reason': json.loads(row['reason']) if row['reason'] else None, 'content': row['content'],
        })
    services = []
    for row in connection.execute(
        'SELECT harness,provider,model,description,context_window,input_modalities_json,unavailable_code,'
        'unavailable_params_json,unavailable_content,pending_since,confirmed_absent_at'
        ' FROM model_services WHERE node_id=? ORDER BY harness,provider,model', (node_id,)):
        unavailable = reason_from_json(row['unavailable_code'], row['unavailable_params_json'])
        services.append({
            'harness': row['harness'], 'provider': row['provider'], 'model': row['model'],
            'description': row['description'], 'contextWindow': row['context_window'],
            'inputModalities': json.loads(row['input_modalities_json']),
            'unavailable': unavailable, 'unavailableContent': row['unavailable_content'],
            'pendingSince': row['pending_since'], 'confirmedAbsentAt': row['confirmed_absent_at'],
        })
    buddies = [{
        'harness': row['harness'], 'provider': row['provider'], 'model': row['model'], 'effort': row['effort'],
        'effortRank': row['effort_rank'], 'retired': bool(row['retired']), 'enabled': bool(row['enabled']),
    } for row in connection.execute(
        'SELECT harness,provider,model,effort,effort_rank,retired,enabled FROM buddies'
        ' WHERE node_id=? ORDER BY harness,provider,model,effort', (node_id,))]
    facts = canonical_catalog_facts({
        'harnesses': harnesses, 'catalogCurrent': current_rows, 'modelServices': services, 'buddies': buddies,
    })
    facts['catalogDigest'] = catalog_snapshot_digest(facts)
    return facts


def local_catalog_snapshot(connection, *, node_id=None) -> dict:
    return local_catalog_facts(connection, node_id=node_id)


def snapshot_catalog_payload(snapshot: dict, *, harness: str | None = None) -> dict:
    """Reconstruct the discovery catalog payload from a synced snapshot."""
    discoveries = [{
        'harness': entry['harness'], 'status': entry['status'], 'accountStatus': entry['accountStatus'],
        'reason': entry['reason'], 'content': entry['content'],
    } for entry in snapshot['catalogCurrent']
        if harness is None or entry['harness'] == harness]
    health = {entry['harness']: entry for entry in snapshot['harnesses']}
    states = {}
    for buddy in snapshot['buddies']:
        if not buddy['retired']:
            states.setdefault((buddy['harness'], buddy['provider'], buddy['model']), []).append(buddy)
    providers = {}
    for service in snapshot['modelServices']:
        if service['pendingSince'] is not None or service['confirmedAbsentAt'] is not None:
            continue
        if harness is not None and service['harness'] != harness:
            continue
        key = (service['harness'], service['provider'])
        efforts = sorted(states.get((service['harness'], service['provider'], service['model']), []),
                         key=lambda item: (item['effortRank'], item['effort']))
        if not efforts:
            continue
        state = efforts[0]
        provider = providers.setdefault(key, {
            'harness': key[0], 'provider': key[1], 'displayName': key[1], 'models': [],
        })
        available = service['unavailable'] is None and (health.get(service['harness']) or {}).get('status') == 'ready'
        provider['models'].append({
            'id': service['model'], 'name': service['model'], 'description': service['description'],
            'contextWindow': service['contextWindow'], 'inputModalities': service['inputModalities'],
            'efforts': [item['effort'] for item in efforts], 'available': available,
            'unavailableReason': service['unavailable'],
            'unavailableContent': service['unavailableContent'],
        })
    return {
        'source': 'catalog-snapshot', 'harnessVersion': None, 'discoveredAt': None,
        'providers': list(providers.values()), 'discoveries': discoveries, 'warnings': [],
    }


def _apply_snapshot_transaction(store, node_id, snapshot, now):
    with store.db.write() as db:
        if not store.node_is_active(node_id, connection=db):
            raise BoardError('NODE_REVOKED', 'Execution node is not trusted', nodeId=node_id)
        # Harness health: sanitized facts replace the mirror record; local
        # timestamps stay local and never advance on repeated pulls.
        present_harnesses = {entry['harness'] for entry in snapshot['harnesses']}
        for entry in snapshot['harnesses']:
            name = entry['harness']
            status = entry['status']
            raw_record = {key: value for key, value in entry.items() if key not in ('harness', 'status', 'available')}
            raw_record = remote_discovery_view({'harness': name, 'status': status, **raw_record})
            def strip_times(value):
                if isinstance(value, dict):
                    return {key: strip_times(item) for key, item in value.items()
                            if key not in {'observedAt', 'checkedAt', 'expiresAt', 'scanAfter', 'updatedAt', 'readAt',
                                           'updated_at', 'read_at'}}
                if isinstance(value, list):
                    return [strip_times(item) for item in value]
                return value
            record = {key: value for key, value in strip_times(raw_record).items()
                      if key not in ('harness', 'status', 'available')}
            existing = db.execute('SELECT revision,record_json FROM harness_health WHERE node_id=? AND harness=?',
                                  (node_id, name)).fetchone()
            if existing is None:
                db.execute('INSERT INTO harness_health(node_id,harness,status,record_json,checked_at) VALUES(?,?,?,?,?)',
                           (node_id, name, status, canonical_json(record), now))
            else:
                if existing['record_json'] != canonical_json(record):
                    db.execute('UPDATE harness_health SET status=?,record_json=?,revision=revision+1'
                               ' WHERE node_id=? AND harness=?',
                               (status, canonical_json(record), node_id, name))
                elif db.execute('SELECT status FROM harness_health WHERE node_id=? AND harness=?',
                                (node_id, name)).fetchone()['status'] != status:
                    db.execute('UPDATE harness_health SET status=?,revision=revision+1 WHERE node_id=? AND harness=?',
                               (status, node_id, name))
        for row in db.execute('SELECT harness FROM harness_health WHERE node_id=?', (node_id,)).fetchall():
            if row['harness'] not in present_harnesses:
                db.execute('DELETE FROM harness_health WHERE node_id=? AND harness=?', (node_id, row['harness']))

        present_current = {entry['harness'] for entry in snapshot['catalogCurrent']}
        previous_current = {row['harness']: row for row in db.execute(
            'SELECT * FROM catalog_current WHERE node_id=?', (node_id,))}
        for entry in snapshot['catalogCurrent']:
            reason_json = canonical_json(entry['reason']) if entry['reason'] is not None else None
            prior = previous_current.get(entry['harness'])
            if prior is None:
                db.execute(
                    'INSERT INTO catalog_current(node_id,harness,sequence,status,reason,content,updated_at,read_at,account_status)'
                    ' VALUES(?,?,?,?,?,?,?,NULL,?)',
                    (node_id, entry['harness'], 0, entry['status'], reason_json, entry['content'], now,
                     entry['accountStatus']))
            else:
                db.execute(
                    'UPDATE catalog_current SET status=?,reason=?,content=?,account_status=?'
                    ' WHERE node_id=? AND harness=?',
                    (entry['status'], reason_json, entry['content'], entry['accountStatus'],
                     node_id, entry['harness']))
        for harness in previous_current:
            if harness not in present_current:
                db.execute('DELETE FROM catalog_current WHERE node_id=? AND harness=?', (node_id, harness))

        # Buddies follow model services; stale local preferences for removed
        # identities go with them while matching rows keep their local ids,
        # aliases and evaluation preferences.
        present_buddies = {
            (entry['harness'], entry['provider'], entry['model'], entry['effort']) for entry in snapshot['buddies']
        }
        existing_buddies = {(row['harness'], row['provider'], row['model'], row['effort']): row for row in db.execute(
            'SELECT * FROM buddies WHERE node_id=?', (node_id,))}
        for identity, row in existing_buddies.items():
            if identity not in present_buddies:
                db.execute('DELETE FROM evaluation_preferences WHERE buddy_id=?', (row['buddy_id'],))
                db.execute('DELETE FROM buddies WHERE buddy_id=?', (row['buddy_id'],))

        present_services = {
            (entry['harness'], entry['provider'], entry['model']) for entry in snapshot['modelServices']
        }
        existing_services = {(row['harness'], row['provider'], row['model']): row for row in db.execute(
            'SELECT * FROM model_services WHERE node_id=?', (node_id,))}
        for identity, row in existing_services.items():
            if identity not in present_services:
                db.execute('DELETE FROM model_services WHERE node_id=? AND harness=? AND provider=? AND model=?',
                           (node_id, *identity))
        from ..evaluation.models import ensure_model_service
        for entry in snapshot['modelServices']:
            identity = entry['harness'], entry['provider'], entry['model']
            unavailable = entry['unavailable']
            code = unavailable['code'] if unavailable else None
            params = canonical_json(unavailable['params']) if unavailable else None
            old = existing_services.get(identity)
            if old is None:
                group_id = default_concurrency_group(db, node_id, *identity, now)
                db.execute(
                    'INSERT INTO model_services(node_id,harness,provider,model,description,context_window,'
                    ' input_modalities_json,unavailable_code,unavailable_params_json,unavailable_content,'
                    ' pending_since,confirmed_absent_at,source_sequence,concurrency_group_id)'
                    ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)',
                    (node_id, *identity, entry['description'], entry['contextWindow'],
                     canonical_json(entry['inputModalities']), code, params, entry['unavailableContent'],
                     entry['pendingSince'], entry['confirmedAbsentAt'], group_id))
            else:
                db.execute(
                    'UPDATE model_services SET description=?,context_window=?,input_modalities_json=?,'
                    ' unavailable_code=?,unavailable_params_json=?,unavailable_content=?,pending_since=?,'
                    ' confirmed_absent_at=? WHERE node_id=? AND harness=? AND provider=? AND model=?',
                    (entry['description'], entry['contextWindow'], canonical_json(entry['inputModalities']),
                     code, params, entry['unavailableContent'], entry['pendingSince'],
                     entry['confirmedAbsentAt'], node_id, *identity))
            ensure_model_service(db, *identity, now, node_id=node_id)
        for entry in snapshot['buddies']:
            identity = entry['harness'], entry['provider'], entry['model'], entry['effort']
            existing = existing_buddies.get(identity)
            if existing is not None:
                db.execute('UPDATE buddies SET effort_rank=?,retired=?,enabled=? WHERE buddy_id=?',
                           (entry['effortRank'], int(entry['retired']), int(entry['enabled']),
                            existing['buddy_id']))
            else:
                buddy_id = discovered_buddy_id(db, (node_id, *identity))
                db.execute('INSERT INTO buddies(node_id,buddy_id,harness,provider,model,effort,effort_rank,'
                           ' retired,enabled) VALUES(?,?,?,?,?,?,?,?,?)',
                           (node_id, buddy_id, *identity, entry['effortRank'],
                            int(entry['retired']), int(entry['enabled'])))


def mirror_buddy_enabled(store, node_id, results, *, generation=None):
    """Apply confirmed remote enabled results guarded by a monotonic generation."""
    with store._catalog_lock:
        current = store._catalog_generations.get(node_id, 0)
        if generation is not None and generation != current:
            return False
        with store.db.write() as db:
            for result in results:
                db.execute(
                    'UPDATE buddies SET enabled=? WHERE node_id=? AND harness=? AND provider=? AND model=? AND effort=?',
                    (int(result['enabled']), node_id, result['harness'], result['provider'],
                     result['model'], result['effort']))
        return True


def apply_remote_catalog_snapshot(store, node_id, snapshot, *, generation=None):
    """Atomically ingest one authoritative remote snapshot into the local mirror.

    A snapshot captured before a newer local write, or while a user-level
    remote enable is in flight, is ignored. Mirror writes never publish board
    events or node_changed hints.
    """
    validate_catalog_snapshot(snapshot)
    with store._catalog_lock:
        if store._catalog_pending.get(node_id, 0) > 0:
            return False
        if generation is not None and generation != store._catalog_generations.get(node_id, 0):
            return False
        with store.db.read() as db:
            active = store.node_is_active(node_id, connection=db)
            if not active:
                raise BoardError('NODE_REVOKED', 'Execution node is not trusted', nodeId=node_id)
            if local_catalog_facts(db, node_id=node_id)['catalogDigest'] == snapshot['catalogDigest']:
                return True
        _apply_snapshot_transaction(store, node_id, snapshot, store.now())
        store._catalog_generations[node_id] = store._catalog_generations.get(node_id, 0) + 1
        return True


def account_scope_affected_members(connection, node_id) -> list[dict]:
    rows = connection.execute(
        'SELECT m.harness,m.provider,m.model,g.group_id,g.name,g.concurrency_limit,'
        ' (SELECT COUNT(*) FROM buddies b WHERE b.node_id=m.node_id AND b.harness=m.harness'
        '  AND b.provider=m.provider AND b.model=m.model AND b.enabled=1 AND b.retired=0'
        '  AND m.confirmed_absent_at IS NULL AND m.unavailable_code IS NULL) AS enabled_effort_count'
        ' FROM model_services m JOIN concurrency_groups g ON g.group_id=m.concurrency_group_id'
        ' WHERE m.node_id=? AND EXISTS (SELECT 1 FROM model_services other'
        '  WHERE other.concurrency_group_id=m.concurrency_group_id AND other.node_id<>m.node_id)'
        ' ORDER BY m.harness,m.provider,m.model', (node_id,))
    return [{
        'harness': row['harness'], 'provider': row['provider'], 'model': row['model'],
        'currentGroupId': row['group_id'], 'currentGroupName': row['name'],
        'currentLimit': row['concurrency_limit'], 'enabledEffortCount': row['enabled_effort_count'],
    } for row in rows]


def set_account_scope(store, params) -> dict:
    node_id = params['nodeId']
    scope = params['accountScope']
    preview = bool(params.get('preview', False))
    split_existing = bool(params.get('splitExisting', False))
    if preview:
        with store.db.read() as db:
            node = db.execute('SELECT * FROM execution_nodes WHERE node_id=?', (node_id,)).fetchone()
            if node is None:
                raise BoardError('NOT_FOUND', 'Unknown execution node', nodeId=node_id)
            if node['is_local'] and scope == 'separate':
                raise BoardError('INVALID_ARGUMENT', 'The local execution node must keep a shared account scope',
                                 nodeId=node_id)
            return {
                'nodeId': node_id, 'accountScope': scope, 'currentAccountScope': node['account_scope'],
                'preview': True, 'splitExisting': split_existing,
                'affectedMembers': account_scope_affected_members(db, node_id),
            }
    with store.db.write() as db:
        node = db.execute('SELECT * FROM execution_nodes WHERE node_id=?', (node_id,)).fetchone()
        if node is None:
            raise BoardError('NOT_FOUND', 'Unknown execution node', nodeId=node_id)
        if node['is_local'] and scope == 'separate':
            raise BoardError('INVALID_ARGUMENT', 'The local execution node must keep a shared account scope',
                             nodeId=node_id)
        affected = account_scope_affected_members(db, node_id)
        now = store.now()
        db.execute('UPDATE execution_nodes SET account_scope=?,updated_at=? WHERE node_id=?',
                   (scope, now, node_id))
        if scope == 'separate':
            # Release any shared default_key on groups now held exclusively by separate nodes
            # so a future shared-node discovery cannot reuse that isolated group.
            db.execute(
                "UPDATE concurrency_groups SET default_key=NULL, updated_at=?"
                " WHERE default_key IS NOT NULL AND group_id IN ("
                "  SELECT concurrency_group_id FROM model_services WHERE node_id=?"
                " ) AND NOT EXISTS ("
                "  SELECT 1 FROM model_services ms JOIN execution_nodes n ON n.node_id=ms.node_id"
                "  WHERE ms.concurrency_group_id=concurrency_groups.group_id AND n.account_scope='shared'"
                " )", (now, node_id))
        split_members = []
        if scope == 'separate' and split_existing:
            for member in affected:
                group_id = default_concurrency_group(db, node_id, member['harness'], member['provider'],
                                                     member['model'], now)
                if member['currentLimit'] is not None:
                    db.execute('UPDATE concurrency_groups SET concurrency_limit=?,updated_at=? WHERE group_id=?',
                               (member['currentLimit'], now, group_id))
                db.execute(
                    'UPDATE model_services SET concurrency_group_id=?'
                    ' WHERE node_id=? AND harness=? AND provider=? AND model=?',
                    (group_id, node_id, member['harness'], member['provider'], member['model']))
                split_members.append({
                    'harness': member['harness'], 'provider': member['provider'], 'model': member['model'],
                    'groupId': group_id,
                })
        response = {
            'nodeId': node_id, 'accountScope': scope, 'currentAccountScope': node['account_scope'],
            'preview': False, 'splitExisting': split_existing, 'affectedMembers': affected,
            'splitMembers': split_members,
        }
        store._append_event(db, 'node.account_scope_changed', payload={
            'nodeId': node_id, 'accountScope': scope,
            'splitMembers': [{key: item[key] for key in ('harness', 'provider', 'model', 'groupId')}
                             for item in split_members],
        })
        head = store._head_of(db)
    store._notify(head)
    return response
