"""The service's single receipt-first settlement path after execution death."""
from __future__ import annotations

from datetime import datetime, timezone

from ...errors import BoardError
from ..store.db import local_node_id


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


def _reserve(board, snapshot, identity, kind):
    with board.db.write() as connection:
        attempt = board._attempt_row(connection, snapshot['attempt_id'])
        if (attempt['shutdown_confirmed']
                or (attempt['execution_state'] == 'finished' and attempt['result_json'] is None)
                or read_identity(connection, attempt['attempt_id']) != identity):
            return False
        if attempt['result_json'] is None:
            board._require_effective_attempt(connection, attempt)
        elif not board.shutdown_needs_settlement(connection, attempt):
            return False
        # A retry may gain stronger native-stop evidence before it has a result.
        # The interruption record and the eventual result must name that same fact.
        connection.execute("INSERT INTO attempt_interruptions(attempt_id,evidence_kind,state,seal_error)"
                           " VALUES(?,?,'sealing',NULL)"
                           " ON CONFLICT(attempt_id) DO UPDATE SET evidence_kind=excluded.evidence_kind",
                           (attempt['attempt_id'], kind))
    return True


def _partial_result(board, attempt, identity, kind, *, confirmed):
    if not _reserve(board, attempt, identity, kind):
        return None
    result = {'interruptionEvidence': {'kind': kind},
              'partialOutput': {'reason': 'interrupted', 'verified': False, 'final': False}}
    if not confirmed:
        return result
    try:
        seal = board.workflow.seal_interrupted_turn(attempt['attempt_id'])
        if seal is not None:
            result['partialWorkspaceSeal'] = seal
    except (BoardError, OSError) as error:
        detail = f'{error.code}: {error.message}' if isinstance(error, BoardError) else f'{type(error).__name__}: {error}'
        if isinstance(error, BoardError) and error.code in ('WORKSPACE_SCOPE_VIOLATION', 'WORKSPACE_CHANGED'):
            result['workspaceSealError'] = detail
        else:
            with board.db.write() as connection:
                row = connection.execute('SELECT seal_error FROM attempt_interruptions WHERE attempt_id=?',
                                         (attempt['attempt_id'],)).fetchone()
                connection.execute('UPDATE attempt_interruptions SET seal_error=? WHERE attempt_id=?',
                                   (detail, attempt['attempt_id']))
                if row['seal_error'] != detail:
                    board._append_event(connection, 'attempt.interruption_seal_pending', task_id=attempt['task_id'],
                                        attempt_id=attempt['attempt_id'], payload={'error': detail, 'evidence': kind})
                head = board._head_of(connection)
            board._notify(head)
            return None
    result.update(board.workflow.interrupted_native_facts(attempt['attempt_id']))
    return result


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
    """Settle a Node-proven stop without a delivered archive."""
    with board.db.read() as connection:
        attempt = board._attempt_row(connection, attempt_id)
        if (attempt["node_id"] != local_node_id(connection)
                or stopped_evidence["nodeId"] != attempt["node_id"]
                or stopped_evidence["generation"] != attempt["generation"]
                or stopped_evidence["kind"] != "execution-node"):
            raise BoardError("NODE_STOP_BINDING", "Stop evidence does not belong to this local execution")
        if attempt["shutdown_confirmed"]:
            return []
        identity = read_identity(connection, attempt_id)
    status = stopped_evidence["status"]
    if status == "tombstoned" and attempt['stop_purpose'] == 'pause':
        return [board.release_execution(attempt_id, reason='execution-process-not-created',
                                        stop_evidence=stopped_evidence)]
    cancelled = status in ("cancelled", "tombstoned")
    reason = _stop_reason(attempt) if cancelled else "interrupted"
    kind = "boot-changed" if stopped_evidence["execution"] == "boot-changed" else "identity-absent"
    partial = _partial_result(board, attempt, identity, kind, confirmed=status != "tombstoned")
    if partial is None:
        return []
    partial["partialOutput"]["reason"] = reason
    refusal = stopped_evidence.get('receiptRejection')
    if refusal:
        partial['receiptRejection'] = refusal
    error = (f"Execution result refused: {refusal['code']}: {refusal['message']}" if refusal else
             "Execution stopped before result delivery" if cancelled else
             partial.get("workspaceSealError", "Execution was interrupted"))
    report = {"attemptId": attempt_id, "status": "cancelled" if cancelled else "failed",
              "result": partial, "shutdownConfirmed": True, "artifacts": [],
              "error": error,
              "exitCode": stopped_evidence.get("exitCode"), "terminationReason": reason,
              "logPaths": {}, "runtimeIdentity": attempt["runtime_identity"]}
    return [board.execution_result(report, stop_evidence=stopped_evidence)]
