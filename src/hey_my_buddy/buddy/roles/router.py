"""Router attempts over the harness-neutral read-only structured-call protocol."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ...errors import BoardError
from ...protocol.capabilities import PERMISSION_LEVELS, adapter_capabilities
from ...private_dirs import context_root, ensure_private_dir
from ...paths import native_path
from ...private_files import read_snapshot
from ...protocol import router_selection
from ...protocol.workspace_manifest import resolve_manifest
from ...json_codec import canonical_json
from . import router_input
from .prompts import PromptText, router_prompt
from . import controller as role_seam
from ..harnesses.base import (
    Adapter,
    ExecutionContext,
    NoToolStructuredRequest,
    ProcessHandle,
    ReadOnlyStructuredRequest,
)
from . import structured_call as read_only

ROUTER_STOP_GRACE_SECONDS = 12.0


def _review_manifest(document: dict, state_dir: Path) -> dict | None:
    manifest = document.get("executionWorkspace")
    if manifest is None:
        return None
    form = document["executionWorkspaceForm"]
    if form == "archived-inline-v1":
        return manifest
    if form != "manifest-reference-v2":
        raise BoardError("INVALID_ARGUMENT", "Unknown Router workspace form")
    try:
        return resolve_manifest(state_dir, manifest)
    except BoardError as error:
        code = ("router-input-changed" if error.code == "WORKSPACE_MANIFEST_CHANGED"
                else "router-input-unavailable")
        raise BoardError(code, "The frozen Router manifest could not be verified") from None


def render_selection_prompt(document: dict) -> str:
    keys = ("protocolVersion", "requestId", "routingMode", "project", "expectedSeconds",
            "requiredCapabilities", "policyFacts", "exploration", "candidateCount",
            "domainNodeCount", "task", "taskTruncated", "taskNextOffset", "taskCharacters", "taskBytes")
    return canonical_json({key: document[key] for key in keys if key in document})


def selection_prompt(document: dict) -> PromptText:
    resources = ("roles.router_selection",)
    if (document.get("exploration") or {}).get("quota"):
        resources += ("roles.router_explore",)
    guidance = []
    if document.get("taskTruncated") is True:
        guidance.append("Read the rest with query_task, using taskNextOffset as the initial offset and following nextOffset.")
    mode = document.get("routingMode")
    if mode == "fast":
        guidance.append("Use only the frozen query tools.")
    elif mode == "review":
        guidance.append("Inspect the frozen checkout read-only when useful. Cite files by checkout-relative path without a :line suffix.")
    return router_prompt(render_selection_prompt(document), resources=resources,
                         guidance=tuple(guidance))


def prepare_router_fast(document: dict, buddy: dict, native: Adapter,
                        context: ExecutionContext) -> role_seam.FastPreparation:
    """Prepare the fast mode with an empty private working directory."""
    root = ensure_private_dir(context_root(context, native.name) / "no-tool-cwd")
    if any(native_path(root).iterdir()):
        raise BoardError("CONFLICT", "The private no-tool cwd already contains files")
    if document.get("kind") == "maintain":
        prompt = router_prompt(canonical_json(document["request"]), resources=("roles.router_maintain",))
    else:
        prompt = selection_prompt(document)
    request = NoToolStructuredRequest(str(root), prompt, document["outputSchema"],
                                      capture_evidence=document.get("captureEvidence") is True)
    child_context = replace(context, spec={**context.spec, **buddy, "cwd": str(root)}, turn=None, agent_credential=None)
    return role_seam.FastPreparation(harness=native.name, request=request, context=child_context,
                                     no_tool_cwd=root)


def prepare_router_review(document: dict, buddy: dict, native: Adapter,
                          context: ExecutionContext) -> role_seam.ReviewPreparation:
    """The frozen mirror and read-only request, before any start.

    The mirror is materialized from the immutable input tree before the native
    call exists, and the binding the collection re-verifies is frozen here.
    """
    manifest = _review_manifest(document, Path(context.environment["HMB_STATE_DIR"]))
    root, digest = router_input.prepare(
        manifest, ensure_private_dir(context_root(context, native.name)),
        state_dir=Path(context.environment["HMB_STATE_DIR"]))
    try:
        request = ReadOnlyStructuredRequest(str(root), selection_prompt(document), document["outputSchema"],
                                            capture_evidence=document.get("captureEvidence") is True)
        child_context = replace(context, spec={**context.spec, **buddy, "cwd": str(root)}, turn=None, agent_credential=None)
        return role_seam.ReviewPreparation(harness=native.name, native=native, request=request, context=child_context,
                                           mirror=(manifest, root, digest))
    except Exception:
        router_input.discard(root)
        raise


def prepare_router_profile(document: dict, buddy: dict, native: Adapter,
                           context: ExecutionContext) -> role_seam.ProfilePreparation:
    root = ensure_private_dir(context_root(context, native.name) / "profile-cwd")
    if any(native_path(root).iterdir()):
        raise BoardError("CONFLICT", "The private profile cwd already contains files")
    prompt = router_prompt(canonical_json(document["packet"]), resources=("roles.router_profile",))
    request = ReadOnlyStructuredRequest(str(root), prompt, document["outputSchema"])
    child_context = replace(context, spec={**context.spec, **buddy, "cwd": str(root)}, turn=None,
                            agent_credential=None)
    return role_seam.ProfilePreparation(native.name, request, child_context, root)


class DecisionAdapter(Adapter):
    name = "decision"
    capabilities = adapter_capabilities("decision")

    def available(self) -> tuple[bool, str | None]:
        from ..harnesses.registry import adapters
        for native in adapters().values():
            if {"none", "read", "web"} & PERMISSION_LEVELS.get(native.name, {}).keys() and native.available()[0]:
                return True, None
        return False, "No native harness has an eligible structured Router entrypoint"

    def prepare(self, context: ExecutionContext) -> None:
        from ..harnesses.registry import adapter
        if hasattr(self, "_preparation"):
            raise BoardError("CONFLICT", "The Router already has a prepared call")
        document = context.decision_input
        if not isinstance(document, dict):
            raise BoardError("INVALID_ARGUMENT", "The Router has no frozen input")
        if document.get("kind") == "profile":
            from ...protocol import profile as profile_files
            material = profile_files.read(Path(context.environment["HMB_STATE_DIR"]),
                                          document["profileRunId"], document["input"])
            document = {**document, **material}
        buddy = document.get("buddy") or {}
        native = adapter(buddy.get("harness"))
        fast = document.get("routingMode") == "fast"
        ensure_private_dir(context.directory)
        if document.get("kind") == "profile":
            self._preparation = prepare_router_profile(document, buddy, native, context)
        elif fast:
            self._preparation = prepare_router_fast(document, buddy, native, context)
        else:
            self._preparation = prepare_router_review(document, buddy, native, context)
        self._prepared_context = context

    def start(self, context: ExecutionContext) -> ProcessHandle:
        if getattr(self, "_prepared_context", None) is not context:
            raise BoardError("INVALID_ARGUMENT", "The Router preparation belongs to another attempt")
        preparation = self._preparation
        del self._preparation
        del self._prepared_context
        fast = isinstance(preparation, role_seam.FastPreparation)
        profile = isinstance(preparation, role_seam.ProfilePreparation)
        handle = role_seam.start_router_preparation(preparation)
        if fast:
            handle.router_input = None
            handle.no_tool_cwd = preparation.no_tool_cwd
        elif profile:
            handle.router_input = None
            handle.profile_cwd = preparation.private_cwd
        else:
            handle.router_input = preparation.mirror
        return handle

    def collect(self, handle: ProcessHandle, context: ExecutionContext):
        outcome = getattr(handle, "router_native_outcome", None)
        if outcome is None:
            outcome = read_only.collect(handle)
            handle.router_native_outcome = outcome
        native_result = outcome.result
        document = context.decision_input
        verification = None
        if outcome.shutdown_confirmed and getattr(handle, 'no_tool_cwd', None):
            try:
                handle.no_tool_cwd.rmdir()
            except OSError:
                pass  # Retain unexpected native files for inspection.
        if outcome.shutdown_confirmed and getattr(handle, 'profile_cwd', None):
            try:
                handle.profile_cwd.rmdir()
            except OSError:
                pass
        if outcome.shutdown_confirmed and getattr(handle, 'router_input', None) is not None:
            state_dir = Path(context.environment["HMB_STATE_DIR"])
            try:
                current_manifest = _review_manifest(document, state_dir)
                if current_manifest != handle.router_input[0]:
                    raise BoardError("router-input-changed", "The Router manifest changed after preparation")
            except BoardError as error:
                if error.code not in ("router-input-changed", "router-input-unavailable"):
                    raise
                verification = {"unchanged": False, "code": "router-input-changed",
                                "manifestSha256": (document.get("executionWorkspace") or {}).get("manifestSha256")}
            else:
                verification = router_input.verify(
                    *handle.router_input, state_dir=state_dir)
            if verification["unchanged"] is None:
                raise BoardError("router-input-unknown", "The frozen Router input could not yet be verified")
            # The mirror is a full copy of the frozen input. Once the native group is
            # proven stopped and the copy verified, the digests are the evidence; keep
            # an unverified or changed copy for inspection only.
            if verification["unchanged"]:
                router_input.discard(handle.router_input[1])
        usage = {
            "elapsedMs": None,
            "toolCalls": None,
            **(native_result.get("usage") or {}),
        }
        result = {
            "operation": document.get("kind", "select"), "status": "ok" if outcome.status == "ok" else "error",
            "requested": document["buddy"], "resolved": native_result.get("resolved"),
            "modelResponded": native_result.get("modelResponded"),
            "nativeRequestSent": native_result.get("nativeRequestSent"),
            **({"inputFailure": native_result["inputFailure"]} if "inputFailure" in native_result else {}),
            "nativeIdentity": native_result.get("nativeIdentity"), "usage": usage,
            "tokenUsage": native_result.get("tokenUsage"),
            "toolEvidence": native_result.get("toolEvidence"),
            "harnessVersion": native_result.get("harnessVersion"),
            "nativeEvidence": native_result.get("nativeEvidence"),
            "nativeFailure": native_result.get("nativeFailure"),
            **({"nativeError": native_result["error"]} if outcome.status != "ok"
               and isinstance(native_result.get("error"), str) else {}),
            "correctionCount": native_result.get("correctionCount"),
            **({"snapshotCoverage": native_result["snapshotCoverage"]} if "snapshotCoverage" in native_result else {}),
            **({"profileFeedback": native_result.get("profileFeedback")}
               if document.get("kind") == "profile" else {}),
            "inputVerification": verification,
            **(router_selection.routing_facts(document) if document.get("kind", "select") == "select" else {}),
            "stopEvidence": {"shutdownConfirmed": outcome.shutdown_confirmed,
                             "native": native_result.get("processState"),
                             "nativeInterruptRequested": native_result.get("nativeInterruptRequested"),
                             "nativeInterruptAcknowledged": native_result.get("nativeInterruptAcknowledged")},
        }
        code = native_result.get("code")
        if code == "no-tool-violation":
            code = "router-tools-forbidden"
        if code == "readonly-policy-unverified":
            code = "router-review-unavailable"
            result.update(reason="The native review permission policy could not be verified")
        if verification is not None and not verification["unchanged"]:
            code = verification["code"]
        if code is None and outcome.status == "ok" and document.get("kind", "select") == "select":
            try:
                source = document["snapshot"]
                frozen = read_snapshot(Path(context.environment["HMB_STATE_DIR"]), source["namespace"],
                                       source["owner"], source["reference"], round=source["round"])
                result["decision"] = router_selection.validate_answer(native_result.get("rawAnswer"), frozen)
            except BoardError as failure:
                code = failure.code
                if "bound" in failure.details:
                    result["bound"] = failure.details["bound"]
        if code:
            result.update(status="error", code=code)
            if outcome.status != "cancelled":
                outcome.status = "failed"
            outcome.error = code
        outcome.result = result
        return outcome

    def cancel(self, handle: ProcessHandle, *, grace_seconds: float = ROUTER_STOP_GRACE_SECONDS) -> None:
        # The inline run requests its native interrupt and reaps its owned group.
        handle.terminate(grace_seconds=grace_seconds)
