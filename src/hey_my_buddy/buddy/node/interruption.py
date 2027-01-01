"""Collect a proven-stopped attempt's evidence on the owning node."""
from pathlib import Path, PurePosixPath
import hashlib
import json

from ... import workspace
from ...errors import BoardError
from ...private_dirs import attempt_root, native_root
from ...private_files import open_read, read_bytes
from ...protocol.remote_redaction import RemotePathRedactor, redact_remote_report
from ...protocol.turn_input import MANAGED_TURN_INPUT_VERSION, is_fixed_result_turn
from ...protocol.harness_declarations import HARNESS_DECLARATIONS
from ...protocol.turn_checkpoint import validated_acp_checkpoint, validated_checkpoint
from ...protocol.workspace_manifest import record_reference, turn_manifest


def execution_redactor(material, files):
    state, claim = Path(material["stateDir"]), material["claim"]
    turn = claim["turn"]["input"]
    manifest = turn_manifest(state, turn, node_workspace=material.get("executionWorkspace"))
    try:
        harness_paths = json.loads(read_bytes(files / "remote-harness-paths.json"))
    except FileNotFoundError:
        harness_paths = []
    redactor = RemotePathRedactor(
        state_dir=state, node_root=state.parent.parent if state.parent.name == "boards" else files.parent,
        checkout_root=(claim["task"]["spec"]["cwd"] if turn["version"] == MANAGED_TURN_INPUT_VERSION
                       else manifest["path"] if is_fixed_result_turn(turn["version"]) else manifest["checkoutRoot"]),
        repository_path=manifest["snapshot"]["repositoryPath"] if not is_fixed_result_turn(turn["version"]) else None,
        harness_paths=harness_paths,
    )
    if "remotePaths" in material:
        redactor.add_managed_paths(material["remotePaths"])
    return redactor


def interrupted_report(key, row, material, *, files=None):
    cancelled = bool(row["cancel_requested"])
    reason = "interrupted"
    if cancelled:
        initiator = row["stop_initiator"]
        explicit = row["cancel_reason"]
        reason = ("pause" if row["stop_purpose"] == "pause" else
                  "node-owner-stop" if initiator == "node-owner" else
                  "deadline" if initiator == "deadline" else
                  explicit if explicit in ("service-stop", "grace-expired", "forced-stop", "unknown-stop") else
                  "console-stop" if initiator == "console" else
                  "service-stop" if initiator == "service" else
                  "forced-stop")
    partial = {"interruptionEvidence": {"kind": row["stop_reason"]},
               "partialOutput": {"reason": reason, "verified": False, "final": False}}
    error = "Execution stopped before result delivery" if cancelled else "Execution was interrupted"
    log_paths = {}
    redactor = None
    if material is not None:
        state, claim = material["stateDir"], material["claim"]
        state = Path(state)
        if material.get("remote"):
            redactor = execution_redactor(material, files or key.directory(state.parent.parent) / "files")
        evidence = state / "attempts" / key.task_id / key.attempt_id
        for name in ("stdout", "stderr"):
            path = evidence / f"execution.{name}.log"
            if path.is_file():
                log_paths[name] = (PurePosixPath("board", *path.relative_to(state).parts).as_posix()
                                   if material.get("remote") else str(path))
        if "turn" in claim:
            turn = claim["turn"]["input"]
            manifest = turn_manifest(state, turn, node_workspace=material.get("executionWorkspace"))
            if not is_fixed_result_turn(turn["version"]):
                try:
                    sealed = workspace.seal(state, manifest, key.task_id, key.attempt_id,
                                            **({"portable": True} if material.get("remote") else {}))
                    if material.get("remote"):
                        from .workspace import portable_seal

                        partial["partialWorkspaceSeal"] = portable_seal(manifest, sealed, partial=True)
                    else:
                        workspace.cumulative_patch(manifest, sealed, turn["context"]["microTaskInputCommit"])
                        partial["partialWorkspaceSeal"] = record_reference(state, sealed)
                except BoardError as failure:
                    if failure.code not in ("WORKSPACE_SCOPE_VIOLATION", "WORKSPACE_CHANGED"):
                        raise
                    partial["workspaceSealError"] = f"{failure.code}: {failure.message}"
                    if not cancelled:
                        error = partial["workspaceSealError"]
            partial.update(interrupted_native_facts(
                state, claim["task"]["spec"]["adapter"], key.task_id, key.attempt_id, turn,
                {**manifest, "path": claim["task"]["spec"]["cwd"]} if turn["version"] == MANAGED_TURN_INPUT_VERSION else manifest))
    report = {"status": "cancelled" if cancelled else "failed", "result": partial,
            "shutdownConfirmed": True, "artifacts": [], "error": error, "exitCode": row["exit_code"],
              "terminationReason": reason, "logPaths": log_paths}
    return redact_remote_report(report, redactor=redactor) if redactor is not None else report


def interrupted_native_facts(state, harness, task_id, attempt_id, turn_input, manifest):
    declaration = HARNESS_DECLARATIONS.get(harness)
    if declaration is None or not declaration.interrupted_resume:
        return {}
    def private_record(path: Path) -> dict | None:
        try:
            with open_read(path) as stream:
                raw = stream.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                return None
            value = json.loads(raw)
        except (OSError, ValueError, BoardError):
            return None
        return value if isinstance(value, dict) else None

    attempt_dir = attempt_root(state, harness, task_id, attempt_id)
    session_root = native_root(state, harness, task_id)
    expected_buddy = {key: turn_input["context"]["buddy"][key]
                      for key in ("provider", "model", "effort")}
    cwd = manifest["path"]
    if harness == "codex":
        checkpoint = private_record(attempt_dir / "native-checkpoint.json")
        if checkpoint is None:
            return {}
        session_id = checkpoint.get("sessionId")
        native_turn_id = checkpoint.get("nativeTurnId")
        payload = {"nativeCheckpoint": checkpoint, "sessionId": session_id,
                   "nativeTurnId": native_turn_id, "processState": {"shutdownConfirmed": True}}
        validated = validated_checkpoint(payload, turn_input)
        if (validated is None or validated.get("bindingSaved") is not True
                or validated.get("nativeTurnStatus") not in ("completed", "interrupted")):
            return {}
        binding = private_record(session_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json"))
        if binding != {"taskId": task_id, "threadId": session_id, "cwd": cwd,
                       "buddy": expected_buddy, "lastTurnId": native_turn_id,
                       "lastAttemptId": attempt_id, "lastInputSha256": validated["inputSha256"]}:
            return {}
        return {**payload, "nativeSession": {"harness": "codex", "sessionId": session_id,
                                              "storageOwner": "harness-user-store", "resumable": True,
                                              "captured": True, "resumeMode": turn_input.get("resumeMode")}}

    if harness == "antigravity":
        # An ACP session checkpoint names no native turn; the attempt it belongs
        # to, its input hash, the session and the stop are the whole binding.
        checkpoint = private_record(attempt_dir / "native-checkpoint.json")
        if checkpoint is None:
            return {}
        session_id = checkpoint.get("sessionId")
        payload = {"nativeCheckpoint": checkpoint, "sessionId": session_id,
                   "processState": {"shutdownConfirmed": True}}
        validated = validated_acp_checkpoint(payload, turn_input)
        if (validated is None or validated.get("bindingSaved") is not True
                or validated.get("nativeTurnStarted") is not True
                or validated.get("nativeTurnStatus") not in ("completed", "interrupted")):
            return {}
        binding = private_record(session_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json"))
        if binding != {"taskId": task_id, "sessionId": session_id, "cwd": cwd, "buddy": expected_buddy}:
            return {}
        return {**payload, "nativeSession": {"harness": "antigravity", "sessionId": session_id,
                                              "storageOwner": "harness-user-store", "resumable": True,
                                              "captured": True, "resumeMode": turn_input.get("resumeMode")}}

    record = private_record(attempt_dir / "dsh-session-record.json")
    if record is None or record.get("truncated") or record.get("turnEndSeen") is not True:
        return {}
    sessions = record.get("sessions")
    if not isinstance(sessions, list) or not sessions or not isinstance(sessions[-1], str):
        return {}
    session_id = sessions[-1]
    from ..harnesses.dsh.session_records import session_record_facts
    observed = session_record_facts(session_root / "sessions", [session_id])
    if observed is None or observed.get("truncated") or observed.get("turnEndSeen") is not True:
        return {}
    binding = private_record(session_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json"))
    if binding != {"taskId": task_id, "sessionId": session_id, "cwd": cwd,
                   "buddy": expected_buddy}:
        return {}
    return {"sessionId": session_id,
            "nativeSession": {"harness": "dsh", "sessionId": session_id,
                              "storageOwner": "hey-my-buddy-micro-task", "resumable": True}}
