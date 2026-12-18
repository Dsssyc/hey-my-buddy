"""Board-proven historical Worker sessions, read only.

Native identities come from authoritative receipts alone: this module never
opens a user's native session files and never calls a native harness. The
deletion engine selects proven identities through this same inventory.
"""
from __future__ import annotations

from contextlib import nullcontext
import json

from ...protocol.harness_declarations import HARNESS_DECLARATIONS
from ...protocol.schemas import reject_unknown


def _user_store_harnesses() -> set[str]:
    return {name for name, declaration in HARNESS_DECLARATIONS.items()
            if declaration.session_storage_owner == 'harness-user-store'}


def _completed_codex_turn(result: dict, row) -> dict | None:
    """Older receipts prove root creation through the strict native turn record."""
    turn = result.get('turn')
    if (not isinstance(turn, dict) or turn.get('taskId') != row['task_id']
            or turn.get('attemptId') != row['attempt_id']):
        return None
    provenance = turn.get('provenance')
    if (not isinstance(provenance, dict) or provenance.get('harness') != 'codex'
            or provenance.get('nativeThreadId') != turn.get('sessionId')
            or provenance.get('nativeTurnStarted') is not True
            or provenance.get('nativeTurnCompleted') is not True
            or provenance.get('turnEnd') != 'completed'):
        return None
    return turn


def _inventory(store, harnesses: set[str], task_ids: set[str] | None = None, *, connection=None) -> list[dict]:
    if task_ids is not None and not task_ids:
        return []
    with store.db.read() if connection is None else nullcontext(connection) as snapshot:
        rows = _session_receipts(snapshot, harnesses, task_ids)
    return _created_sessions(rows)


def _session_receipts(connection, harnesses: set[str], task_ids: set[str] | None = None, *,
                      session_ids: set[str] | None = None) -> list[dict]:
    """Read bound native identities within the caller's existing snapshot."""
    rows = []
    filters = ''
    args = [json.dumps(sorted(harnesses))]
    if task_ids is not None:
        filters += ' AND a.task_id IN (SELECT value FROM json_each(?))'
        args.append(json.dumps(sorted(task_ids)))
    if session_ids is not None:
        valid = "CASE WHEN json_valid(a.result_json) THEN a.result_json END"
        filters += (f" AND (json_extract({valid},'$.result.nativeSession.sessionId') IN (SELECT value FROM json_each(?))"
                    f" OR json_extract({valid},'$.result.turn.sessionId') IN (SELECT value FROM json_each(?)))")
        args.extend([json.dumps(sorted(session_ids))] * 2)
    attempts = connection.execute(
        "SELECT a.node_id,a.attempt_id,a.task_id,a.adapter,a.execution_state,a.shutdown_confirmed,a.result_json,a.result_form "
        "FROM attempts a WHERE a.adapter IN (SELECT value FROM json_each(?)) AND a.result_json IS NOT NULL" + filters
        + " ORDER BY a.attempt_id", args
    ).fetchall()
    for row in attempts:
        try:
            receipt = json.loads(row['result_json'])
            if not isinstance(receipt, dict):
                continue
            result = receipt.get('result')
            if not isinstance(result, dict):
                continue
            harness = row['adapter']
            native = result.get('nativeSession')
            checkpoint = result.get('nativeCheckpoint')
            completed_turn = None
            if harness == 'codex' and checkpoint is None and row['result_form'] == 'archived-report-v1':
                completed_turn = _completed_codex_turn(result, row)
            if native is None and completed_turn is not None:
                native = {'harness': 'codex', 'sessionId': completed_turn.get('sessionId'),
                          'captured': True, 'storageOwner': 'harness-user-store',
                          'resumeMode': completed_turn.get('resumeMode'), 'nativeAppVisibility': 'unknown'}
            if not isinstance(native, dict) or native.get('harness') != harness:
                continue
            session_id = native.get('sessionId')
            if not isinstance(session_id, str) or not session_id or not native.get('captured'):
                continue
            if native.get('storageOwner') not in {'harness-user-store', 'hey-my-buddy-micro-task'}:
                continue
            checkpoint_bound = (isinstance(checkpoint, dict) and checkpoint.get('version') == 1
                and checkpoint.get('sessionId') == session_id
                and checkpoint.get('taskId') == row['task_id']
                and checkpoint.get('attemptId') == row['attempt_id'])
            if not checkpoint_bound and (completed_turn is None or completed_turn.get('sessionId') != session_id):
                continue
            mode = native.get('resumeMode')
            if mode not in {'initial', 'reconstructed-new-session', 'native-session'}:
                continue
            rows.append({'nodeId': row['node_id'], 'harness': harness, 'taskId': row['task_id'], 'attemptId': row['attempt_id'],
                         'sessionId': session_id, 'shutdownConfirmed': bool(row['shutdown_confirmed']),
                         'executionState': row['execution_state'], 'resumeMode': mode,
                         'storageOwner': native['storageOwner'],
                         'nativeAppVisibility': native.get('nativeAppVisibility')})
        except (TypeError, ValueError, KeyError):
            continue
    return rows


def _created_sessions(rows):
    rows = [row for row in rows if row['executionState'] == 'finished' and row['shutdownConfirmed']]
    created = {(row['nodeId'], row['harness'], row['taskId'], row['sessionId']) for row in rows
               if row['resumeMode'] in {'initial','reconstructed-new-session'}}
    threads = {}
    for row in rows:
        key = (row['nodeId'], row['harness'], row['taskId'], row['sessionId'])
        if key not in created:
            continue
        if key not in threads:
            threads[key] = {**row,'attemptIds':[]}
        threads[key]['attemptIds'].append(row['attemptId'])
    return list(threads.values())


def session_references(connection, session_keys: set[tuple[str, str, str]]) -> list[dict]:
    """Exact user-store references, including interrupted turns without a receipt.

    Preparing a native continuation writes previous_session_id before its
    execution returns a result receipt. That pending continuation retains the
    thread even if its execution has not produced a native receipt yet.
    """
    harnesses = _user_store_harnesses()
    session_keys = {(node_id, harness, session_id) for node_id, harness, session_id in session_keys if harness in harnesses}
    if not session_keys:
        return []
    harnesses = {harness for _, harness, _ in session_keys}
    session_ids = {session_id for _, _, session_id in session_keys}
    references = [row for row in _session_receipts(connection, harnesses, session_ids=session_ids)
                  if row['storageOwner'] == 'harness-user-store'
                  and (row['nodeId'], row['harness'], row['sessionId']) in session_keys]
    for row in connection.execute(
            'SELECT a.node_id,a.adapter,t.run_id,t.previous_session_id FROM workflow_turns t'
            ' JOIN attempts a ON a.attempt_id=t.attempt_id'
            " WHERE a.result_json IS NULL AND t.resume_mode='native-session'"
            " AND (a.node_id,a.adapter,t.previous_session_id) IN ("
            "SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]') FROM json_each(?))",
            (json.dumps(sorted(session_keys)),)):
        references.append({'nodeId': row['node_id'], 'taskId': row['run_id'], 'harness': row['adapter'], 'sessionId': row['previous_session_id']})
    return references


def deletable_sessions(store, task_ids: set[str], *, connection=None) -> list[dict]:
    """Proven created sessions in the harness user store for execution task IDs.

    Return the inventory records, including task/attempt bindings. Private-root
    sessions are removed with their root by the deletion engine.
    """
    return [row for row in _inventory(store, _user_store_harnesses(), task_ids, connection=connection)
            if row['storageOwner'] == 'harness-user-store']


def handle(store, params: dict) -> dict:
    reject_unknown(params, set(), 'worker.sessions')
    harnesses = _user_store_harnesses()
    rows = _inventory(store, harnesses)
    return {'harnesses': sorted(harnesses), 'sessions': rows, 'count': len(rows)}
