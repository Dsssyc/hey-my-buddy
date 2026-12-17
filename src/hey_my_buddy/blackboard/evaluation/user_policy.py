"""User-owned field patches; never a source of model or catalog facts."""
from __future__ import annotations

import unicodedata
import uuid

from ...protocol import schemas
from ...protocol.reasons import reason
from ...errors import BoardError
from . import models
from ..store.db import local_node_id, utc_now
from ..tasks.scheduling import MODEL_LIMIT_DEFAULT

PATCH_FIELDS = frozenset({'buddySettings', 'preferenceChanges', 'modelCorrespondenceChanges',
                          'configuration', 'modelServiceConcurrency', 'nodeSettings'})

#: The per-model-service limit a user may set, and the fields one patch entry accepts.
#: ``active`` and every other derived field are rejected: occupancy is observation,
#: never input. There is no effort dimension — effort variants share one model service.
MODEL_SERVICE_CONCURRENCY_FIELDS = frozenset({'nodeId', 'harness', 'provider', 'model', 'limit'})
SQLITE_INTEGER_MAX = 2 ** 63 - 1


def _alias(value: object, buddy_id: str) -> str | None:
    """Validate the console's alias input once, before storing its trimmed form."""
    if value is None:
        return None
    if not isinstance(value, str):
        violation = 'type'
    elif any(unicodedata.category(char) == 'Cc' for char in value):
        violation = 'format'
    else:
        value = value.strip()
        if not value:
            violation = 'empty'
        elif len(value) > 64:
            violation = 'length'
        elif ' / ' in value or '[' in value or ']' in value:
            violation = 'format'
        elif value.casefold() == 'route':
            raise BoardError('ALIAS_RESERVED', 'Alias is reserved', buddyId=buddy_id,
                             reason=reason('alias.reserved'))
        else:
            return value
    raise BoardError('ALIAS_INVALID', 'Alias has an invalid form', buddyId=buddy_id,
                     reason=reason('alias.invalid', violation=violation))


def _model_service_concurrency_changes(params: dict) -> list[dict]:
    """Validate the ``modelServiceConcurrency`` patch: model service tuples and limits only."""
    values = params.get('modelServiceConcurrency', [])
    if not isinstance(values, list):
        raise BoardError('INVALID_ARGUMENT', 'modelServiceConcurrency must be a list')
    seen: set[tuple[str, str, str, str]] = set()
    changes = []
    for value in values:
        if not isinstance(value, dict):
            raise BoardError('INVALID_ARGUMENT', 'modelServiceConcurrency entries must be objects')
        schemas.reject_unknown(value, MODEL_SERVICE_CONCURRENCY_FIELDS, 'modelServiceConcurrency')
        model_service = tuple(
            schemas.required_string(value, name, max_length=256)
            for name in ('nodeId', 'harness', 'provider', 'model')
        )
        if model_service in seen:
            raise BoardError('INVALID_ARGUMENT', 'modelServiceConcurrency repeats a model service')
        seen.add(model_service)
        limit = value.get('limit')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= SQLITE_INTEGER_MAX:
            raise BoardError('INVALID_ARGUMENT', 'limit must be a positive SQLite integer')
        changes.append({**dict(zip(('nodeId', 'harness', 'provider', 'model'), model_service)), 'limit': limit})
    return changes


def require_console() -> None:
    from ..tasks.workflow import current_scope, CONSOLE_KIND, SERVICE_KIND
    scope = current_scope() or {'kind': SERVICE_KIND}
    if scope.get('kind') != CONSOLE_KIND:
        raise BoardError('FORBIDDEN', 'User policy requires the authenticated console')


def policy_view(connection, buddy_ids: list[str]) -> dict:
    """User-owned buddy preferences and model correspondences for the console."""
    from ..routing.profile_data import console_model_view
    return {
        'preferences': preferences(connection, buddy_ids),
        'models': [console_model_view(connection, row[0]) for row in connection.execute(
            'SELECT model_id FROM models ORDER BY display_name,model_id')],
        'modelCorrespondences': models.correspondence_view(connection, buddy_ids),
    }


def preferences(connection, buddy_ids: list[str]) -> list[dict]:
    marks = ','.join('?' for _ in buddy_ids) or 'NULL'
    return [{'buddyId': row['buddy_id'], 'mode': row['mode'], 'note': row['note']}
            for row in connection.execute(f'SELECT * FROM evaluation_preferences WHERE buddy_id IN ({marks})'
                                          ' ORDER BY buddy_id', buddy_ids)]


def _changes(params: dict, field: str, fields: set[str]) -> list[dict]:
    values = params.get(field, [])
    if not isinstance(values, list):
        raise BoardError('INVALID_ARGUMENT', f'{field} must be a list')
    seen = set()
    for value in values:
        if not isinstance(value, dict):
            raise BoardError('INVALID_ARGUMENT', f'{field} entries must be objects')
        schemas.reject_unknown(value, fields, field)
        buddy_id = schemas.required_string(value, 'buddyId', max_length=128, pattern=schemas.IDENTIFIER_PATTERN)
        if buddy_id in seen:
            raise BoardError('INVALID_ARGUMENT', f'{field} repeats a buddyId')
        seen.add(buddy_id)
    return values


def _rename_nodes(connection, entries, now):
    if not isinstance(entries, list):
        raise BoardError('INVALID_ARGUMENT', 'nodeSettings must be a list')
    nodes = {row['node_id']: row for row in connection.execute('SELECT * FROM execution_nodes')}
    aliases = {}
    for entry in entries:
        schemas.reject_unknown(schemas.require_object(entry, 'nodeSettings entry'), {'nodeId', 'alias'}, 'nodeSettings')
        node_id = schemas.required_string(entry, 'nodeId')
        if node_id not in nodes:
            raise BoardError('NOT_FOUND', 'Unknown execution node', nodeId=node_id)
        if node_id in aliases:
            raise BoardError('INVALID_ARGUMENT', 'nodeSettings repeats a nodeId', nodeId=node_id)
        if 'alias' not in entry:
            raise BoardError('INVALID_ARGUMENT', 'alias is required in nodeSettings')
        aliases[node_id] = schemas.normalize_optional_node_alias(entry['alias'], is_local=bool(nodes[node_id]['is_local']))
    final_aliases = [(aliases.get(node_id, node['alias']) or node['node_name']).casefold()
                     for node_id, node in nodes.items()]
    if len(final_aliases) != len(set(final_aliases)):
        raise BoardError('ALIAS_CONFLICT', 'Execution node aliases must be unique')
    # UUID-shaped temporary names permit alias swaps within the same transaction.
    changed = [(node_id, alias) for node_id, alias in aliases.items() if alias != nodes[node_id]['alias']]
    connection.executemany('UPDATE execution_nodes SET alias=node_id WHERE node_id=?',
                           [(node_id,) for node_id, _ in changed])
    connection.executemany('UPDATE execution_nodes SET alias=?,updated_at=? WHERE node_id=?',
                           [(alias, now, node_id) for node_id, alias in changed])
    return len(entries)


def publish(evaluation, connection, *, now: str, params: dict) -> dict:
    """Apply only requested human fields in the caller's publication transaction."""
    from ..catalog import buddy_state
    provided = set(params) & PATCH_FIELDS
    if not provided:
        raise BoardError('INVALID_ARGUMENT', 'A user publication must contain a field patch')
    node_count = _rename_nodes(connection, params['nodeSettings'], now) if 'nodeSettings' in provided else 0
    settings = _changes(params, 'buddySettings', {'buddyId', 'enabled', 'alias'})
    preferences = _changes(params, 'preferenceChanges', {'buddyId', 'mode', 'note'})
    correspondence_count, lost_references = models.apply_user_changes(
        connection, params.get('modelCorrespondenceChanges', []), now)
    model_limits = _model_service_concurrency_changes(params)
    buddies = {}
    for entry in settings + preferences:
        buddy_id = entry['buddyId']
        if buddy_id not in buddies:
            row = buddy_state.get(connection, buddy_id)
            if row is None:
                raise BoardError('NOT_FOUND', 'Unknown buddyId', buddyId=buddy_id)
            buddies[buddy_id] = row
    for entry in settings:
        buddy_id = entry['buddyId']
        if 'enabled' not in entry and 'alias' not in entry:
            raise BoardError('INVALID_ARGUMENT', 'buddySettings requires enabled or alias', buddyId=buddy_id)
        buddy = buddies[buddy_id]
        if 'enabled' in entry:
            if type(entry['enabled']) is not bool:
                raise BoardError('INVALID_ARGUMENT', 'enabled must be a boolean', buddyId=buddy_id)
            if entry['enabled'] and not buddy['available']:
                raise BoardError('BUDDY_UNAVAILABLE', 'This buddy is not currently available', buddyId=buddy_id)
            buddy['enabled'] = int(entry['enabled'])
            connection.execute('UPDATE buddies SET enabled=? WHERE buddy_id=?', (buddy['enabled'], buddy_id))
        if 'alias' in entry:
            connection.execute('UPDATE buddies SET alias=? WHERE buddy_id=?',
                               (_alias(entry['alias'], buddy_id), buddy_id))
    if any('alias' in entry for entry in settings):
        aliases: dict[str, str] = {}
        changed = {entry['buddyId'] for entry in settings if 'alias' in entry}
        for row in connection.execute('SELECT buddy_id,alias FROM buddies WHERE alias IS NOT NULL ORDER BY buddy_id'):
            folded = row['alias'].casefold()
            other = aliases.get(folded)
            if other is not None:
                buddy_id, conflicting = (row['buddy_id'], other) if row['buddy_id'] in changed else (other, row['buddy_id'])
                identity = connection.execute(
                    'SELECT b.node_id AS nodeId,COALESCE(n.alias, n.node_name) AS nodeAlias,b.harness,b.provider,b.model,b.effort'
                    ' FROM buddies b JOIN execution_nodes n USING(node_id) WHERE buddy_id=?', (conflicting,)).fetchone()
                raise BoardError('ALIAS_CONFLICT', 'Alias is already used by another buddy',
                                 buddyId=buddy_id, conflictingBuddyId=conflicting,
                                 reason=reason('alias.conflict', conflictingBuddy=dict(identity)))
            aliases[folded] = row['buddy_id']
    for entry in preferences:
        if 'mode' not in entry or entry['mode'] not in (None, 'pin', 'prefer', 'exclude'):
            raise BoardError('INVALID_ARGUMENT', 'mode must be pin, prefer, exclude or null')
        buddy_id, mode = entry['buddyId'], entry['mode']
        note = (schemas.bounded_text(entry, 'note', max_bytes=schemas.MAX_NOTE_BYTES, allow_empty=True)[0]
                or None) if entry.get('note') is not None else None
        previous = connection.execute('SELECT mode FROM evaluation_preferences WHERE buddy_id=?', (buddy_id,)).fetchone()
        if mode == 'pin' and (previous is None or previous['mode'] != 'pin') and not (buddies[buddy_id]['available'] and buddies[buddy_id]['enabled']):
            raise BoardError('BUDDY_UNAVAILABLE', 'A new pin requires an available enabled buddy', buddyId=buddy_id)
        if mode is None:
            connection.execute('DELETE FROM evaluation_preferences WHERE buddy_id=?', (buddy_id,))
        else:
            connection.execute('INSERT INTO evaluation_preferences(buddy_id,mode,note) VALUES(?,?,?) ON CONFLICT(buddy_id) DO UPDATE SET mode=excluded.mode,note=excluded.note', (buddy_id, mode, note))
    if lost_references:
        # One check after every change of the save, in whatever order they came:
        # a model is deleted only once no reference remains for it.
        models.delete_unreferenced(connection, lost_references)
    for entry in model_limits:
        updated = connection.execute(
            'UPDATE quota_groups SET concurrency_limit=?,updated_at=? WHERE group_id=('
            ' SELECT quota_group_id FROM model_services WHERE (node_id,harness,provider,model)=(?,?,?,?))',
            (entry['limit'], now, entry['nodeId'], entry['harness'], entry['provider'], entry['model']),
        )
        if updated.rowcount == 0:
            raise BoardError('NOT_FOUND', 'Unknown model service')
    if 'configuration' in provided:
        from ..routing.router_settings import validate_router_settings_patch
        configuration = validate_router_settings_patch(params['configuration'])
        from ..routing import router
        current = router.configuration(connection)
        merged = {**current, **configuration}
        local = local_node_id(connection)
        if 'routerBuddyIds' in configuration:
            # Every listed ID must reference a published buddy with a complete
            # identity. Enabled, availability, harness health, quota and mode
            # eligibility are deliberately not save requirements: the resolver
            # explains them per item, and a temporarily unhealthy first item never
            # blocks saving the whole list.
            for buddy_id in merged['routerBuddyIds']:
                row = connection.execute('SELECT * FROM buddies WHERE buddy_id=? AND node_id=?',
                                         (buddy_id, local)).fetchone()
                if row is None:
                    raise BoardError('NOT_FOUND', 'Unknown buddyId', buddyId=buddy_id)
        if configuration.get('maintenanceBuddyId') is not None:
            buddy_id = configuration['maintenanceBuddyId']
            if connection.execute('SELECT 1 FROM buddies WHERE buddy_id=? AND node_id=?', (buddy_id, local)).fetchone() is None:
                raise BoardError('NOT_FOUND', 'Unknown local maintenance buddyId', buddyId=buddy_id)
        if configuration.get('profileBuddyId') is not None:
            buddy_id = configuration['profileBuddyId']
            if connection.execute('SELECT 1 FROM buddies WHERE buddy_id=? AND node_id=?', (buddy_id, local)).fetchone() is None:
                raise BoardError('NOT_FOUND', 'Unknown local profile buddyId', buddyId=buddy_id)
        router._write_settings(connection, configuration)
    counts = {
        'buddySettings': len(settings),
        **({'nodeSettings': node_count} if 'nodeSettings' in provided else {}),
        'preferenceChanges': len(preferences),
        'modelCorrespondenceChanges': correspondence_count,
        'modelServiceConcurrency': len(model_limits),
        'provided': sorted(provided),
    }
    return {'counts': counts}


def quota_group_views(connection, active):
    """Read group controls, observed occupancy and model service membership."""
    groups = {}
    for row in connection.execute("SELECT * FROM quota_groups ORDER BY name,group_id"):
        group_id = row["group_id"]
        groups[group_id] = {
            "groupId": group_id, "name": row["name"], "limit": row["concurrency_limit"],
            "effectiveLimit": row["concurrency_limit"] or MODEL_LIMIT_DEFAULT,
            "active": active.get(group_id, 0), "coolingUntil": row["cooling_until"],
            "consecutiveRejections": row["consecutive_rejections"], "members": [],
        }
    for row in connection.execute(
        "SELECT m.quota_group_id,m.node_id AS nodeId,COALESCE(n.alias, n.node_name) AS nodeAlias,m.harness,m.provider,m.model,"
        " COALESCE(SUM(CASE WHEN b.enabled = 1 AND b.retired = 0 AND m.confirmed_absent_at IS NULL AND m.unavailable_code IS NULL THEN 1 ELSE 0 END),0) AS enabledEffortCount"
        " FROM model_services m JOIN execution_nodes n USING(node_id)"
        " LEFT JOIN buddies b USING(node_id,harness,provider,model)"
        " GROUP BY m.node_id,m.harness,m.provider,m.model"
        " ORDER BY COALESCE(n.alias, n.node_name),m.harness,m.provider,m.model"
    ):
        member = dict(row)
        groups[member.pop("quota_group_id")]["members"].append(member)
    return list(groups.values())

def _quota_name_available(connection, name, group_id):
    if connection.execute('SELECT 1 FROM quota_groups WHERE name=? AND group_id<>?', (name, group_id)).fetchone():
        raise BoardError('CONFLICT', 'Quota group name is already in use', name=name)


def _quota_group(connection, group_id):
    row = connection.execute('SELECT * FROM quota_groups WHERE group_id=?', (group_id,)).fetchone()
    if row is None:
        raise BoardError('NOT_FOUND', 'Unknown quota group', groupId=group_id)
    return row


def quota_group_create(connection, params):

    group_id = str(uuid.uuid4())
    name = params['name']
    _quota_name_available(connection, name, group_id)
    now = utc_now()
    connection.execute(
        'INSERT INTO quota_groups(group_id,name,concurrency_limit,created_at,updated_at) VALUES(?,?,?,?,?)',
        (group_id, name, params.get('concurrencyLimit'), now, now),
    )
    return {'groupId': group_id}


def quota_group_update(connection, params):

    group_id = params['groupId']
    row = _quota_group(connection, group_id)
    name = params.get('name', row['name'])
    _quota_name_available(connection, name, group_id)
    connection.execute(
        'UPDATE quota_groups SET name=?,concurrency_limit=?,updated_at=? WHERE group_id=?',
        (name, params.get('concurrencyLimit', row['concurrency_limit']), utc_now(), group_id),
    )
    return {'groupId': group_id}


def quota_group_assign(connection, params):

    group_id = params['groupId']
    _quota_group(connection, group_id)
    now = utc_now()
    members = params['members']
    for member in members:
        identity = tuple(member[key] for key in ('nodeId', 'harness', 'provider', 'model'))
        changed = connection.execute(
            'UPDATE model_services SET quota_group_id=? WHERE (node_id,harness,provider,model)=(?,?,?,?)',
            (group_id, *identity),
        )
        if changed.rowcount == 0:
            raise BoardError('NOT_FOUND', 'Unknown model service', **member)
    connection.execute('UPDATE quota_groups SET updated_at=? WHERE group_id=?', (now, group_id))
    return {'groupId': group_id, 'members': members}


def quota_group_delete(connection, params):
    group_id = params['groupId']
    if connection.execute('SELECT 1 FROM model_services WHERE quota_group_id=? LIMIT 1', (group_id,)).fetchone():
        raise BoardError('CONFLICT', 'Quota group still has model services', groupId=group_id)
    if connection.execute('DELETE FROM quota_groups WHERE group_id=?', (group_id,)).rowcount == 0:
        raise BoardError('NOT_FOUND', 'Unknown quota group', groupId=group_id)
    return {'groupId': group_id}
