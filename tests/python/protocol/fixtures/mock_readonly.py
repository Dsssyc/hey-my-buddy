"""Deterministic in-process native review fixture; never calls a model."""
from __future__ import annotations

from types import SimpleNamespace
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

from blackboard.routing.fixtures.router_tool_receipt import tool_receipt
from hey_my_buddy.buddy.roles.router_input import verify as verify_frozen_input
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_files import read_snapshot


def prepare_input(manifest, directory, *, state_dir):
    from hey_my_buddy.buddy.roles.router_input import digest
    root = directory / "mock-frozen-input"
    native_path(root).mkdir(mode=0o700, parents=True)
    native_path(root / "input.txt").write_text("private service-protocol fixture\n", encoding="utf-8", newline="\n")
    return root, digest(root)


def verify_input(manifest, root, expected, *, state_dir):
    result = verify_frozen_input(None, root, expected, state_dir=state_dir)
    result["manifestSha256"] = (manifest or {}).get("manifestSha256")
    return result


def install(testcase, *, path=None, **options):
    """Install an offline native review fixture only within this test process."""
    from hey_my_buddy.buddy.harnesses.dsh.adapter import DshAdapter
    testcase._readonly_fixture = Path(path) if path is not None else Path(__file__).resolve()
    testcase._readonly_options = options
    if getattr(testcase, "_readonly_installed", False):
        testcase.readonly_start.reset_mock()
        testcase.input_prepare.reset_mock()
        testcase.input_verify.reset_mock()
        return
    testcase._readonly_installed = True
    testcase.readonly_start = testcase.enterContext(patch(
        "hey_my_buddy.buddy.roles.run_execution.start_review", autospec=True,
        side_effect=lambda harness, context, request: start(
            harness, context, request, testcase._readonly_fixture, testcase._readonly_options),
    ))
    testcase.enterContext(patch.object(DshAdapter, "available", side_effect=lambda: (
        testcase._readonly_fixture.is_file(), "mock fixture missing")))
    testcase.input_prepare = testcase.enterContext(patch(
        "hey_my_buddy.buddy.roles.router_input.prepare", side_effect=prepare_input))
    testcase.input_verify = testcase.enterContext(patch(
        "hey_my_buddy.buddy.roles.router_input.verify", side_effect=verify_input))


def _answer(document, options, mode):
    buddies = document["buddies"]
    chosen = options.get("buddy_id") or buddies[0]["buddyId"]
    preferred = chosen
    evidence = []
    if options.get("evidence") == "foreign":
        evidence = [{"kind": "preference", "ref": "preference-not-supplied"}]
    if mode in ("abstain", "abstain_with_evidence"):
        chosen = None
        evidence = [{"kind": "file", "ref": "input.txt"}] if mode == "abstain_with_evidence" else []
    if mode == "out_of_candidate":
        chosen = "dsh:not-a-candidate:model:off"
    answer = {"domainNodeId": None, "taskType": "change", "buddyId": chosen, "note": f"mock select chose {chosen}", "evidence": evidence}
    if (document.get("exploration") or {}).get("quota") is True:
        # A quota-carrying routing answers with its preferred buddy kept.
        answer["preferredBuddyId"] = preferred
    if mode == "answer_error":
        return {"unexpected": True}
    if mode == "answer_extra":
        answer["policyCheck"] = {"hardConstraints": {"harness": "invented"}}
    elif mode == "answer_bad_evidence":
        answer["evidence"] = ["invalid-reference"]
    elif mode == "answer_escape":
        answer["evidence"] = [{"kind": "file", "ref": "../secret"}]
    return answer


_END = {"error": ("call-timeout", 1), "protocol_error": ("invalid-native-result", 1),
        "not_responding": ("router-not-responding", 1)}


def start(harness, context, request, fixture, options):
    """Freeze the production review request and return its direct native result."""
    from hey_my_buddy.buddy.harnesses.run_contract import (
        CheckedBuddy, CheckedValue, NativeIdentity, ResultBuddy, RunEnd, RunIdentity, RunResult, RunValue, StopEvidence, StopLayer)
    from hey_my_buddy.buddy.roles import run_execution
    from hey_my_buddy.private_dirs import context_root, ensure_private_dir

    assert context.turn is None and context.agent_credential is None
    assert context.cwd == request.cwd
    assert request.output_schema is None
    identity = RunIdentity(task_id=context.task_id, attempt_id=context.attempt_id,
                           generation=context.generation, invocation_id=uuid.uuid4().hex)
    private = ensure_private_dir(context_root(context, harness) / ("review-" + identity.invocation_id))
    control = {
        "operation": "review", "harness": harness, "privateRoot": str(private),
        "stateDir": context.environment["HMB_STATE_DIR"],
        "sessionRecordPath": context.session_record_path,
        "directory": str(context.directory), "executionLiveFile": str(context.directory / "execution-live.json"),
        "nativeRoot": str(ensure_private_dir(context_root(context, harness) / "review-native")),
        "cwd": request.cwd, "timeoutSeconds": None,
        "taskId": context.task_id, "attemptId": context.attempt_id, "generation": context.generation,
        "invocationId": identity.invocation_id,
        "spec": {key: context.spec[key] for key in ("provider", "model", "effort")},
        "snapshot": context.decision_input["snapshot"],
        "inputSha256": context.decision_input["inputSha256"],
        "readOnlyRequest": {"prompt": request.prompt, "outputSchema": request.output_schema,
                            "captureEvidence": request.capture_evidence},
    }
    built_request, *_ = run_execution.review_request(control, SimpleNamespace(prepare_run_services=None))
    handle = run_execution.InlineRunHandle(control, identity)
    handle.request = built_request
    handle.model_response_wait = context.model_response_wait
    mode = options.get("mode", "select_first")
    if mode == "sleep":
        def wait_for_stop():
            handle.cancelled.wait(float(options.get("sleep", "30")))
            handle.exit_code = 1
            handle.done.set()
        handle.thread = threading.Thread(target=wait_for_stop, daemon=True)
        handle.thread.start()
        return handle
    if mode == "input_changed":
        native_path(Path(control["cwd"]) / "input.txt").write_text("mutated input\n", encoding="utf-8", newline="\n")
    if mode == "malformed":
        handle.result = RunResult(
            identity=built_request.identity, harness=harness,
            end=RunEnd(status="error", reason_code="invalid-native-result"),
            stop_evidence=StopEvidence(native=StopLayer(group_state="unknown")),
        )
        handle.verdict = {"stopReason": None, "elapsedMs": 200}
        handle.exit_code = 1
    elif mode not in ("no_output", "string_shutdown"):
        snapshot = context.decision_input["snapshot"]
        frozen = read_snapshot(Path(control["stateDir"]), snapshot["namespace"], snapshot["owner"],
                               snapshot["reference"], round=snapshot["round"])
        from hey_my_buddy.errors import BoardError
        from hey_my_buddy.protocol.router_selection import validate_answer

        try:
            parsed = validate_answer(_answer(frozen, options, mode), frozen)
        except BoardError as failure:
            value = RunValue(schema_status="invalid", rejection_code=failure.code,
                             rejection_bound=failure.details.get("bound"))
        else:
            value = RunValue(schema_status="valid", parsed=parsed, call_id="fixture-submission")
        reason_code, exit_code = _END.get(mode, (None, 0))
        binding = {"harness": harness, "taskId": context.task_id,
                   "attemptId": context.attempt_id, "generation": context.generation}
        handle.result = RunResult(
            identity=built_request.identity, harness=harness,
            end=RunEnd(status="error" if mode in _END else "ok", reason_code=reason_code,
                       native_exit_code=exit_code), model_responded=mode != "not_responding",
            buddy=ResultBuddy(requested=built_request.buddy, checked=CheckedBuddy(
                provider=CheckedValue(value=context.spec["provider"]),
                model=CheckedValue(value=context.spec["model"]), effort=CheckedValue(value=context.spec["effort"]))),
            native_identity=NativeIdentity(session_id="mock-native"),
            value=None if mode in _END else value,
            tool_evidence=tool_receipt(binding, 0 if value.schema_status == "valid" else 1,
                                       state_dir=Path(built_request.private_state.state_dir),
                                       native_identity={"sessionId": "mock-native"},
                                       decision_submission=value.schema_status == "valid")["toolEvidence"],
            stop_evidence=StopEvidence(native=StopLayer(
                group_state="unknown" if mode == "no_shutdown" else "gone")),
        )
        handle.verdict = {"stopReason": None,
                          "elapsedMs": 200}
        handle.exit_code = exit_code
    else:
        handle.exit_code = 0
    if handle.result is not None:
        handle.model_responded = handle.result.model_responded is True
    handle.done.set()
    return handle
