"""The service's single receipt-first settlement path after execution death."""
from __future__ import annotations

from datetime import datetime, timezone

from ...errors import BoardError


def read_identity(connection, attempt_id: str) -> dict | None:
    row = connection.execute('SELECT * FROM attempt_process_identities WHERE attempt_id=?', (attempt_id,)).fetchone()
    if row is None:
        return None
    if row['job_name'] is not None:
        return {'pid': row['root_pid'], 'startedAt': row['root_started_at'], 'jobName': row['job_name']}
    return {'bootId': row['boot_id'], 'pid': row['root_pid'], 'startedAt': row['root_started_at'],
            'jobName': None}


def record_identity(connection, attempt_id: str, record: dict) -> None:
    previous = read_identity(connection, attempt_id)
    if previous is not None:
        if previous != record:
            raise BoardError('CONFLICT', 'An execution process identity is immutable', attemptId=attempt_id)
        return
    connection.execute('INSERT INTO attempt_process_identities VALUES(?,?,?,?,?)',
                       (attempt_id, record.get('bootId'), record['pid'], record['startedAt'],
                        record.get('jobName')))


def attempt_private_adapter(attempt) -> str:
    return attempt['model_harness'] if attempt['adapter'] == 'decision' else attempt['adapter']


def _stop_reason(attempt):
    if attempt['force_reason'] is not None:
        return attempt['force_reason']
    if attempt['stop_purpose'] == 'pause':
        return 'pause'
    if attempt['stop_purpose'] == 'end':
        return 'console-stop'
    initiator, deadline = attempt['stop_initiator'], attempt['grace_deadline']
    if deadline and initiator in ('host', 'lead'):
        if datetime.now(timezone.utc) >= datetime.fromisoformat(deadline):
            return 'grace-expired'
        return 'forced-stop'
    return {'console': 'console-stop', 'service': 'service-stop', 'unknown': 'unknown-stop'}.get(initiator,
                                                                                             'forced-stop')


def recover(board, *, attempt_id: str, stopped_evidence: dict) -> list[dict]:
    """Settle a node's proof that a cancelled execution never started."""
    with board.db.read() as connection:
        attempt = board._attempt_row(connection, attempt_id)
        if attempt["shutdown_confirmed"]:
            return []
        if stopped_evidence.get("kind") != "execution-node" or stopped_evidence.get("status") != "tombstoned":
            raise BoardError("NODE_STOP_BINDING", "A started attempt requires the execution node's archive")
    node_owner_stop = (stopped_evidence.get('stopInitiator') == 'node-owner'
                       and stopped_evidence.get('terminationReason') == 'node-owner-stop')
    if attempt['stop_purpose'] == 'pause' and not node_owner_stop:
        return [board.release_execution(attempt_id, reason='execution-process-not-created',
                                        stop_evidence=stopped_evidence)]

    # The settlement transaction validates the node's complete binding and
    # adopts its stop fact with the cancelled result.
    reason = 'node-owner-stop' if node_owner_stop else _stop_reason(attempt)
    report = {"attemptId": attempt_id, "status": "cancelled", "shutdownConfirmed": True,
              "result": {"interruptionEvidence": {"kind": stopped_evidence["execution"]}},
              "artifacts": [], "error": "Execution stopped before process creation",
              "terminationReason": reason, "logPaths": {}, "runtimeIdentity": attempt["runtime_identity"]}
    return [board.execution_result(report, stop_evidence=stopped_evidence)]
