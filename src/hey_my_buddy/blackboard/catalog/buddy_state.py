"""The single projection of harness, model-service and effort facts."""
from __future__ import annotations

import json

from ...json_codec import canonical_json
from ...protocol.reasons import reason, reason_from_json


def _project(buddy, health) -> dict:
    value = dict(buddy)
    cause = None
    content = None
    if value['retired']:
        cause = reason('catalog.effort-retired')
    elif buddy['confirmed_absent_at'] is not None:
        cause = reason('catalog.model-absent')
    elif buddy['unavailable_code'] is not None:
        cause = reason_from_json(buddy['unavailable_code'], buddy['unavailable_params_json'])
        content = buddy['unavailable_content']
    catalog_available = cause is None
    if health['status'] != 'ready':
        if not health['reason']:
            raise AssertionError('An unavailable harness must have a reason')
        if cause is None:
            cause = health['reason']
    value.update({
        'catalog_available': int(catalog_available),
        'available': int(cause is None),
        'capabilities_json': canonical_json([
            f"execution:{value['harness']}", f"effort:{value['effort']}",
            *[f'input:{item}' for item in json.loads(buddy['input_modalities_json'])],
        ]),
        'context_window': buddy['context_window'],
        'description': buddy['description'],
        'source': (f"catalog:{value['harness']}:{buddy['source_sequence']}"
                   if buddy['source_sequence'] is not None else ''),
        'unavailable_code': cause['code'] if cause else None,
        'unavailable_params_json': canonical_json(cause['params']) if cause else None,
        'unavailable_content': content,
        'pending_since': buddy['pending_since'],
        'confirmed_absent_at': buddy['confirmed_absent_at'],
        'catalog_status': ('pending' if buddy['pending_since'] is not None else
                           'available' if catalog_available else 'unavailable'),
        'input_modalities_json': buddy['input_modalities_json'],
        'harness_status': health['status'],
        'catalog_state': buddy['catalog_state'] if buddy['catalog_state'] not in (None, 'unread') else 'unknown',
    })
    return value


_BUDDIES = """
SELECT b.*, COALESCE(n.alias, n.node_name) AS node_alias, n.is_local, m.description, m.context_window,
       m.input_modalities_json, m.unavailable_code, m.unavailable_params_json,
       m.unavailable_content, m.pending_since, m.confirmed_absent_at, m.source_sequence,
       c.status AS catalog_state, c.reason AS catalog_reason
FROM buddies b JOIN execution_nodes n ON n.node_id=b.node_id AND n.trust_state='active'
JOIN model_services m USING(node_id,harness,provider,model)
LEFT JOIN catalog_current c USING(node_id,harness)
"""


def rows(db, *, harness=None, node_id=None, buddy_id=None) -> list[dict]:
    from ..service.harness_health import read_health

    params = {key: value for key, value in (("harness", harness), ("node_id", node_id),
                                            ("buddy_id", buddy_id)) if value is not None}
    where = " WHERE " + " AND ".join(f"b.{key}=?" for key in params) if params else ""
    buddies = db.execute(_BUDDIES + where + " ORDER BY b.rowid", tuple(params.values())).fetchall()
    health = {key: read_health(db, key[1], node_id=key[0])
              for key in {(buddy["node_id"], buddy["harness"]) for buddy in buddies}}
    return [_project(buddy, health[buddy["node_id"], buddy["harness"]]) for buddy in buddies]


def get(db, buddy_id) -> dict | None:
    return next(iter(rows(db, buddy_id=buddy_id)), None)
