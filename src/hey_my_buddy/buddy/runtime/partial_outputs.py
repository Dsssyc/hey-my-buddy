"""Preserve a stopped failed attempt before its durable Worker receipt is written."""
from pathlib import Path

from ... import workspace
from ...errors import BoardError
from ...protocol.turn_input import is_fixed_result_turn
from ...protocol.workspace_manifest import turn_manifest


def _workspace(context):
    return context.effective_workspace or turn_manifest(
        Path(context.environment["HMB_STATE_DIR"]), context.turn_input, node_workspace=context.node_workspace)


def capture(context, outcome):
    if not outcome.shutdown_confirmed or outcome.status not in ("failed", "cancelled") or not context.turn_input:
        return
    if is_fixed_result_turn(context.turn_input["version"]):
        return
    payload = outcome.result
    if payload.get("modelResponded") is False:
        return
    state = context.environment.get("HMB_STATE_DIR")
    if not state:
        return
    try:
        manifest = _workspace(context)
        seal = payload.pop("workspaceSeal", None) or workspace.seal(
            Path(state), manifest, context.task_id, context.attempt_id,
            **({"portable": True} if context.node_workspace is not None else {}))
        # Model output alone does not prove workspace work. Changed managed
        # files are the concrete evidence for a partial output.
        if seal and (seal.get("changedPaths") or seal["snapshot"].get("scopeViolations")):
            payload["partialWorkspaceSeal"] = seal
            payload["partialOutput"] = {"partial": True, "verified": False, "final": False}
    except BoardError as error:
        payload["partialSealError"] = error.payload()


def enrich(context, outcome, *, cumulative=True):
    capture(context, outcome)
    if (not cumulative or not outcome.shutdown_confirmed or not context.turn_input
            or is_fixed_result_turn(context.turn_input["version"])):
        return False
    original = context.turn_input.get("context", {}).get("microTaskInputCommit")
    seal = outcome.result.get("workspaceSeal") or outcome.result.get("partialWorkspaceSeal")
    if not original or not seal:
        return False
    try:
        manifest = _workspace(context)
        seal["cumulativePatch"] = workspace.cumulative_patch(manifest, seal, original)
    except BoardError as error:
        completed_before_patch = outcome.status == "ok"
        if outcome.status == "ok":
            outcome.status = "failed"
        patch_error = "Cumulative patch could not be preserved: " + error.message
        outcome.error = f"{outcome.error}; {patch_error}" if outcome.error else patch_error
        outcome.result["cumulativePatchError"] = error.payload()
        capture(context, outcome)
        return completed_before_patch
    return False
