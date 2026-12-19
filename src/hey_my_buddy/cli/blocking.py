"""Host blocking calls over one read-only topic subscription on BuddyControl."""
from __future__ import annotations

from pathlib import Path
import time
import uuid
from typing import Any, Callable

from ..protocol.requests import AwaitRequest, dump_request, parse_request
from ..protocol.transport import ServiceError, _call_service, _open_wait_session
from ..protocol.awaiting import message_kind, shutdown_confirmed as _shutdown_confirmed

UPGRADE_HANDOVER_POLL_SECONDS = 0.2
CAPACITY_BACKOFF_SECONDS = 0.05


class WaitAbandoned(RuntimeError):
    """The client stopped waiting; the durable micro task is untouched."""

    def __init__(self, run_id: str):
        super().__init__("The blocking wait was abandoned; the durable run was not cancelled")
        self.run_id = run_id


def _actions(run: dict) -> list[str]:
    actions = run.get("actions")
    if actions is None and isinstance(run.get("workflow"), dict):
        actions = run["workflow"].get("actions")
    if not isinstance(actions, list) or not all(isinstance(action, str) for action in actions):
        raise ServiceError("INVALID_RESPONSE", "The service omitted the run's current actions")
    return actions


def _view(run: dict, *, outcome: str, started: float, wait_seconds: int,
          clock: Callable[[], float], result: Any = None, error: dict | None = None,
          reminder: dict | None = None) -> dict:
    workflow = run.get("workflow") or {}
    request = run.get("activeRequest") or {}
    request_id = request.get("requestId") or workflow.get("activeRequestId")
    artifact_id = run.get("artifactId") or run.get("finalArtifactId") or workflow.get("finalArtifactId")
    if artifact_id is None and isinstance(result, dict):
        artifact_id = result.get("artifactId") or result.get("finalArtifactId")
    view = {
        "runId": run.get("runId"),
        "status": run.get("state"),
        "workflowState": run.get("workflowState"),
        "outcome": outcome,
        "actions": _actions(run),
        "waitedSeconds": round(max(clock() - started, 0.0), 1),
        "waitSeconds": wait_seconds,
        "timedOut": outcome == "wait-timeout",
        "shutdownConfirmed": _shutdown_confirmed(run),
    }
    if request_id and run.get("workflowState") == "awaiting-host":
        view["requestId"] = request_id
    if artifact_id:
        view["artifactId"] = artifact_id
    if run.get("workflowShutdown") is not None:
        view["shutdown"] = run["workflowShutdown"]
    for key in ("executionIssues", "serviceIssues", "queueReason", "routing", "reminder", "inputFailure",
                'checkout', 'unsealedChanges'):
        if key in run:
            view[key] = run[key]
    if run.get("providerRejection") is not None:
        view["providerRejection"] = run["providerRejection"]
    activity = run.get("activity")
    if isinstance(activity, dict) and outcome in ("wait-timeout", "expected-duration", "native-silence", "issue", "paused"):
        view["activity"] = {key: activity[key] for key in (
            "phase", "observedAt", "lastNativeActivityAt", "lastToolActivityAt", "toolName", "counts", "waitingReason",
        ) if key in activity}
    if isinstance(run.get('pause'), dict):
        view['pause'] = run['pause']
    selected = run.get("selectedAttempt")
    if isinstance(selected, dict) and "issues" in selected:
        view["selectedAttempt"] = {"issues": selected["issues"]}
    if result is not None:
        view["result"] = result
    if error is not None:
        view["error"] = error
    if reminder is not None:
        view["reminder"] = reminder
    return view


def _read_result(run: dict, *, service: Callable[..., dict], state_dir: Path) -> Any:
    if not run.get("resultAvailable"):
        return None
    full = service("task_result", {"runId": run["runId"]}, state_dir)
    result = full.get("result")
    if isinstance(result, dict):
        # Execution report is retained as delivered. The service's get path
        # carries fixed artifacts and audit when the Host needs them.
        return result
    return result


def _workflow_facts(run: dict, *, service: Callable[..., dict], state_dir: Path) -> dict:
    """Read the authoritative response id and actions once at a return boundary."""
    if run.get("workflowState") is None:
        return run
    view = service("workflow_get", {"runId": run["runId"], "includeUnsettled": True}, state_dir)
    return {**run, **{key: view[key] for key in ('checkout', 'unsealedChanges') if key in view},
            "workflowState": view["state"], "actions": view["actions"],
            "unsettledRuns": view.get("unsettledRuns"),
            "artifactId": view.get("finalArtifactId"), "activeRequest": view.get("activeRequest")}


def _upgrade_handover(state_dir: Path, deadline: float, clock: Callable[[], float]) -> bool:
    remaining = deadline - clock()
    if remaining <= 0 or not (state_dir / "upgrade.json").exists():
        return False
    time.sleep(min(UPGRADE_HANDOVER_POLL_SECONDS, remaining))
    return True


def _with_credential(params: dict, credential: str | None) -> dict:
    return {**params, "credential": credential} if credential is not None else dict(params)


def await_run(
    params: dict | AwaitRequest,
    state_dir: Path,
    clock: Callable[[], float] = time.monotonic,
    service: Callable[..., dict] = _call_service,
    *,
    credential: str | None = None,
) -> dict:
    """Wait for one admitted run over one read-only topic subscription."""
    request = params if isinstance(params, AwaitRequest) else parse_request("await", params)
    run_id, wait_seconds = request.runId, request.waitSeconds
    started = clock()
    deadline = started + wait_seconds
    reminder_wait_id = uuid.uuid4().hex
    use_session = service is _call_service
    session = None
    subscribed = False
    run: dict | None = None

    def close_session() -> None:
        nonlocal session, subscribed
        if session is not None:
            session.close()
            session = None
        subscribed = False

    def call_op(operation: str, payload: dict) -> dict:
        wired = _with_credential(payload, credential)
        if session is not None:
            return session.call(operation, wired)
        return service(operation, wired, state_dir)

    def ensure_session():
        nonlocal session
        if not use_session or session is not None:
            return
        remaining = deadline - clock()
        opened = _open_wait_session(state_dir, timeout=max(0.05, remaining) if remaining > 0 else None)
        opened.__enter__()
        session = opened

    def observe_once() -> dict:
        return call_op("task_observe", {"runId": run_id, "reminderWaitId": reminder_wait_id})

    def finish(view: dict) -> dict:
        if run.get("workflowState") is None or "error" in view:
            return view
        if "unsettledRuns" in run:
            reminder = run["unsettledRuns"]
        else:
            try:
                reminder = call_op("workflow_get", {"runId": run_id, "includeUnsettled": True}).get("unsettledRuns")
            except ServiceError as error:
                return {**view, "error": error.payload()}
        if reminder is not None:
            view["unsettledRuns"] = reminder
        return view

    try:
        while True:
            try:
                ensure_session()
                if subscribed and session is not None:
                    session.prepare_read()
                run = observe_once()
            except ServiceError as error:
                if error.code == "C_TWO_CALL_CAPACITY_EXCEEDED":
                    remaining = deadline - clock()
                    if remaining > 0:
                        if subscribed and session is not None:
                            session.wait_wake(min(CAPACITY_BACKOFF_SECONDS, remaining), clock=clock)
                        else:
                            time.sleep(min(CAPACITY_BACKOFF_SECONDS, remaining))
                        continue
                close_session()
                if _upgrade_handover(state_dir, deadline, clock):
                    continue
                if run is None:
                    raise
                return _view(run, outcome="unavailable", started=started,
                             wait_seconds=wait_seconds, clock=clock, error=error.payload())

            reminder = run.get("reminder")
            kind = message_kind(run)
            if kind == "issue":
                return finish(_view(run, outcome="issue", started=started, wait_seconds=wait_seconds, clock=clock))
            if isinstance(reminder, dict):
                return finish(_view(run, outcome=reminder["kind"], started=started,
                             wait_seconds=wait_seconds, clock=clock, reminder=reminder))
            if kind == "paused":
                return finish(_view(run, outcome="paused", started=started,
                             wait_seconds=wait_seconds, clock=clock))
            if kind == "waiting-host":
                try:
                    run = _workflow_facts(run, service=lambda op, p, _d: call_op(op, p), state_dir=state_dir)
                except ServiceError as error:
                    return _view(run, outcome="unavailable", started=started,
                                 wait_seconds=wait_seconds, clock=clock,
                                 error=error.payload())
                if run["workflowState"] != "awaiting-host":
                    continue
                result = None
                if run.get("resultAvailable"):
                    try:
                        result = _read_result(run, service=lambda op, p, _d: call_op(op, p), state_dir=state_dir)
                    except ServiceError as error:
                        return _view(run, outcome="waiting-host", started=started,
                                     wait_seconds=wait_seconds, clock=clock,
                                     error=error.payload())
                return finish(_view(run, outcome="waiting-host", started=started,
                             wait_seconds=wait_seconds, clock=clock, result=result))
            if kind is not None:
                break
            remaining = deadline - clock()
            if remaining <= 0:
                return finish(_view(run, outcome="wait-timeout", started=started,
                             wait_seconds=wait_seconds, clock=clock))
            if use_session:
                assert session is not None
                try:
                    if not subscribed:
                        session.subscribe()
                        subscribed = True
                        # Mandatory post-READY re-check so a change between the
                        # initial observation and subscription READY is never lost.
                        continue
                    session.wait_wake(remaining, clock=clock)
                except ServiceError as error:
                    if error.code == "C_TWO_CALL_CAPACITY_EXCEEDED":
                        remaining = deadline - clock()
                        if remaining > 0:
                            time.sleep(min(CAPACITY_BACKOFF_SECONDS, remaining))
                            continue
                    close_session()
                    if _upgrade_handover(state_dir, deadline, clock):
                        continue
                    return _view(run, outcome="unavailable", started=started,
                                 wait_seconds=wait_seconds, clock=clock,
                                 error=error.payload())

        assert run is not None
        if not run.get("resultAvailable"):
            try:
                run = _workflow_facts(run, service=lambda op, p, _d: call_op(op, p), state_dir=state_dir)
            except ServiceError as error:
                return _view(run, outcome="unavailable", started=started,
                             wait_seconds=wait_seconds, clock=clock,
                             error=error.payload())
            if run.get("workflowState") in ("interrupted", "cancelled"):
                return finish(_view(run, outcome=run["workflowState"], started=started,
                                    wait_seconds=wait_seconds, clock=clock))
            return _view(run, outcome="result-unavailable", started=started,
                         wait_seconds=wait_seconds, clock=clock,
                         error={"code": "RESULT_NOT_AVAILABLE", "message": "No persisted execution result is available"})
        try:
            run = _workflow_facts(run, service=lambda op, p, _d: call_op(op, p), state_dir=state_dir)
            result = _read_result(run, service=lambda op, p, _d: call_op(op, p), state_dir=state_dir)
        except ServiceError as error:
            return _view(run, outcome="result-unavailable", started=started,
                         wait_seconds=wait_seconds, clock=clock,
                         error=error.payload())
        if result is None:
            return _view(run, outcome="result-unavailable", started=started,
                         wait_seconds=wait_seconds, clock=clock,
                         error={"code": "RESULT_NOT_AVAILABLE", "message": "The persisted result has no payload"})
        return finish(_view(run, outcome=run.get("workflowState") or run.get("state", "unknown"),
                     started=started, wait_seconds=wait_seconds, clock=clock, result=result))
    except KeyboardInterrupt:
        raise WaitAbandoned(run_id) from None
    finally:
        close_session()
