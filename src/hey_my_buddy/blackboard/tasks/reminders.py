"""Durable execution reminders and their deadline-driven service scheduler."""
from __future__ import annotations

from datetime import datetime
import threading

from ...errors import BoardError
from ...protocol.schemas import CODING_HARNESSES


def _seconds(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def view(row) -> dict:
    return {
        'reminderId': row['reminder_id'], 'kind': 'native-silence',
        'attemptId': row['attempt_id'], 'runId': row['task_id'],
        'elapsedSeconds': max(0.0, _seconds(row['created_at']) - _seconds(row['started_at'])),
        'lastNativeEventAt': row['last_native_event_at'],
        'toolInProgress': bool(row['tool_in_progress']), 'createdAt': row['created_at'],
    }


def _native_at(connection, attempt_id: str, activity: dict | None) -> str | None:
    if activity is None:
        return None
    timestamp = activity.get('lastNativeActivityAt')
    if timestamp is not None:
        return timestamp
    if not activity.get('eventSeq'):
        # Phase observations (including sending a prompt) do not prove that a
        # native event occurred. Native ordinals start above zero.
        return None
    # Sequence-only native receipts are valid at the activity boundary. Their
    # service receipt time is the available timestamp, never a lease heartbeat.
    return activity.get('observedAt') or connection.execute(
        'SELECT updated_at FROM attempt_activity WHERE attempt_id=?', (attempt_id,)).fetchone()[0]


def status(connection, attempt, activity: dict | None) -> dict:
    """Current warnings belong only to the selected, still unresolved execution."""
    native_at = _native_at(connection, attempt['attempt_id'], activity)
    active = attempt['execution_state'] not in ('finalizing', 'finished') and attempt['result_json'] is None
    silence_at = native_at or attempt['started_at']
    stuck = active and connection.execute(
        'SELECT 1 FROM attempt_reminders WHERE attempt_id=? AND silence_started_at=?',
        (attempt['attempt_id'], silence_at),
    ).fetchone() is not None
    return {
        'possiblyStuck': stuck,
        'lastNativeEventAt': native_at,
        'toolInProgress': (activity or {}).get('phase') == 'tool-running',
    }


def collect(store) -> float | None:
    """Record all due reminders atomically; return seconds to the next deadline.

    Only unreported native silence has a deadline. Native activity, claims, results and
    settings changes already notify the store condition and re-arm this schedule.
    """
    now = store.now()
    instant = _seconds(now)
    with store.db.read() as connection:
        delay, due = _scan(store, connection, now, instant, record=False)
    if not due:
        return delay
    # A result, native event or another scheduler may have changed the deadline
    # after the read transaction. Recompute under the writer lock before insert.
    with store.db.write() as connection:
        delay, changed = _scan(store, connection, now, instant, record=True)
        head = store._head_of(connection) if changed else None
    if changed:
        store._notify(head)
    return delay


def _scan(store, connection, now: str, instant: float, *, record: bool) -> tuple[float | None, bool]:
    delay = None
    changed = False
    silence_seconds = connection.execute('SELECT silence_seconds FROM reminder_settings WHERE id=1').fetchone()[0]
    attempts = connection.execute(
        "SELECT a.attempt_id, a.task_id, a.adapter, a.started_at FROM attempts a JOIN tasks t ON t.task_id=a.task_id"
        " WHERE a.execution_state IN ('starting','executing','uncertain')"
        " AND NOT EXISTS (SELECT 1 FROM attempt_dispatches d WHERE d.attempt_id=a.attempt_id"
        " AND d.dispatch_state IN ('preparing-input','pending-unstarted','busy-backoff'))"
        " AND a.result_json IS NULL AND t.active_attempt_id=a.attempt_id"
    ).fetchall()
    for attempt in attempts:
        if attempt['adapter'] not in CODING_HARNESSES:
            continue
        attempt_id = attempt['attempt_id']
        activity = store._activity_latest(connection, attempt_id)
        native_at = _native_at(connection, attempt_id, activity)
        silence_at = native_at or attempt['started_at']
        if connection.execute(
            'SELECT 1 FROM attempt_reminders WHERE attempt_id=? AND silence_started_at=?',
            (attempt_id, silence_at),
        ).fetchone() is not None:
            continue
        remaining = _seconds(silence_at) + silence_seconds - instant
        if remaining > 0:
            delay = remaining if delay is None else min(delay, remaining)
            continue
        if not record:
            return delay, True
        changed = True
        tool = (activity or {}).get('phase') == 'tool-running'
        cursor = connection.execute(
            'INSERT INTO attempt_reminders(attempt_id,silence_started_at,last_native_event_at,'
            'tool_in_progress,created_at) VALUES(?,?,?,?,?)',
            (attempt_id, silence_at, native_at, int(tool), now),
        )
        row = connection.execute(
            'SELECT r.*, a.task_id, a.started_at FROM attempt_reminders r'
            ' JOIN attempts a ON a.attempt_id=r.attempt_id WHERE r.reminder_id=?',
            (cursor.lastrowid,),
        ).fetchone()
        task_id = attempt['task_id']
        revision = connection.execute(
            'UPDATE tasks SET revision=revision+1,updated_at=? WHERE task_id=? RETURNING revision',
            (now, task_id),
        ).fetchone()[0]
        store._append_event(connection, 'attempt.reminder', task_id=task_id,
                            attempt_id=attempt_id, revision=revision, payload=view(row))
    return delay, changed


def pending(connection, task):
    """The selected execution's next undelivered reminder, for either observer."""
    return connection.execute(
        'SELECT r.*, a.task_id, a.started_at, e.seq AS event_seq FROM tasks t'
        ' JOIN attempts a ON a.attempt_id=COALESCE(t.active_attempt_id,t.selected_attempt_id)'
        ' JOIN attempt_reminders r ON r.attempt_id=a.attempt_id'
        " JOIN events e ON e.task_id=t.task_id AND e.kind='attempt.reminder' AND e.attempt_id=r.attempt_id"
        " AND json_extract(e.payload_json,'$.reminderId')=r.reminder_id"
        " WHERE t.task_id=? AND a.execution_state NOT IN ('finalizing','finished') AND a.result_json IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM attempt_dispatches d WHERE d.attempt_id=a.attempt_id"
        " AND d.dispatch_state IN ('preparing-input','pending-unstarted','busy-backoff'))"
        ' AND r.delivery_id IS NULL ORDER BY r.reminder_id LIMIT 1',
        (task['task_id'],),
    ).fetchone()


def receipt(connection, task_id: str, delivery_id: str) -> dict | None:
    delivered = connection.execute(
        'SELECT r.*, a.task_id, a.started_at FROM attempt_reminders r'
        ' JOIN attempts a ON a.attempt_id=r.attempt_id WHERE r.delivery_id=?',
        (delivery_id,),
    ).fetchone()
    if delivered is None:
        return None
    if delivered['task_id'] != task_id:
        raise BoardError('CONFLICT', 'reminderWaitId belongs to a different run')
    return view(delivered)


def consume(connection, task, delivery_id: str) -> dict | None:
    """Claim a pending reminder after checking receipts in the same transaction."""
    row = pending(connection, task)
    if row is None:
        return None
    connection.execute('UPDATE attempt_reminders SET delivery_id=? WHERE reminder_id=?',
                       (delivery_id, row['reminder_id']))
    return view(row)


class Scheduler:
    def __init__(self, store):
        self.store = store
        self.thread = threading.Thread(target=self.run, name='hey-my-buddy-reminders', daemon=True)

    def run(self):
        try:
            while True:
                with self.store._condition:
                    if self.store._wait_stopped:
                        return
                    head = self.store._head
                delay = collect(self.store)
                with self.store._condition:
                    self.store._condition.wait_for(
                        lambda: self.store._wait_stopped or self.store._head != head, timeout=delay,
                    )
        except Exception as error:
            # A failed reminder writer is a service persistence failure, not a
            # reason to silently lose warnings or to stop any execution.
            self.store.persistence_error = f'Reminder scheduler: {type(error).__name__}: {error}'
