"""One native Antigravity ACP run over the user's configuration.

The selected ``agy`` loads its own settings, keychain login, skills and MCP from
``HOME``; the blackboard rewrites none of them (ADR-030). ``agy acp`` is the single
channel of every role: discovery, the Worker turn, the Router's fast and review turns
and maintenance all speak ACP v1 over stdio on one owned process. The owned connection
supplies the model and thought-level readback, the tool/update facts, signed turn
receipts and conservative stop evidence. A permission level maps to the agent's own
switches and mode (ADR-037 decision 5): ``none`` and ``read`` run the ``default`` mode
behind a policy that admits only this run's mounted MCP tools; ``write`` starts with
``--sandbox`` and runs the ``auto`` mode when the host offers it, otherwise falls back to
``accept-edits`` with workspace-bounded allowances; ``full`` starts with permissions
skipped. A Host question that arrives while the root turn runs is steered into the same
turn as a concurrent ``session/prompt`` on the same connection: the agent ends the
superseded prompt at once and carries the question into the running turn, and both
prompts' usage counts toward the attempt. Usage comes only from the ``session/prompt``
responses themselves; the user's Antigravity conversation store is never read. Worker
native resume continues the exact bound task/session/cwd/buddy with fresh per-attempt
mounts; a missing or foreign binding, or a session that no longer exists, fails the turn
without a new-session fallback.
"""
from __future__ import annotations

from contextlib import nullcontext

import dataclasses
import hashlib
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from ....errors import BoardError
from ....json_codec import canonical_json, decode_strict_json
from ....protocol.billing import antigravity_tier
from ....protocol.input_failure import is_input_too_large
from ....protocol.internal_models import OptionalFrozenJsonAt
from ....protocol.owned_process import (
    WINDOWS_COMMAND_LINE_LIMIT, WindowsCommandLineTooLong, WorkingDirectoryRejected,
)
from ....protocol.reasons import reason as make_reason
from ....protocol.session_reader import PRIOR_SESSION_TOOL_NAMES
from ....protocol.turn_checkpoint import validated_acp_checkpoint
from ....private_dirs import attempt_root, ensure_private_dir
from ....paths import native_path
from ....private_files import open_read, read_bytes
from ...roles.attention import AttentionRecorder
from ...roles.turn_io import private_json
from .. import discovery
from ..acp import AcpCancelled, AcpClient
from ..acp.client import CLOSE_TIMEOUT, CONFIG_TIMEOUT, INITIALIZE_TIMEOUT, SESSION_TIMEOUT
from ..acp.connection import AcpConnectionClosed, AcpRequestError, AcpTimeout, content_meta, stop_evidence
from ..acp.launch import LaunchOwnershipError
from ..base import BoundSessionServices
from ..c_two_live import CTwoLiveEndpoint
from ..inquiry_bridge import InquiryBridge
from ..input_admission import admission_error
from ..native_support import (
    CancelFlag,
    ObserverInterrupt,
    execution_deadline,
    identity_or_none,
    shape_guard,
    truncate_utf8,
    utc_now,
)
from ..runtime_selection import launch_for
from ..run_contract import (
    MAX_SCHEMA_BYTES,
    ActivityPackage,
    CheckedBuddy,
    CheckedValue,
    CompletionEvidence,
    ContinuationFacts,
    EffectivePolicy,
    EvidenceRef,
    InterruptEvidence,
    LastAssistantMessagePackage,
    NativeEvidence,
    NativeRequestsFacts,
    PolicyFact,
    ResultBuddy,
    RunBuddy,
    RunEnd,
    RunFeedback,
    RunRequest,
    RunResult,
    RunValue,
    SessionRecordFailure,
    SessionService,
    StopEvidence,
    StopLayer,
    ToolEvidencePackage,
    UnknownEvents,
    UsagePackage,
    fold_unknown_events,
    unknown_event_name,
)
from ..session_receipts import ReceiptError, SNAPSHOT_MCP_SERVER_NAME
from ..session_record import SessionRecord
from ..snapshot_mount import selection_delivery, snapshot_coverage_refs, stdio_mcp_entry, stdio_tool_names, verify_mounted_calls
from ....harness_selection import environment_for
from ....protocol.activity import MAX_SESSION_ID, ActivityPublisher
from ..version import version_text
from .protocol import (
    ALLOWED,
    HARNESS,
    MCP_SEPARATOR,
    UPDATE_KINDS,
    AntigravityActivity,
    AntigravityPermissionPolicy,
    AntigravityToolFacts,
    NativeError,
    RootTurnEvidence,
    model_responded,
    text_blocks,
)
from .session_content import AntigravitySessionProjector

#: Every model the Antigravity account exposes shares this one provider name: one
#: subscription, one endpoint, however many model families (ADR-037 decision 6).
PROVIDER = HARNESS
#: The ``agy acp`` switches of the permission levels that have one.
SANDBOX_FLAG = "--sandbox"
SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
#: The session's three configuration selectors (Antigravity CLI 1.5.22).
MODEL_OPTION = "model"
THOUGHT_LEVEL_OPTION = "thought_level"
MODE_OPTION = "mode"
DEFAULT_MODE = "default"
ACCEPT_EDITS_MODE = "accept-edits"
AUTO_MODE = "auto"
#: The effort the catalog gives a model that has no thought level; no
#: ``thought_level`` is sent for it.
DEFAULT_EFFORT = "default"
#: The JSON-RPC code ``agy acp`` answers ``session/new`` with when it has no login.
AUTHENTICATION_REQUIRED_CODE = -32000
#: The usage source label of the attempt's summed prompt responses.
USAGE_SOURCE = "antigravity/acp-session-prompt"
CATALOG_SOURCE = "antigravity-acp-session-new"
CHECKPOINT_NAME = "native-checkpoint.json"

_SETTLE_SECONDS = 5.0
_DRAIN_SECONDS = 10.0
_MAX_ANSWER_BYTES = 65536
#: How long an interrupted prompt may keep the loop waiting before the run abandons
#: it and lets the owned group stop end the agent.
_ABANDON_SECONDS = 5.0
#: How long a prompt that a later prompt superseded may remain unsettled after the
#: newest prompt settled, before the turn goes on without its result.
_SUPERSEDED_GRACE_SECONDS = 2.0

_END_REASONS = {"end_turn": None, "max_tokens": "native-max-tokens",
                "max_turn_requests": "native-max-turn-requests", "refusal": "native-refusal"}

#: The end reason of a prompt that returned without any readable stop reason: the native
#: turn's end is a real unknown, never a completed turn and never a refusal of the request.
UNREAD_STOP_REASON = "native-stop-reason-unread"
#: The fixed stage labels whose unrecognized native shapes this run reports as the closed
#: unconfirmed-fact names; the labels are the bounded kind names, never a native payload,
#: path or credential.
UNREAD_SHAPE_KINDS = {"initialize": "initialize-readback", "agentInfo": "agent-info-readback",
                      "configOptions": "config-options-readback", "modelReadback": "model-readback",
                      "effortReadback": "effort-readback", "modeReadback": "permission-mode-readback"}
#: The line ``agy conversations clean`` prints for an id that is not in the store
#: (Antigravity CLI 1.5.22, observed 2026-12-03).
_NOT_FOUND_PREFIX = 'Error: conversation "'
_NOT_FOUND_SUFFIX = '" not found'
#: The reason of each unrecognized shape of the session's own answer: the declared
#: selectors and the account's runnable models.
_UNREAD_REASONS = {"options": "config-options-shape-unreadable", "models": "model-list-shape-unreadable"}


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _continuation_of(request: RunRequest) -> tuple[str, str | None]:
    """The request's continuation mode and the previous session it names.

    The request boundary already refuses a blank previous session identity for both
    modes; this projection only reads the validated value.
    """
    continuation = request.continuation
    if continuation is None:
        return "initial", None
    return continuation.mode, continuation.previous_session_id


# -- the role-facing service binding ---------------------------------------------


@dataclasses.dataclass(frozen=True)
class SessionServiceMount:
    """The mechanical, process-free binding of one run's session service.

    Everything here is derived without starting anything: the private MCP server name,
    the qualified native tool names the micro task prompt cites, the signing bridge the
    session tools read, and the ``session/new`` mount description. The role keeps its
    task prompt text against these exact names; the driver mounts this same service and
    verifies the call evidence against it.
    """

    server_name: str
    finish_tool: str
    answer_tool: str | None
    bare_tools: tuple[str, ...]
    #: Every mounted tool as ``agy acp`` presents it: ``mcp_<server>_<tool>``.
    qualified_tools: tuple[str, ...]
    bridge: dict
    mcp_servers: tuple[dict, ...]
    bridge_config_path: str
    #: The mounted tools' own contracts (``{"name": ..., "inputSchema": ...}``), exactly
    #: the tools the session MCP carrier publishes for this run.
    tool_contracts: tuple[dict, ...] = ()
    prior_session_tools: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class SessionServices:
    """The role-held service instance of one micro task run (the seam's ``services``).

    The driver sees only this narrow binding: the mechanical mount, the role's outcome
    validator for finish-receipt verification, the optional inquiry channel credentials
    and the controller-owned live endpoint. No board client, database handle, execution
    context or credential file travels in it. ``native_stderr`` is the role's own path for
    the child's captured stderr tail.
    """

    mount: SessionServiceMount
    validate_outcome: Callable[[object], str | None]
    inquiry: dict | None = None
    live: CTwoLiveEndpoint | None = None
    native_stderr: str | None = None


def _qualified(server_name: str, tool: str) -> str:
    return f"mcp{MCP_SEPARATOR}{server_name}{MCP_SEPARATOR}{tool}"


def prepare_session_service(*, invocation_root: Path, identity: dict, input_sha256: str,
                            attention_path: Path, session_tools: list[dict] | tuple[dict, ...],
                            completion_tool: str,
                            inquiry: dict | None = None,
                            inquiry_tools: tuple[str, ...] = (),
                            delegation_authority: bool = False,
                            prior_sessions: list[dict] | None = None) -> SessionServiceMount:
    """Prepare one run's session-service mount; no process is started.

    The naming is the mechanical rule the native driver and the role share: one private
    MCP server per attempt whose tools ``agy acp`` presents as ``mcp_<server>_<tool>``.
    The bridge configuration (attempt identity, turn-input hash, signing key, attention
    and optional journal paths) is published once here; the session tools and the driver's
    receipt verification read the same values. Nothing here knows the Worker contract or
    any role's business rules: the stdio carrier is the shared
    :mod:`hey_my_buddy.buddy.roles.session_mcp` module, and this mount only names it in
    the child command.
    """
    root = ensure_private_dir(Path(invocation_root))
    server_name = "hey_my_buddy_" + hashlib.sha256(identity["attemptId"].encode()).hexdigest()[:16]
    bare = tuple(tool["name"] for tool in session_tools)
    if completion_tool not in bare:
        raise BoardError("INVALID_ARGUMENT",
                         "the completion tool must be one of this run's mounted session tools")
    bridge = {"identity": dict(identity), "inputSha256": input_sha256, "key": secrets.token_hex(32),
              "attentionPath": str(attention_path), "delegationAuthority": delegation_authority,
              "toolNames": list(bare),
              "finishAcceptedPath": str(root / "finish-accepted.json")}
    if inquiry is not None:
        # The MCP tools only read this journal; every record in it is written by the
        # driver after native acceptance and root-turn evidence verified.
        bridge["inquiryJournalPath"] = inquiry["resultsPath"]
    if prior_sessions:
        bridge["priorSessions"] = prior_sessions
    bridge_path = root / "finish-bridge.json"
    private_json(bridge_path, bridge, exclusive=True)
    mcp = [{"name": server_name, "command": sys.executable,
            "args": ["-m", "hey_my_buddy.buddy.roles.session_mcp", "--config", str(bridge_path)],
            "env": ([{"name": "PYTHONPATH", "value": os.environ["PYTHONPATH"]}]
                    if os.environ.get("PYTHONPATH") else [])}]
    return SessionServiceMount(
        server_name=server_name,
        finish_tool=_qualified(server_name, completion_tool),
        answer_tool=(_qualified(server_name, "hey_my_buddy_answer_inquiry")
                     if inquiry is not None and "hey_my_buddy_answer_inquiry" in inquiry_tools else None),
        bare_tools=bare,
        qualified_tools=tuple(_qualified(server_name, name) for name in bare),
        bridge=bridge, mcp_servers=tuple(mcp), bridge_config_path=str(bridge_path),
        tool_contracts=tuple({"name": tool["name"], "inputSchema": tool["inputSchema"]}
                             for tool in session_tools),
        prior_session_tools=tuple(_qualified(server_name, name) for name in PRIOR_SESSION_TOOL_NAMES)
        if prior_sessions else ())


def prepare_services(*, invocation_root: Path, identity: dict, input_sha256: str,
                     attention_path: Path, session_tools, completion_tool: str,
                     validate_outcome,
                     inquiry: dict | None, inquiry_tools: tuple[str, ...],
                     native_stderr: str, delegation_authority: bool = False,
                     prior_sessions: list[dict] | None = None) -> BoundSessionServices:
    """Expose only the binding the role actually consumes, without a process.

    The role supplies the mechanical mount and outcome validator.
    ``native_stderr`` is consumed as the micro task stderr-tail mirror; the controller
    injects its optional live endpoint after preparation.
    """
    mount = prepare_session_service(
        invocation_root=invocation_root, identity=identity, input_sha256=input_sha256,
        attention_path=attention_path, session_tools=session_tools,
        completion_tool=completion_tool,
        inquiry=inquiry, inquiry_tools=inquiry_tools,
        delegation_authority=delegation_authority, prior_sessions=prior_sessions)
    return BoundSessionServices(
        description=SessionService(tool_names=mount.qualified_tools),
        completion_tool=mount.finish_tool, checkpoint_tool=None,
        answer_tool=mount.answer_tool,
        prior_session_tools=mount.prior_session_tools,
        services=SessionServices(mount=mount, validate_outcome=validate_outcome,
                                 inquiry=inquiry,
                                 native_stderr=native_stderr))


def _inquiry_event_metadata(message: dict) -> dict:
    """The two native metadata items the bridge's live view keeps: kind and tool name.

    Only the ACP update kind and, for tool frames, the canonical tool ``name`` are read —
    never the human ``title`` beside it, reasoning, tool arguments, output or any message
    body.
    """
    params = message.get("params") if isinstance(message, dict) else None
    kind = tool_name = None
    if isinstance(params, dict):
        update = params.get("update")
        if isinstance(update, dict):
            kind = update.get("sessionUpdate")
            name = update.get("name")
            if kind in ("tool_call", "tool_call_update") and isinstance(name, str):
                tool_name = name
    return {"kind": kind if isinstance(kind, str) and kind else "event", "toolName": tool_name}


def make_inquiry_bridge(*, identity: dict, journal_path: str,
                        attention_path: str | None = None,
                        live: CTwoLiveEndpoint | None = None, redactor=None) -> InquiryBridge:
    """The shared inquiry owner over this harness's realtime native delivery."""
    return InquiryBridge(identity=identity, journal_path=journal_path,
                         attention_path=attention_path, live=live, error_factory=NativeError, redactor=redactor,
                         event_metadata=_inquiry_event_metadata, delivery_mode="realtime",
                         checkpoint_tool=None)


def check_preparation(spec: dict, environment: dict) -> None:
    """Confirm the capability: a selected, ready installed agy command.

    The same resolution every launch uses decides here — the development override, the
    service selection or the bounded discovery with its version handshake — so a missing
    or unhealthy command refuses before any attempt builds a run. Nothing here sends a
    prompt or a model call.
    """
    try:
        launch_for(HARNESS, environment)
    except (BoardError, discovery.EntryUnavailable):
        raise BoardError("HARNESS_UNAVAILABLE",
                         "the antigravity run needs a selected, ready installed agy command; "
                         "refresh the harness selection", harness=HARNESS) from None


# -- the micro task binding and the attempt's checkpoint ----------------------------


def _binding_path(native_root: Path, session_id: str) -> Path:
    """The private micro task-binding file of one native session: the sha256 of the
    session id, filed directly under the task's native root."""
    return Path(native_root) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")


def _micro_task_binding(request: RunRequest, session_id: str) -> dict:
    """The resumable micro task binding of one session: task, session, cwd, buddy.

    The buddy is the frozen requested selection of the attempt that bound the session.
    """
    return {"taskId": request.identity.task_id, "sessionId": session_id,
            "cwd": request.cwd,
            "buddy": {"provider": request.buddy.provider,
                      "model": request.buddy.model,
                      "effort": request.buddy.effort}}


def _checkpoint_path(request: RunRequest) -> Path:
    return attempt_root(Path(request.private_state.state_dir), HARNESS,
                        request.identity.task_id, request.identity.attempt_id) / CHECKPOINT_NAME


def _bind_session(request: RunRequest, state: _RunState, session_id: str) -> None:
    """Write the binding the moment the session is bound, then the first checkpoint.

    The binding is what a later attempt's ``session/resume`` and the service's recovery
    compare task, session, checkout and buddy against; written before anything else
    happens to the session, it also keeps a session whose turn never started inside the
    deletion inventory (ADR-037 decisions 9 and 10). A binding that cannot be written is
    not fabricated: the session stays unbound and is never resumed.
    """
    binding = _micro_task_binding(request, session_id)
    try:
        private_json(_binding_path(Path(request.private_state.native_root), session_id), binding)
    except (OSError, ValueError, BoardError):
        state.binding = None
        return
    state.binding = binding
    _write_checkpoint(request, state, session_id)


def _write_checkpoint(request: RunRequest, state: _RunState, session_id: str) -> None:
    """Persist the attempt's checkpoint with the turn status known so far."""
    checkpoint = {"version": 1, "taskId": request.identity.task_id,
                  "attemptId": request.identity.attempt_id, "generation": request.identity.generation,
                  "turnId": request.identity.turn_id, "inputSha256": request.identity.input_sha256,
                  "sessionId": session_id, "nativeTurnStarted": state.initial_request_attempted,
                  "nativeTurnStatus": state.turn_status, "bindingSaved": state.binding is not None,
                  "eventSeq": state.event_count}
    try:
        ensure_private_dir(_checkpoint_path(request).parent)
        private_json(_checkpoint_path(request), checkpoint)
    except (OSError, ValueError, BoardError):
        # The native turn is unaffected; a checkpoint that cannot be written leaves the
        # service's recovery without one, which reads as a new session at the next turn.
        return
    state.checkpoint = checkpoint


def validate_checkpoint(payload: dict, turn_input: dict) -> dict | None:
    """The attempt's checkpoint as the role reads it back from the Worker receipt."""
    return validated_acp_checkpoint(payload, turn_input)


def session_facts(native_root: Path, session_id: str | None) -> dict:
    """Storage and visibility facts only; the role decides any reuse.

    ``agy acp`` keeps its sessions in the user's own Antigravity conversation store. The
    binding fact is the private micro task binding's real presence on disk: it is written
    when the session is bound to this micro task, checkout and buddy, and its absence is
    the honest fact — presence alone never proves the session resumable; the run's
    continuation facts carry that verdict.
    """
    binding = _binding_path(Path(native_root), session_id) if session_id else None
    return {
        "harness": HARNESS, "sessionId": session_id, "captured": session_id is not None,
        "storageScope": "harness-user-store", "storageOwner": "harness-user-store",
        "nativeAppVisibility": "listed-in-native-app",
        "bindingPresent": binding is not None and native_path(binding).is_file(),
        "note": ("agy acp stores the session in the user's own Antigravity conversation "
                 "store until `agy conversations clean` removes it with its macro task; a "
                 "micro task binding (task, session, cwd, buddy) is saved under the native "
                 "root when the session is bound, and whether the Antigravity app lists "
                 "these sessions still needs an installed-run check"),
    }


def validate_turn_provenance(record: dict) -> str | None:
    """The micro task turn needs the ordered finish, settlement and close evidence.

    The expected provenance is exactly what :meth:`RootTurnEvidence.provenance` retains,
    so a real verified receipt is the only shape that passes; a forged, foreign-session
    or reordered record fails here before the turn is imported.
    """
    p = record.get("provenance")
    expected = {"version": 1, "harness": HARNESS, "tool": "hey_my_buddy_finish_turn",
                "turnEnd": "completed", "stopReason": "end_turn", "rootSessionMatched": True,
                "receiptVerified": True, "sessionClose": "acknowledged"}
    if not isinstance(p, dict) or any(type(p.get(k)) is not type(v) or p.get(k) != v for k, v in expected.items()):
        return "the antigravity turn lacks its completed finish-tool evidence"
    if p.get("nativeSessionId") != record.get("sessionId"):
        return "the antigravity native root session does not match the turn record"
    if not isinstance(p.get("toolCallId"), str) or not p["toolCallId"]:
        return "the antigravity turn carries no finish tool call identity"
    if not isinstance(p.get("receiptId"), str) or len(p["receiptId"]) != 32:
        return "the antigravity turn carries no verified finish receipt identity"
    ordinals = [p.get(k) for k in ("callOrdinal", "resultOrdinal", "settledOrdinal", "sessionCloseOrdinal")]
    if (any(type(value) is not int or value < 0 for value in ordinals)
            or not ordinals[0] < ordinals[1] <= ordinals[2] <= ordinals[3]):
        return "the antigravity native evidence is out of order"
    if type(p.get("steeredPrompts")) is not int or p["steeredPrompts"] < 0:
        return "the antigravity turn carries no steered prompt count"
    mode, previous = record.get("resumeMode"), record.get("previousSessionId")
    if mode == "initial" and previous is None:
        return None
    if mode == "reconstructed-new-session" and (
            previous is None or isinstance(previous, str) and previous.strip()
            and record.get("sessionId") != previous):
        return None
    if mode == "native-session" and isinstance(previous, str) and previous.strip() \
            and record.get("sessionId") == previous:
        return None
    return "the antigravity turn resume identity is invalid"


def native_evidence(result: RunResult) -> dict:
    """The launch configuration and stream end, without any policy guess."""
    policy = result.effective_policy.tools
    requested = policy.requested.value if policy is not None and policy.requested is not None else None
    settings = requested if isinstance(requested, dict) else {}
    completion = result.completion_evidence
    facts = {"eventCount": result.native_event_count,
             "streamEof": completion.stream_end if completion is not None else None}
    if settings:
        facts["nativePolicy"] = settings
    return facts


# -- the run state -----------------------------------------------------------------


@dataclasses.dataclass
class _RunState:
    """The run's own end facts, recorded per stage as it actually happened."""

    status: str = "error"
    reason: str | None = None
    error_text: str | None = None
    working_directory_rejection: WorkingDirectoryRejection | None = None
    model_responded: bool = False
    native_request_sent: bool | None = False
    correction_count: int = 0
    native_admission_error: dict | None = None
    initial_request_attempted: bool = False
    root_model_activity: bool = False
    harness_version: str | None = None
    session_opened: bool = False
    configured: bool = False
    checked: dict | None = None
    native_facts: dict = dataclasses.field(default_factory=dict)
    #: The launch configuration the permission level asked for, reported as a fact.
    policy_requested: dict | None = None
    #: The session tools this run mounted, as the agent presents them.
    mounted_tools: tuple[str, ...] = ()
    #: Exact (ServerName, ToolName) -> qualified tool name routes for mounted session tools.
    mounted_mcp_routes: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    interrupt_requested: bool = False
    interrupt_basis: str | None = None
    deadline_hit: bool = False
    observer_stopped: bool = False
    prompt_stop_reason: str | None = None
    interrupted_turn_closed: bool = False
    event_count: int = 0
    #: The update pump's cumulative unknown-notification counts. The run's result
    #: projection reads this same mapping; an empty one carries no stream unknown fact.
    unknown_counts: dict[str, int] = dataclasses.field(default_factory=dict)
    #: The inquiry owner's own reports, set at settlement; a run without an inquiry
    #: channel reports neither.
    inquiry: dict | None = None
    attention: dict | None = None
    #: The accepted finish's ordered native evidence, retained for the role's turn
    #: record; any earlier failure leaves it unset.
    provenance: dict | None = None
    round_evidence: RootTurnEvidence | None = None
    #: How many notifications a resume replayed were drained as bootstrap before this
    #: turn's prompt; ``None`` when nothing was resumed.
    bootstrap_updates: int | None = None
    #: Actual stop evidence when launch failed after the child was created.
    spawn_failure: dict | None = None
    stop: dict = dataclasses.field(default_factory=dict)
    #: Every settled ``session/prompt`` response's usage, in settlement order.
    usages: list[dict] = dataclasses.field(default_factory=list)
    settled_prompts: int = 0
    missing_usage_prompts: int = 0
    steered_prompts: int = 0
    #: Prompts a later prompt superseded that settled with an error or never settled;
    #: their usage is unknown, so the attempt's usage is not complete.
    superseded_unsettled: int = 0
    #: The micro task binding once written, and the attempt's checkpoint once saved.
    binding: dict | None = None
    checkpoint: dict | None = None
    #: ``incomplete`` until the turn ends ``completed`` (its finish verified), is
    #: acknowledged as ``interrupted``, or ends any other way as ``failed``.
    turn_status: str = "incomplete"
    #: The root's last assistant text segment, bounded, for a later reconstruction.
    last_assistant: str | None = None


class _RunFacts:
    """The cumulative, normalized facts of one run, as the observer sees them.

    The unknown-kind counts accumulate in the run state's own mapping, so the live
    observer statistics and the result's native-evidence projection read one object
    rather than two copies.
    """

    def __init__(self, unknown_counts: dict[str, int]):
        self.unknown_counts = unknown_counts

    def note_unknown(self, label: object) -> None:
        fold_unknown_events(self.unknown_counts, unknown_event_name(label))

    def mapping(self, *, tool_calls: int, model_responded: bool, settled: bool, raw_answer: str | None,
                denied: int, session_tool_calls: int = 0, read_tool_violations: int = 0) -> dict:
        return {
            "settled": settled,
            "rawAnswer": raw_answer,
            "modelResponded": model_responded,
            "toolCalls": tool_calls,
            "sessionToolCalls": session_tool_calls, "readToolViolations": read_tool_violations,
            # Every tool frame is already a projected fact counted in toolCalls.
            "toolMarkerFrames": 0,
            "unknownEvents": {"countsByType": dict(self.unknown_counts),
                              "total": sum(self.unknown_counts.values())},
            "deniedInteractions": denied,
        }


class _Pump:
    """The nonblocking queue between the ACP reader thread and the run loop."""

    def __init__(self, connection):
        self.updates: queue.Queue = queue.Queue()
        connection.observe(self._enqueue)

    def _enqueue(self, message) -> None:
        self.updates.put_nowait(message)

    def get(self, timeout: float):
        return self.updates.get(timeout=timeout)

    def drain(self) -> list:
        remaining = []
        while True:
            try:
                remaining.append(self.updates.get_nowait())
            except queue.Empty:
                return remaining

    def empty(self) -> bool:
        return self.updates.empty()


class _AttentionPolicy:
    """The level's permission policy plus the attention fact its refusals produce.

    An allowance is not attention. Every refusal is recorded where the role reads
    attention facts, so its own completion rule can refuse a ``completed`` outcome. The
    shared recorder writes the identity-bound attention file and shares its request list
    with an inquiry bridge when one is present. A write failure fails the connection and
    therefore the run.
    """

    def __init__(self, policy: AntigravityPermissionPolicy, recorder: AttentionRecorder):
        self._policy = policy
        self._recorder = recorder

    def decide(self, params, *, operation: str):
        outcome, basis = self._policy.decide(params, operation=operation)
        if basis != ALLOWED:
            self._recorder.record({"ts": utc_now(), "outcome": outcome.get("outcome"),
                                   "basis": basis[:400], "operation": operation})
        return outcome, basis


def _snapshot_tools(request: RunRequest) -> tuple[str, ...]:
    """The mounted snapshot service's names as this harness presents them."""
    return stdio_tool_names(request.snapshot_query, separator=MCP_SEPARATOR) \
        if request.snapshot_query is not None else ()


def _snapshot_mcp_routes(request: RunRequest) -> dict[tuple[str, str], str]:
    """Exact (ServerName, ToolName) routes for the mounted snapshot service."""
    if request.snapshot_query is None:
        return {}
    return {(SNAPSHOT_MCP_SERVER_NAME, bare): _qualified(SNAPSHOT_MCP_SERVER_NAME, bare)
            for bare in request.snapshot_query.tool_names}


def _service_mcp_routes(services: SessionServices | None) -> dict[tuple[str, str], str]:
    """Exact (ServerName, ToolName) routes for the mounted micro task session service."""
    if services is None:
        return {}
    mount = services.mount
    return {(mount.server_name, bare): _qualified(mount.server_name, bare) for bare in mount.bare_tools}


def _arm(policy: AntigravityPermissionPolicy, request: RunRequest, *, tools,
         mcp_routes: Mapping[tuple[str, str], str] | None = None,
         mode_values: list[str] | None) -> None:
    """Name what this run's permission level admits, as far as it is known at this point.

    ``mode_values`` are the session's declared modes once its answer was read, and
    ``None`` before that: ``write`` then admits only the mounted tools, which is the
    stricter of its two rules. ``full`` admits everything because the agent itself was
    started with permissions skipped.
    """
    snapshot_routes = _snapshot_mcp_routes(request)
    all_routes = {**(mcp_routes or {}), **snapshot_routes}
    mounted = {*tools, *_snapshot_tools(request)}
    if request.permission == "full":
        policy.allow_everything()
    elif request.permission == "write":
        if mode_values is not None and AUTO_MODE not in mode_values:
            # The host offers no OS sandbox and so no ``auto`` mode: allowances are
            # bounded to commands, workspace writes and the mounted tools.
            policy.arm(tools=mounted, mcp_routes=all_routes, commands=True, writes=True, cwd=request.cwd)
        else:
            policy.arm(tools=mounted, mcp_routes=all_routes)
    else:
        # ``none`` mounts the snapshot service alone; ``read`` also mounts the session
        # service. Both refuse every other request.
        policy.arm(
            tools=mounted if request.permission == "read" else _snapshot_tools(request),
            mcp_routes=all_routes if request.permission == "read" else snapshot_routes,
        )


def _policy_fact(request: RunRequest, mode_values: list[str]) -> dict:
    """The launch configuration the permission level asked for, as it happened."""
    if request.permission == "full":
        return {"dangerouslySkipPermissions": True, "sandboxLaunched": False}
    if request.permission == "write":
        # The launch flag is fixed before the session exists; whether the host offers the
        # sandbox-backed ``auto`` mode is known only from the session's own answer.
        available = AUTO_MODE in mode_values
        return {"mode": AUTO_MODE if available else ACCEPT_EDITS_MODE, "sandboxLaunched": True,
                "sandboxAvailable": available, "dangerouslySkipPermissions": False}
    return {"mode": DEFAULT_MODE, "sandboxLaunched": False, "dangerouslySkipPermissions": False}


def _launch_flags(request: RunRequest) -> list[str]:
    """The ``agy acp`` switches of the run's permission level."""
    if request.permission == "write":
        return [SANDBOX_FLAG]
    if request.permission == "full":
        return [SKIP_PERMISSIONS_FLAG]
    return []


def _command(incoming: dict | None = None) -> tuple[list[str], dict]:
    """The selected agy command and the launch environment its children inherit."""
    try:
        return launch_for(HARNESS, dict(environment_for()) if incoming is None else incoming)
    except (BoardError, discovery.EntryUnavailable):
        raise NativeError("harness-unavailable", "the selected agy executable is unavailable") from None


def _launch_agent(*, argv: list[str], cwd: str, invocation_root: Path,
                  permission_policy) -> AcpClient:
    """Launch ``agy acp`` with the user's configuration and this run's permission policy.

    HOME is inherited: ``agy`` reads only HOME, so the user's own login, settings,
    skills and MCP reach the native process unchanged.
    """
    incoming = dict(environment_for())
    command, launch_environment = _command(incoming)
    try:
        return AcpClient.start([*command, "acp", *argv], private_root=invocation_root,
                               source_environment=incoming,
                               launch_environment=launch_environment, cwd=Path(cwd),
                               permission_policy=permission_policy)
    except LaunchOwnershipError as error:
        # The child existed; preserve its observed stop facts.
        failure = NativeError("harness-unavailable", "the ACP agent failed after launch")
        failure.spawn_evidence = error.evidence
        raise failure from None
    except WindowsCommandLineTooLong as error:
        failure = NativeError(error.code, str(error))
        failure.spawn_evidence = {"phase": "pre-spawn-validation", "created": False,
                                  "groupObserved": "gone", "shutdownConfirmed": True}
        raise failure from None
    except OSError:
        raise NativeError("harness-unavailable", "The selected agy executable could not start") from None


def _native_call(call, *, code: str, message: str, deadline: float):
    """Keep refusals and request timeouts stage-specific within the run budget."""
    try:
        return call()
    except AcpRequestError as error:
        failure = NativeError(code, f"{message}: the native agent refused {error.method}")
        failure.native_error = admission_error(error.method, error.error)
        raise failure from None
    except AcpCancelled:
        raise NativeError("cancelled", f"{message}: the execution was cancelled") from None
    except AcpTimeout:
        if _remaining(deadline) <= 0:
            raise NativeError("deadline", f"{message}: the run's overall deadline expired") from None
        raise NativeError(code, f"{message}: the ACP request timed out") from None
    except AcpConnectionClosed:
        raise NativeError("transport-error",
                          f"{message}: the native agent connection ended before the answer") from None


def _note_native_shape(facts: dict, label: str, value: object) -> None:
    """Fixed stage labels and redacted metadata over the bounded ACP response."""
    prior = facts.get(label)
    facts[label] = {"status": "unknown", "count": (prior["count"] if prior else 0) + 1,
                    "shape": type(value).__name__, "contentMeta": content_meta(value)}


def _initialize(client: AcpClient, facts: dict, deadline: float, cancel: CancelFlag) -> str | None:
    """The protocol handshake; the version text is optional metadata."""
    result = _native_call(lambda: client.initialize(timeout=min(INITIALIZE_TIMEOUT, _remaining(deadline)),
                                                    cancel=cancel.is_set),
                          code="harness-unavailable", message="the ACP initialize failed", deadline=deadline)
    if not isinstance(result, dict):
        _note_native_shape(facts, "initialize", result)
        return None
    info = result.get("agentInfo")
    if info is not None and not isinstance(info, dict):
        _note_native_shape(facts, "agentInfo", info)
    version = info.get("version") if isinstance(info, dict) else None
    return version_text(version)


# -- the configuration stage -------------------------------------------------------


def _option_entries(options: list, option_id: str) -> list[tuple[str, str | None]]:
    """One selector's ``(value, name)`` entries, flat or grouped, in declared order."""
    for option in options:
        if not isinstance(option, dict) or option.get("id") != option_id:
            continue
        entries: list[tuple[str, str | None]] = []
        for entry in option.get("options") or []:
            inner = (entry.get("options") if isinstance(entry, dict) and isinstance(entry.get("options"), list)
                     else [entry])
            entries += [(item["value"], item.get("name")) for item in inner
                        if isinstance(item, dict) and isinstance(item.get("value"), str) and item["value"]]
        return entries
    return []


def _option_values(options: list, option_id: str) -> list[str]:
    return [value for value, _name in _option_entries(options, option_id)]


def _readback(options: object, option_id: str) -> str | None:
    if not isinstance(options, list):
        return None
    for option in options:
        if isinstance(option, dict) and option.get("id") == option_id:
            value = option.get("currentValue")
            return value if isinstance(value, str) else None
    return None


def _session_options(snapshot: dict) -> list:
    """The session's declared selectors; an unrecognized shape is a recorded fact."""
    options = snapshot.get("configOptions")
    return options if isinstance(options, list) else []


def _select(client: AcpClient, session_id: str, option_id: str, value: str, *, code: str,
            message: str, deadline: float, cancel: CancelFlag, facts: dict, label: str) -> str | None:
    """Set one selector and return the response's own readback of it."""
    echoed = _native_call(lambda: client.set_config_option(session_id, option_id, value,
                                                           timeout=min(CONFIG_TIMEOUT, _remaining(deadline)),
                                                           cancel=cancel.is_set),
                          code=code, message=message, deadline=deadline)
    readback = _readback(echoed.get("configOptions") if isinstance(echoed, dict) else None, option_id)
    if readback is None:
        _note_native_shape(facts, label, echoed)
    return readback


def _configure(client: AcpClient, session_id: str, snapshot: dict, buddy: RunBuddy,
               facts: dict, deadline: float, cancel: CancelFlag) -> dict:
    """The one model and thought-level selection site: declared values in, readback out.

    The requested model must be one the session itself declares, or the run refuses
    before any prompt rather than letting the session's own configuration answer for a
    buddy this run never selected. A readback that is merely unreadable stays a fact:
    the call was made, so the turn continues, checked values stay unset and requested
    values never stand in for checked ones. A thought level is sent only for an effort
    that names one; the catalog's ``default`` marks a model that has none, and the
    session's own declaration of the model is what validates that effort.
    """
    options = snapshot.get("configOptions")
    if options is not None and not isinstance(options, list):
        _note_native_shape(facts, "configOptions", options)
    if buddy.provider != PROVIDER:
        raise NativeError("invalid-buddy",
                          "the requested provider is not the one this Antigravity channel exposes")
    if buddy.model not in _option_values(options or [], MODEL_OPTION):
        raise NativeError("buddy-unavailable",
                          "the requested model is not declared by this Antigravity session")
    model_readback = _select(client, session_id, MODEL_OPTION, buddy.model,
                             code="buddy-unavailable", message="the native model selection failed",
                             deadline=deadline, cancel=cancel, facts=facts, label="modelReadback")
    if model_readback is not None and model_readback != buddy.model:
        raise NativeError("buddy-mismatch", "the native session did not retain the requested model")
    if buddy.effort == DEFAULT_EFFORT:
        # The model was found in the session's own declaration above; nothing is sent.
        effort = DEFAULT_EFFORT
    else:
        if buddy.effort not in _option_values(options or [], THOUGHT_LEVEL_OPTION):
            raise NativeError("invalid-buddy",
                              "the requested thought level is not a declared native option")
        effort = _select(client, session_id, THOUGHT_LEVEL_OPTION, buddy.effort,
                         code="invalid-buddy", message="the native thought-level selection failed",
                         deadline=deadline, cancel=cancel, facts=facts, label="effortReadback")
        if effort is not None and effort != buddy.effort:
            raise NativeError("buddy-mismatch", "the native session did not retain the requested thought level")
    return {"model": buddy.model if model_readback is not None else None, "effort": effort}


def _set_mode(client: AcpClient, session_id: str, mode: str, facts: dict,
              deadline: float, cancel: CancelFlag) -> None:
    """Confirm the mode before allowing a prompt under its permission policy."""
    readback = _select(client, session_id, MODE_OPTION, mode,
                       code="harness-unavailable", message="the native mode selection failed",
                       deadline=deadline, cancel=cancel, facts=facts, label="modeReadback")
    if readback != mode:
        raise NativeError("configuration-mismatch",
                          "the native session did not retain the requested permission mode")


# -- the one run -------------------------------------------------------------------


def _fold_update(message: object, state: _RunState, *, facts: _RunFacts, tools: AntigravityToolFacts,
                 activity: AntigravityActivity, evidence: RootTurnEvidence | None,
                 inquiry_bridge: InquiryBridge | None = None) -> bool:
    """Fold one native notification in; return whether a new retained fact appeared.

    Projection precedes every judgment: the tool facts, the unknown-event classification
    and the bridge's bounded live view run before the micro task evidence, so a foreign
    or malformed frame still lands in the retained facts. Nothing here fails the run; a
    verified receipt inside the evidence advances the journal through the evidence's
    own callbacks. The model-start guard reads only this run's root session.
    """
    if not isinstance(message, dict):
        facts.note_unknown("non-object-frame")
        return True
    method = message.get("method")
    params = message.get("params")
    if method != "session/update" or not isinstance(params, dict):
        facts.note_unknown(method if isinstance(method, str) else "unknown-method")
        return True
    update = params.get("update")
    kind = update.get("sessionUpdate") if isinstance(update, dict) else None
    if kind not in UPDATE_KINDS:
        facts.note_unknown(kind if isinstance(kind, str) else "unknown-event")
    tools.observe(message)
    if evidence is not None:
        evidence.observe(message, state.event_count)
    if params.get("sessionId") == activity.session_id and isinstance(update, dict):
        output = model_responded(update)
        state.root_model_activity |= output
        state.model_responded |= output
    activity.note(message, state.event_count)
    if inquiry_bridge is not None:
        inquiry_bridge.note_event(message, activity.phase)
    return True


class _AssistantText:
    """The root's current assistant text segment, and the last one that ended.

    Antigravity narrates between tool calls, so the final answer is the assistant
    segment after the last tool call of a turn. The driver never interprets the prose.
    A bounded reader refuses a segment over the answer budget; an unbounded one keeps
    its head, as context for a later reconstruction.
    """

    def __init__(self, *, bounded: bool):
        self.bounded = bounded
        self.parts: list[str] = []
        self.bytes = 0
        self.over = False
        self.closed: str | None = None

    def reset(self) -> None:
        self.parts, self.bytes, self.over = [], 0, False

    def text(self, message: dict) -> None:
        params = message.get("params") if isinstance(message, dict) else None
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            return
        if update.get("sessionUpdate") == "agent_message_chunk":
            for text in text_blocks(update.get("content")):
                self.bytes += len(text.encode())
                if self.bytes > _MAX_ANSWER_BYTES:
                    if self.bounded:
                        raise NativeError("answer-too-large", "no bounded native answer")
                    self.over = True
                    return
                self.parts.append(text)
        elif update.get("sessionUpdate") == "tool_call":
            self.closed = "".join(self.parts) or self.closed
            self.reset()

    def value(self) -> str | None:
        return "".join(self.parts) if self.parts else None


def _steering_text(entry: dict, answer_tool: str) -> str:
    """The one input a Host question becomes on the running turn."""
    return ("Host inquiry for this running root turn. Answer with " + answer_tool
            + ", using this exact inquiryId, then continue the assigned work.\n"
            + canonical_json({"inquiryId": entry["inquiryId"], "question": entry["question"]}))


class _Prompt:
    """One ``session/prompt`` request in flight on the run's connection.

    The collector thread owns the request's one ``await``: it reports the frame's
    acceptance to the run loop through ``accepted`` and settles the response or its
    error into ``result``.
    """

    def __init__(self, client: AcpClient, session_id: str, text: str, *, timeout: float,
                 role: str, inquiry: dict | None, accepted: Callable[[_Prompt], None]):
        self.role = role
        self.inquiry = inquiry
        self.written = False
        try:
            self.pending = client.start_prompt(session_id, text, timeout,
                                               on_sent=lambda: self._accept(accepted))
        except AcpConnectionClosed:
            raise NativeError("transport-error", "the native connection closed before the prompt was queued") from None
        self.result: dict = {}
        self.thread = threading.Thread(target=self._collect, args=(client,), daemon=True,
                                       name="antigravity-acp-prompt")

    def _accept(self, accepted: Callable[[_Prompt], None]) -> None:
        self.written = True
        accepted(self)

    def _collect(self, client: AcpClient) -> None:
        try:
            self.result["value"] = client.await_prompt(self.pending)
        except BaseException as error:  # noqa: BLE001 - the turn maps every failure below
            self.result["error"] = error

    @property
    def settled(self) -> bool:
        return not self.thread.is_alive()


def _prompt_turn(*, client: AcpClient, pump: _Pump, session_id: str, input_text: str,
                 deadline: float, cancel: CancelFlag, state: _RunState, facts: _RunFacts,
                 fold, notify, activity: AntigravityActivity, denied: Callable[[], int], send_cancel,
                 session: AntigravitySessionProjector | None, initial: bool,
                 inquiry_bridge: InquiryBridge | None, answer_tool: str | None,
                 evidence: RootTurnEvidence | None) -> dict:
    """Send one prompt, fold its updates, steer Host questions in, honor stop feedback.

    The root prompt and every steering prompt run on their own collector threads
    because an ACP response only arrives at that prompt's end; the run loop owns every
    update, the cancel flag, the overall deadline, the Host questions and the role's
    feedback while they stream. The turn is over when the newest prompt has settled and
    every older one has too (or, past a bounded grace, is left to the connection's end).
    """
    if cancel.is_set() or _remaining(deadline) <= 0:
        if _remaining(deadline) <= 0:
            state.deadline_hit = True
        raise NativeError("cancelled" if cancel.is_set() else "deadline",
                          "the owned Antigravity execution was cancelled" if cancel.is_set()
                          else "the run's overall deadline expired before the prompt")
    if session is not None:
        session.record.project(session.start_prompt, session_id, input_text,
                               f"{session_id}/{time.monotonic_ns()}")
    state.root_model_activity = False
    state.initial_request_attempted = True
    if initial:
        # False until the collector reports the root frame written; it stays False
        # when the request could not even be queued.
        state.native_request_sent = False

    prompts: list[_Prompt] = []
    attempted: dict[str, _Prompt] = {}

    recorded_usage: set[_Prompt] = set()
    delivered: set[str] = set()

    def accepted(prompt: _Prompt) -> None:
        # The collector reports the write, which alone does not prove native takeover.
        if prompt.role == "correction":
            state.correction_count += 1
        elif prompt.role == "root":
            state.native_request_sent = True

    def start(text: str, role: str, inquiry: dict | None = None) -> _Prompt:
        prompt = _Prompt(client, session_id, text, timeout=_remaining(deadline), role=role,
                         inquiry=inquiry, accepted=accepted)
        prompts.append(prompt)
        prompt.thread.start()
        return prompt

    def record_usage() -> None:
        for prompt in prompts:
            if prompt in recorded_usage:
                continue
            settled = prompt.settled
            response = prompt.pending.message
            if response is None and not settled:
                continue
            recorded_usage.add(prompt)
            state.settled_prompts += 1
            value = response.get("result") if response is not None else None
            usage = value.get("usage") if isinstance(value, dict) else None
            if isinstance(usage, dict):
                state.usages.append(usage)
            else:
                state.missing_usage_prompts += 1

    def deliver(prompt: _Prompt) -> None:
        inquiry_id = prompt.inquiry["inquiryId"]
        if inquiry_id not in delivered:
            inquiry_bridge.deliver_native(inquiry_id, {
                "sessionId": session_id, "method": "session/prompt",
                "requestId": prompt.pending.request_id})
            if inquiry_bridge.error and inquiry_bridge.error.startswith("journal-unavailable"):
                raise NativeError("inquiry-journal-unavailable", inquiry_bridge.error)
            delivered.add(inquiry_id)

    def record_answer(receipt: dict, call_id: str) -> None:
        prompt = attempted.get(receipt["inquiryId"])
        if prompt is not None:
            deliver(prompt)
        inquiry_bridge.record_answer(receipt, call_id)

    if inquiry_bridge is not None and evidence is not None:
        evidence.on_answer = record_answer

    activity.note_prompt()
    # A correction is the role's next prompt on the same session, after the first.
    start(input_text, "root" if initial else "correction")
    interrupted = False
    interrupted_at = 0.0
    newest_settled_at: float | None = None
    denied_seen = -1

    try:
        while True:
            running = any(not prompt.settled for prompt in prompts)
            record_usage()
            if inquiry_bridge is not None and inquiry_bridge.error \
                    and inquiry_bridge.error.startswith("journal-unavailable"):
                raise NativeError("inquiry-journal-unavailable", inquiry_bridge.error)
            for prior, prompt in zip(prompts, prompts[1:]):
                if not prompt.written or prompt.inquiry["inquiryId"] in delivered:
                    continue
                # A refusal can be on the reader before the collector reports it.
                response = prompt.pending.message
                prior_response = prior.pending.message
                if (response is not None and "result" in response) or (
                        response is None and not prompt.pending.event.is_set() and not prompt.settled
                        and prior_response is not None and "result" in prior_response):
                    deliver(prompt)
            if not running:
                if pump.empty():
                    break
            elif not interrupted and (cancel.is_set() or _remaining(deadline) <= 0):
                if _remaining(deadline) <= 0:
                    state.deadline_hit = True
                if any(prompt.written for prompt in prompts):
                    send_cancel(session_id)
                    interrupted, interrupted_at = True, time.monotonic()
            elif interrupted:
                if time.monotonic() - interrupted_at > _ABANDON_SECONDS:
                    raise NativeError("cancelled" if cancel.is_set() else "deadline",
                                      "the native prompt did not answer after the interrupt")
            elif prompts[-1].settled:
                if newest_settled_at is None:
                    newest_settled_at = time.monotonic()
                elif time.monotonic() - newest_settled_at > _SUPERSEDED_GRACE_SECONDS:
                    break
            else:
                newest_settled_at = None
                if (inquiry_bridge is not None and evidence is not None and answer_tool is not None
                        and pump.empty()):
                    for entry in inquiry_bridge.pending_inquiries():
                        inquiry_id = entry["inquiryId"]
                        if inquiry_id in attempted:
                            continue
                        text = _steering_text(entry, answer_tool)
                        if (evidence.finishing or cancel.is_set() or _remaining(deadline) <= 0
                                or prompts[-1].pending.event.is_set() or not pump.empty()):
                            break
                        prompt = start(text, "steer", entry)
                        attempted[inquiry_id] = prompt
                        state.steered_prompts += 1
                        if session is not None:
                            session.record.project(session.start_prompt, session_id, text,
                                                   str(prompt.pending.request_id))
            try:
                message = pump.get(timeout=0.05)
            except queue.Empty:
                message = None
            if (message is not None and fold(message)) or denied() != denied_seen:
                denied_seen = denied()
                notify()
    finally:
        record_usage()
        for prompt in prompts[:-1]:
            if not prompt.settled or "error" in prompt.result:
                state.superseded_unsettled += 1
                facts.note_unknown("superseded-prompt-unsettled")
    root, newest = prompts[0], prompts[-1]
    if not newest.settled:
        raise NativeError("cancelled" if cancel.is_set() else "deadline" if state.deadline_hit
                          else "invalid-protocol", "the native prompt did not settle")
    if initial and not root.written:
        state.native_request_sent = False
    error = newest.result.get("error")
    if error is not None:
        if isinstance(error, AcpRequestError):
            if initial:
                state.native_admission_error = admission_error(error.method, error.error)
            raise NativeError("native-prompt-refused", "the native agent refused the root prompt") from None
        if isinstance(error, AcpConnectionClosed):
            raise NativeError("transport-error", "the native agent connection ended during the prompt")
        if isinstance(error, AcpTimeout):
            if state.deadline_hit or _remaining(deadline) <= 0:
                state.deadline_hit = True
                raise NativeError("deadline", "the run's overall deadline expired during the prompt")
            if cancel.is_set():
                raise NativeError("cancelled", "the owned Antigravity execution was cancelled")
            raise NativeError("invalid-protocol", "the native prompt exceeded its budget without a deadline")
        raise error
    value = newest.result.get("value")
    return value if isinstance(value, dict) else {}


def _settle_stop_reason(state: _RunState, stop_reason: object) -> str | None:
    """Map the native stop reason to the run's end; ``None`` means success.

    A prompt that returns without a readable stop reason is a real unknown end: the
    state keeps that fact, the carrier still closes the session and collects its
    evidence, and no unreadable end ever becomes a completed turn or a refusal of the
    run. ``end_turn`` is the native turn's end; the turn counts as completed only once
    its carrier verified what it delivered.
    """
    if not isinstance(stop_reason, str) or not stop_reason:
        state.status = "unknown"
        state.reason = UNREAD_STOP_REASON
        state.error_text = "the native prompt returned no readable stop reason"
        return UNREAD_STOP_REASON
    state.prompt_stop_reason = stop_reason
    if stop_reason == "end_turn":
        return None
    state.turn_status = "failed"
    if stop_reason == "cancelled":
        return "native-cancelled"
    return _END_REASONS.get(stop_reason, "native-stop")


def _close_session(client: AcpClient, session_id: str, *, deadline: float,
                   cancel: Callable[[], bool] | None = None) -> None:
    """Await the required close fact under the supplied deadline."""
    _native_call(lambda: client.close_session(session_id, timeout=min(CLOSE_TIMEOUT, _remaining(deadline)),
                                               cancel=cancel),
                 code="session-close-unconfirmed",
                 message="the native session close was not acknowledged", deadline=deadline)


def run(request: RunRequest, *, observer: Callable[[Mapping[str, Any]], RunFeedback],
        services: Any, cancelled: Callable[[], bool]) -> RunResult:
    """Run one native Antigravity execution: the single native path of this harness."""
    micro_task = bool(request.session_services)
    # The continuation is the request's own fact: only the micro task Worker carrier
    # resumes a native session; the fast and review carriers rebuild a fresh root
    # session whatever they carry.
    mode, previous = _continuation_of(request)
    deadline = execution_deadline(request.budget.timeout_seconds)
    cancel = CancelFlag(cancelled)
    invocation_root = ensure_private_dir(Path(request.private_state.invocation_root))
    native_root = ensure_private_dir(Path(request.private_state.native_root))
    state = _RunState()
    facts = _RunFacts(state.unknown_counts)
    service_routes = _service_mcp_routes(services) if micro_task else {}
    all_mcp_routes = {**service_routes, **_snapshot_mcp_routes(request)}
    state.mounted_mcp_routes = service_routes
    tools = AntigravityToolFacts({"harness": HARNESS, "taskId": request.identity.task_id,
                                  "attemptId": request.identity.attempt_id,
                                  "generation": request.identity.generation},
                                 state_dir=Path(request.private_state.state_dir),
                                 session_tools=_snapshot_tools(request),
                                 mcp_routes=all_mcp_routes)
    activity = AntigravityActivity(mcp_routes=all_mcp_routes)
    session_record = (SessionRecord(request.session_record_path, request.identity.attempt_id,
                                    redactor=request._redactor,
                                    failure=request.session_record_failure.to_payload()
                                    if request.session_record_failure is not None else None)
                      if request.session_record_path is not None else None)
    with (session_record.protect() if session_record is not None else nullcontext()):
        session = (session_record.project(AntigravitySessionProjector, session_record)
                   if session_record is not None else None)
        # The realtime inquiry owner lives in this process because only it holds the
        # native connection; it commits questions and journals delivered/answered state
        # after native acceptance and verified receipts.
        inquiry_bridge: InquiryBridge | None = None
        if micro_task and services.inquiry is not None:
            inquiry_bridge = make_inquiry_bridge(
                identity={"taskId": request.identity.task_id,
                          "attemptId": request.identity.attempt_id,
                          "generation": request.identity.generation,
                          "turnId": request.identity.turn_id},
                journal_path=services.inquiry["resultsPath"], redactor=request._redactor,
                attention_path=services.mount.bridge.get("attentionPath"), live=services.live)
            inquiry_bridge.start()
        level_policy = AntigravityPermissionPolicy()
        policy = level_policy
        if micro_task:
            _arm(level_policy, request, tools=services.mount.qualified_tools,
                 mcp_routes=service_routes, mode_values=None)
            # Refused native requests are attention, so the role's completion rule can
            # refuse a ``completed`` outcome while one is unresolved.
            policy = _AttentionPolicy(level_policy, AttentionRecorder(
                Path(services.mount.bridge["attentionPath"]),
                identity=services.mount.bridge["identity"],
                redactor=request._redactor,
                requests=inquiry_bridge.attention if inquiry_bridge is not None else None,
                on_record=inquiry_bridge.publish_attention if inquiry_bridge is not None else None))
        else:
            _arm(level_policy, request, tools=(), mode_values=None)
        client: AcpClient | None = None
        sessions: list[str] = []
        raw_answer: str | None = None
        drained: bool | None = None
        pump: _Pump | None = None

        def denied_count() -> int:
            if client is None:
                return 0
            return client.facts()["deniedInteractionCount"] + level_policy.refusals

        def notify(*, settled: bool = False, raw: str | None = None) -> RunFeedback:
            feedback = observer(facts.mapping(tool_calls=tools.tool_calls, settled=settled,
                                              model_responded=state.model_responded,
                                              raw_answer=raw, denied=denied_count(),
                                              session_tool_calls=tools.session_tool_calls,
                                              read_tool_violations=tools.evidence.read_tool_violations
                                              if request.snapshot_query is not None else 0))
            if feedback.action == "stop":
                raise ObserverInterrupt()
            return feedback

        assistant = _AssistantText(bounded=not micro_task)

        def fold(message: object) -> bool:
            state.event_count += 1
            if session is not None:
                session.record.project(session.observe_notification, message)
            if isinstance(message, dict):
                params = message.get("params")
                if isinstance(params, dict) and params.get("sessionId") == activity.session_id:
                    assistant.text(message)
            return _fold_update(message, state, facts=facts, tools=tools, activity=activity,
                                evidence=state.round_evidence, inquiry_bridge=inquiry_bridge)

        def send_cancel(session_id: str | None) -> None:
            if client is None or session_id is None or state.interrupt_requested:
                return
            state.interrupt_requested = True
            state.interrupt_basis = ("observer-request" if state.observer_stopped
                                     else "deadline-budget" if state.deadline_hit
                                     else "session-cancel-notification")
            try:
                client.cancel(session_id, timeout=10.0)
            except (AcpTimeout, AcpConnectionClosed, BoardError):
                pass  # the stop collection still owns the group; the cancel is a transport fact

        try:
            if micro_task and mode == "native-session":
                # Eligibility confirms existence only: the private micro task binding this
                # run itself wrote for that exact session, micro task, checkout and
                # configuration. Nothing vendor-side is statically proven here, and a
                # missing or foreign binding fails the run before any process exists.
                _admit_resume(request, previous)
            client = _launch_agent(argv=_launch_flags(request), cwd=request.cwd,
                                   invocation_root=invocation_root, permission_policy=policy)
            state.harness_version = _initialize(client, state.native_facts, deadline, cancel)
            pump = _Pump(client.connection)
            common = dict(client=client, pump=pump, request=request, deadline=deadline, cancel=cancel,
                          state=state, facts=facts, tools=tools, activity=activity, sessions=sessions,
                          fold=fold, notify=notify, denied=denied_count, send_cancel=send_cancel,
                          session=session, policy=level_policy, assistant=assistant)
            if micro_task:
                _micro_task_round(services=services, inquiry_bridge=inquiry_bridge, **common)
                if state.status != "unknown":
                    state.status = "ok"
                    notify(settled=True)
            else:
                raw_answer = _final_message_rounds(**common)
                if state.status != "unknown":
                    state.status = "ok"
        except ObserverInterrupt:
            state.status = "cancelled"
            state.reason = "observer-interrupt"
            state.observer_stopped = True
            send_cancel(sessions[-1] if sessions else None)
        except (NativeError, ReceiptError, WorkingDirectoryRejected) as error:
            state.spawn_failure = getattr(error, "spawn_evidence", None)
            state.status = "cancelled" if error.code in ("cancelled", "native-cancelled") else "error"
            state.reason = error.code
            state.error_text = str(error)[:512]
            if isinstance(error, WorkingDirectoryRejected):
                state.working_directory_rejection = WorkingDirectoryRejection(**error.reason["params"])
            send_cancel(sessions[-1] if sessions else None)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            state.status = "error"
            state.reason = "invalid-native-result"
            state.error_text = "the native execution returned invalid or incomplete data"
        finally:
            drained = _collect(client=client, pump=pump, state=state, tools=tools, sessions=sessions,
                               deadline=deadline, cancel=cancel, fold=fold, notify=notify)
            if inquiry_bridge is not None:
                # Closing before the process disappears keeps an after-end question honest
                # instead of leaving a dangling observation; the reports are retained as
                # evidence references whatever the run's end was.
                inquiry_bridge.close()
                state.inquiry = inquiry_bridge.report()
                state.attention = inquiry_bridge.attention_report()
        if session is not None:
            session.record.project(session.close)
        state.last_assistant = assistant.value() or assistant.closed
        continuation = None
        if micro_task and sessions:
            if (state.turn_status == "incomplete" and state.initial_request_attempted
                    and not state.interrupted_turn_closed):
                state.turn_status = "failed"
            if state.binding is not None:
                _write_checkpoint(request, state, sessions[-1])
            # The reusable binding needs the verified turn or the acknowledged
            # cancellation, plus the really-gone group.
            settled_turn = ((state.status == "ok" and state.provenance is not None)
                            or (state.status == "cancelled" and state.interrupted_turn_closed))
            continuation = ContinuationFacts(
                resumable=bool(settled_turn and state.binding is not None
                               and state.stop.get("shutdown") is True))
        if not micro_task and sessions and state.stop.get("shutdown") is True:
            # Ephemeral Router/maintenance calls leave a conversation in the user's
            # Antigravity store until cleaned; remove it once the agent is confirmed gone.
            if not _clean_ephemeral_session(sessions[-1], cwd=request.cwd):
                state.stop["shutdown"] = False
                state.stop["group_observed"] = "unknown"
        return _build_result(request, state=state, tools=tools, activity=activity, client=client,
                             sessions=sessions, raw_answer=raw_answer, invocation_root=invocation_root,
                             assistant=state.last_assistant, drained=drained, continuation=continuation,
                             refusals=level_policy.refusals,
                             stderr_mirror=services.native_stderr if micro_task else None).model_copy(
                                 update={"session_record_failure": SessionRecordFailure(**session_record.failure)
                                         if session_record is not None and session_record.failure is not None
                                         else request.session_record_failure})


def _admit_resume(request: RunRequest, previous: str | None) -> None:
    """Confirm the private binding, and the carried checkpoint, of a native continuation."""
    try:
        binding = decode_strict_json(read_bytes(
            _binding_path(Path(request.private_state.native_root), previous)))
    except (OSError, ValueError, BoardError):
        raise NativeError("native-resume-unavailable",
                          "the previous native session has no private micro task binding") from None
    if binding != _micro_task_binding(request, previous):
        raise NativeError("native-resume-unavailable",
                          "the previous native session does not match this micro task, checkout and buddy")
    checkpoint = request.continuation.checkpoint if request.continuation is not None else None
    if checkpoint is None:
        return
    try:
        stored = decode_strict_json(read_bytes(
            attempt_root(Path(request.private_state.state_dir), HARNESS, request.identity.task_id,
                         checkpoint.attempt_id) / CHECKPOINT_NAME))
    except (OSError, ValueError, BoardError):
        stored = None
    # An ACP turn has no native turn id, so the checkpoint's other three facts are
    # compared: the attempt whose checkpoint it is, the input it bound and the session.
    if (not isinstance(stored, dict) or stored.get("sessionId") != previous
            or stored.get("inputSha256") != checkpoint.input_sha256):
        raise NativeError("native-resume-unavailable",
                          "the carried checkpoint does not match the previous native session")


# -- the two carriers ---------------------------------------------------------------


def _validate_root_session_id(session_id: str) -> None:
    if len(session_id) > MAX_SESSION_ID:
        raise NativeError("invalid-protocol", "the native session identity exceeds the protocol limit")


def _admit_session(snapshot: object, state: _RunState, tools: AntigravityToolFacts,
                   activity: AntigravityActivity, sessions: list, *,
                   expected: str | None = None) -> tuple[str, dict]:
    """Take the root session's identity from the driver's own session receipt.

    A resume answer normally carries no session id, so the requested identity is the
    root and an echoed one must agree with it; a new session's answer must carry one.
    """
    echoed = snapshot.get("sessionId") if isinstance(snapshot, dict) else None
    if expected is not None:
        if isinstance(snapshot, dict) and "sessionId" in snapshot and (
                not isinstance(echoed, str) or echoed != expected):
            raise NativeError("wrong-native-session",
                              "the resumed native session identity differs from the requested session")
        session_id = expected
    else:
        if not isinstance(echoed, str) or not echoed:
            raise NativeError("wrong-native-session", "the native agent did not open a root session")
        session_id = echoed
    _validate_root_session_id(session_id)
    state.session_opened = True
    sessions.append(session_id)
    tools.add_root(session_id)
    activity.session_id = session_id
    return session_id, snapshot if isinstance(snapshot, dict) else {}


def _open_session(*, client: AcpClient, request: RunRequest, servers: list,
                  state: _RunState, tools: AntigravityToolFacts, activity: AntigravityActivity,
                  sessions: list, deadline: float, cancel: CancelFlag) -> tuple[str, dict]:
    """The one session-open site: a fresh root session with this run's mounts."""
    snapshot = _native_call(lambda: client.new_session(request.cwd, mcp_servers=servers,
                                                       timeout=min(SESSION_TIMEOUT, _remaining(deadline)),
                                                       cancel=cancel.is_set),
                            code="session-open-failed", message="the native session could not be created",
                            deadline=deadline)
    return _admit_session(snapshot, state, tools, activity, sessions)


def _resume_session(*, client: AcpClient, request: RunRequest, servers: list,
                    state: _RunState, tools: AntigravityToolFacts, activity: AntigravityActivity,
                    sessions: list, previous: str, deadline: float, cancel: CancelFlag) -> tuple[str, dict]:
    """The one session-resume site: the exact previous root session, remounted.

    A refusal means the session is gone from the user's store or cannot be loaded, and
    the turn ends without a new-session fallback. The mounts are this attempt's own:
    the completion service the prompt verifies against is the one this request bound,
    never the previous attempt's.
    """
    _validate_root_session_id(previous)
    snapshot = _native_call(
        lambda: client.resume_session(previous, request.cwd, mcp_servers=servers,
                                      timeout=min(SESSION_TIMEOUT, _remaining(deadline)), cancel=cancel.is_set),
        code="native-resume-unavailable", message="the previous Antigravity session could not be resumed",
        deadline=deadline)
    return _admit_session(snapshot, state, tools, activity, sessions, expected=previous)


def _prepare_turn(*, client: AcpClient, request: RunRequest, session_id: str, snapshot: dict,
                  state: _RunState, policy: AntigravityPermissionPolicy, deadline: float, cancel: CancelFlag) -> None:
    """Select the model and thought level, then the permission level's mode."""
    state.configured = True
    # The model selection refuses an unread selector list before any mode is set, so the
    # modes read here come from the same declared list that admitted the model.
    state.checked = _configure(client, session_id, snapshot, request.buddy, state.native_facts, deadline, cancel)
    mode_values = _option_values(_session_options(snapshot), MODE_OPTION)
    _arm(policy, request, tools=state.mounted_tools,
         mcp_routes=state.mounted_mcp_routes, mode_values=mode_values)
    state.policy_requested = _policy_fact(request, mode_values)
    if request.permission != "full":
        _set_mode(client, session_id, state.policy_requested["mode"], state.native_facts, deadline, cancel)


def _final_message_rounds(*, client: AcpClient, pump: _Pump, request: RunRequest,
                          deadline: float, cancel: CancelFlag, state: _RunState, facts: _RunFacts,
                          tools: AntigravityToolFacts, activity: AntigravityActivity,
                          sessions: list, fold, notify, denied, send_cancel,
                          session: AntigravitySessionProjector | None,
                          policy: AntigravityPermissionPolicy,
                          assistant: _AssistantText) -> str | None:
    """The final-message carrier: one root session, one prompt per executed correction.

    The scope only decides the native switches and mode; the value carrier follows the
    run's own service binding alone. Each round takes its answer from that round's
    message chunks and offers the settled fact to the role observer, whose correction —
    how often is the role's rule — is the next prompt on the same native session, with
    the mounted query entry and the same total deadline (ADR-035 decision 8).
    """
    # The mounted snapshot service rides on the request, never on a Worker completion
    # binding: every scope that reaches this carrier mounts it under the fixed server
    # name (ADR-035 decision 3).
    servers = [stdio_mcp_entry(request.snapshot_query)] if request.snapshot_query is not None else []
    session_id, snapshot = _open_session(client=client, request=request, servers=servers,
                                         state=state, tools=tools, activity=activity,
                                         sessions=sessions, deadline=deadline, cancel=cancel)
    _prepare_turn(client=client, request=request, session_id=session_id, snapshot=snapshot,
                  state=state, policy=policy, deadline=deadline, cancel=cancel)
    input_text = request.input_text
    while True:
        assistant.reset()
        value = _prompt_turn(client=client, pump=pump, session_id=session_id, input_text=input_text,
                             deadline=deadline, cancel=cancel, state=state, facts=facts, fold=fold,
                             notify=notify, activity=activity, denied=denied, send_cancel=send_cancel,
                             session=session, initial=not state.initial_request_attempted,
                             inquiry_bridge=None, answer_tool=None, evidence=None)
        failure = _settle_stop_reason(state, value.get("stopReason"))
        if state.status == "unknown":
            # The turn's end could not be read: the session still closes and the stream
            # still drains, but no answer of an unreadable turn is ever published as
            # settled.
            tools.close_root(session_id)
            _close_session(client, session_id, deadline=deadline, cancel=cancel.is_set)
            return None
        if failure is not None:
            raise NativeError(failure, f"the native turn stopped with reason {state.prompt_stop_reason!r}")
        raw = assistant.value()
        feedback = notify(settled=True, raw=raw)
        if feedback.action == "correct":
            input_text = feedback.input_text
            continue
        tools.close_root(session_id)
        _close_session(client, session_id, deadline=deadline, cancel=cancel.is_set)
        return raw


def _micro_task_round(*, client: AcpClient, pump: _Pump, request: RunRequest,
                      services: SessionServices, deadline: float, cancel: CancelFlag,
                      state: _RunState, facts: _RunFacts, tools: AntigravityToolFacts,
                      activity: AntigravityActivity, sessions: list,
                      inquiry_bridge: InquiryBridge | None,
                      fold, notify, session: AntigravitySessionProjector | None,
                      denied, send_cancel, policy: AntigravityPermissionPolicy,
                      assistant: _AssistantText) -> None:
    """The micro task completion-tool carrier: one root turn, one verified receipt.

    The same session-open, configuration and prompt sites run with the mounted session
    service; the value is the signed receipt's outcome and nothing else. A
    ``native-session`` continuation resumes the exact previous root session instead of
    opening one; notifications that arrived before the resume answer are replayed
    history and are drained as bootstrap before the prompt, so the old turns' tool,
    model-start, completion and activity facts stay out of this turn. A failed or refused
    finish call keeps the turn alive for the root's own corrected retry. The inquiry
    owner activates with the root session and closes at settlement: an idle or finished
    agent is never woken for a question.
    """
    mount = services.mount
    state.mounted_tools = mount.qualified_tools
    mode, previous = _continuation_of(request)
    if mode == "native-session":
        session_id, snapshot = _resume_session(client=client, request=request,
                                               servers=list(mount.mcp_servers), state=state,
                                               tools=tools, activity=activity, sessions=sessions,
                                               previous=previous, deadline=deadline, cancel=cancel)
        # The ordering boundary of the public protocol: every notification the agent
        # sent before its resume answer is replayed history, already enqueued by the
        # reader thread in order; draining it here keeps the old turns' facts out of
        # this turn while retaining their count as the run's own bootstrap fact.
        state.bootstrap_updates = len(pump.drain())
    else:
        session_id, snapshot = _open_session(client=client, request=request,
                                             servers=list(mount.mcp_servers),
                                             state=state, tools=tools, activity=activity,
                                             sessions=sessions, deadline=deadline, cancel=cancel)
    _bind_session(request, state, session_id)

    def accept_finish_receipt(receipt: dict) -> None:
        # Published the moment the receipt becomes this turn's fixed answer: the
        # session-tools bridge reads this marker to answer a repeated finish call with
        # the truth instead of a second receipt.
        private_json(Path(mount.bridge["finishAcceptedPath"]),
                     {"receiptId": receipt["receiptId"]}, exclusive=True)

    evidence = RootTurnEvidence(
        session_id, mount.finish_tool, mount.bridge,
        answer_name=mount.answer_tool,
        validate_outcome=services.validate_outcome, mounted_tools=mount.bare_tools,
        on_finish_receipt=accept_finish_receipt,
        mcp_routes=_service_mcp_routes(services))
    state.round_evidence = evidence
    if inquiry_bridge is not None:
        inquiry_bridge.activate(session_id)
    _prepare_turn(client=client, request=request, session_id=session_id, snapshot=snapshot,
                  state=state, policy=policy, deadline=deadline, cancel=cancel)
    publisher = ActivityPublisher(services.live.publish_activity if services.live else None)

    def micro_task_fold(message: object) -> bool:
        changed = fold(message)
        if changed:
            publisher.publish(activity.payload())
        return changed

    value = _prompt_turn(client=client, pump=pump, session_id=session_id, input_text=request.input_text,
                         deadline=deadline, cancel=cancel, state=state, facts=facts, fold=micro_task_fold,
                         notify=notify, activity=activity, denied=denied, send_cancel=send_cancel,
                         session=session, initial=True, inquiry_bridge=inquiry_bridge,
                         answer_tool=mount.answer_tool, evidence=evidence)
    if value.get("stopReason") == "cancelled":
        # A cancelled turn owes no finish receipt; the reason, not a missing tool, is
        # what the turn's end means.
        state.prompt_stop_reason = "cancelled"
        state.turn_status = "failed"
        if state.interrupt_requested:
            # The interrupt was acknowledged. Persist the stopped session with its own
            # bounded close so it can be resumed by a later attempt.
            _close_session(client, session_id, deadline=time.monotonic() + CLOSE_TIMEOUT)
            state.interrupted_turn_closed = True
            state.turn_status = "interrupted"
        raise NativeError("native-cancelled", "the native root turn stopped cancelled")
    failure = _settle_stop_reason(state, value.get("stopReason"))
    if state.status == "unknown":
        # The end is a real unknown: the session close still completes, but the turn is
        # never settled, so no receipt becomes a turn, no provenance is written and no
        # resumable binding is established.
        state.turn_status = "failed"
        _close_session(client, session_id, deadline=deadline, cancel=cancel.is_set)
        return
    if failure is not None:
        raise NativeError(failure, f"the native turn stopped with reason {state.prompt_stop_reason!r}")
    evidence.settle(state.event_count, value.get("stopReason"))
    if inquiry_bridge is not None:
        # Stop accepting questions the instant the root turn settled: an idle or finished
        # agent is never woken for a question.
        inquiry_bridge.close()
    activity.phase = "finishing"
    publisher.publish(activity.payload())
    _close_session(client, session_id, deadline=deadline, cancel=cancel.is_set)
    # The close was acknowledged: the accepted finish's ordered native evidence is
    # complete and is retained for the role's turn record.
    state.provenance = evidence.provenance(close_ordinal=state.event_count,
                                           event_count=state.event_count,
                                           steered_prompts=state.steered_prompts)
    state.turn_status = "completed"


# -- collection, stop facts and the result --------------------------------------------


def _collect(*, client: AcpClient | None, pump: _Pump | None, state: _RunState,
             tools: AntigravityToolFacts, sessions: list, deadline: float, cancel: CancelFlag,
             fold, notify) -> bool | None:
    """Stop the owned group and read every late frame; unknown stays unknown.

    Each late fact reaches the role observer. Completeness also requires a clean EOF
    and no dropped protocol frames. The owned handle supplies the stop sequence.
    """
    if client is None:
        return None
    try:
        shutdown = client.shutdown(drain_seconds=_DRAIN_SECONDS, settle_seconds=_SETTLE_SECONDS)
    except BaseException:
        shutdown = stop_evidence(client.handle)
    drained_complete = _drain_late(pump, state, fold, notify)
    if cancel.is_set() and state.status == "ok":
        state.status = "cancelled"
        state.reason = "cancelled"
        state.error_text = "the owned Antigravity execution was cancelled"
    state.stop = {
        "shutdown": bool(shutdown.get("shutdownConfirmed")),
        "group_observed": shutdown.get("groupObserved"),
        "leader_exited": shutdown.get("leaderExited"),
        "exit_code": shutdown.get("leaderExitCode"),
    }
    if client.connection.reader_error is not None:
        state.status = "error"
        state.reason = "transport-error"
        state.error_text = "the native ACP reader failed before the stream was complete"
        state.provenance = None
        return False
    return drained_complete and client.connection.eof.is_set() and client.connection.protocol_fault_count == 0


def _drain_late(pump: _Pump | None, state: _RunState, fold, notify) -> bool:
    """Fold every buffered frame after EOF and hand each new fact to the role.

    The role observer still rules on late facts: a fact that reaches it during this tail
    is judged like any other, so a no-tool role can still refuse the run — its stop here
    cancels the run (the native turn already ended) and marks the stream incomplete. A
    fold failure keeps the retained facts but leaves the stream unproven; nothing in this
    tail can drop a fact or the whole result.
    """
    if pump is None:
        return False
    complete = True
    role_stopped = False
    for message in pump.drain():
        try:
            changed = fold(message)
        except (NativeError, ReceiptError, BoardError):
            complete = False
            continue
        if changed and not role_stopped:
            try:
                notify()
            except ObserverInterrupt:
                complete = False
                role_stopped = True
                state.observer_stopped = True
                if state.status == "ok":
                    state.status = "cancelled"
                    state.reason = "observer-interrupt"
            except BoardError:
                complete = False
    return complete


_json_package = shape_guard(OptionalFrozenJsonAt(MAX_SCHEMA_BYTES))
_tool_package = shape_guard(ToolEvidencePackage)
_usage_package = shape_guard(UsagePackage)
_message_package = shape_guard(LastAssistantMessagePackage)
_activity_package = shape_guard(ActivityPackage)


def _usage(usages: list, *, completeness: str) -> dict | None:
    """Sum every settled prompt's usage into the attempt's package.

    Antigravity CLI 1.5.22 reports ``inputTokens`` without the cache counters
    (``inputTokens + cachedReadTokens + outputTokens == totalTokens``), so the basis is
    ``excludes-cached`` and the shared normalizer adds the cache once. A split counter
    is summed only when every contributing prompt reported it; nothing is ever
    synthesized for a prompt that did not.
    """
    records = [usage for usage in usages if isinstance(usage, dict)]

    def total(key: str) -> int | None:
        values = [record.get(key) for record in records]
        return sum(values) if values and all(type(value) is int for value in values) else None

    input_tokens, output_tokens = total("inputTokens"), total("outputTokens")
    if input_tokens is None and output_tokens is None:
        return None
    package = {"inputTokens": input_tokens, "outputTokens": output_tokens,
               "inputBasis": "excludes-cached", "source": USAGE_SOURCE, "scope": "attempt",
               "completeness": completeness, "nativeRecords": len(records),
               "coverage": "native-attempt"}
    for native, canonical in (("cachedReadTokens", "cacheReadTokens"),
                              ("cachedWriteTokens", "cacheWriteTokens"),
                              ("thoughtTokens", "reasoningOutputTokens")):
        if (value := total(native)) is not None:
            package[canonical] = value
    return package


def _native_evidence_facts(state: _RunState) -> NativeEvidence | None:
    """This run's unread readbacks and unknown notifications.

    Only the run's own recorded facts are projected: every unrecognized shape fact of
    :func:`_note_native_shape` — the readbacks included — becomes its closed
    unconfirmed-fact name, and every genuinely unknown notification kind the update pump
    counted becomes a bounded kind count. A run with no fact carries no outlet.
    """
    unconfirmed = tuple(
        name for kind, name in UNREAD_SHAPE_KINDS.items()
        if isinstance(state.native_facts.get(kind), dict)
        and state.native_facts[kind].get("status") == "unknown")
    if not unconfirmed and not state.unknown_counts:
        return None
    return NativeEvidence(
        unknown_events=UnknownEvents(counts_by_type=dict(state.unknown_counts),
                                     total=sum(state.unknown_counts.values()))
        if state.unknown_counts else None,
        unconfirmed=unconfirmed)


def _group_state(stop: dict) -> str:
    observed = stop.get("group_observed")
    return "gone" if stop.get("shutdown") else ("alive" if observed == "alive" else "unknown")


def _build_result(request: RunRequest, *, state: _RunState, tools: AntigravityToolFacts,
                  activity: AntigravityActivity, client: AcpClient | None, sessions: list,
                  raw_answer: str | None, invocation_root: Path, assistant: str | None,
                  drained: bool | None, refusals: int, continuation: ContinuationFacts | None = None,
                  stderr_mirror: str | None = None) -> RunResult:
    """Assemble the factual result; every field reports what actually happened."""
    stop = state.stop
    session_id = sessions[-1] if sessions else None
    native_identity = identity_or_none({"session_id": session_id}) if session_id else None
    if state.status == "ok" and sessions and not stop.get("shutdown"):
        state.status = "error"
        state.reason = "native-shutdown-failed"
        state.error_text = "the native agent did not exit with a confirmed session shutdown"
    if not sessions:
        # No root session was ever opened — three honest shapes, and a missing session
        # never means a missing process: a held client's own group observation, the
        # launch wrapper's finalize evidence when its bookkeeping failed after the child
        # existed, or the one gone whose spawn truly never happened.
        if client is not None:
            stop_native = StopLayer(group_state=_group_state(stop))
        elif state.spawn_failure is not None:
            spawn = state.spawn_failure
            group_state = ("gone" if spawn.get("shutdownConfirmed")
                           else "alive" if spawn.get("groupObserved") == "alive" else "unknown")
            stop_native = StopLayer(group_state=group_state)
        else:
            stop_native = StopLayer(group_state="gone")
    else:
        stop_native = StopLayer(group_state=_group_state(stop))
    interrupt = InterruptEvidence(requested=True if state.interrupt_requested else None,
                                  basis=state.interrupt_basis)
    checked_buddy = CheckedBuddy()
    session_model = None
    if state.configured and state.checked is not None:
        checked = state.checked
        # The provider is this channel's one catalog identity; the model is the
        # session's own confirmed readback and the thought level its readback or, for a
        # model without one, the session's declaration of that model. An unconfirmed
        # readback keeps its value unknown instead of echoing the requested one.
        session_model = checked["model"]
        checked_buddy = CheckedBuddy(
            provider=CheckedValue(value=PROVIDER, basis="catalog-validated"),
            model=CheckedValue(value=checked["model"]) if checked["model"] is not None else None,
            effort=CheckedValue(value=checked["effort"],
                                basis="catalog-validated" if checked["effort"] == DEFAULT_EFFORT
                                else "native-readback") if checked["effort"] is not None else None)
    # The stream is complete on its own evidence: EOF read to the end without a dropped
    # frame or an observer cut, and the opened root turn reached its native end. The
    # business verdict and the group stop are separate facts and never stand in for
    # stream evidence.
    stream_complete = bool(drained is True and sessions and state.prompt_stop_reason)
    evidence = state.round_evidence
    exclude = evidence.verified_delivery() if evidence is not None else frozenset()
    mounted = None
    if state.session_opened and request.snapshot_query is not None:
        mounted = verify_mounted_calls(
            request.snapshot_query, tools.snapshot_calls, tools.roots, separator=MCP_SEPARATOR)
        stream_complete = stream_complete and mounted is not None
    tool_package = tools.finish(stream_complete, exclude_calls=exclude,
                                verified_session_calls=mounted.keys if mounted is not None else ()
                                ) if state.session_opened else None
    if request.submits_decision:
        value, completion = selection_delivery(
            mounted, bool(tool_package and tool_package["streamComplete"] and state.status == "ok"))
    elif evidence is not None:
        # The value is the signed receipt's outcome and nothing else.
        value, completion = (None, None) if evidence.receipt is None else (
            RunValue(schema_status="valid", parsed=evidence.receipt["outcome"],
                     correction_count=0), CompletionEvidence(stream_end=stream_complete))
    elif raw_answer is None:
        value, completion = None, None
    else:
        value, completion = (RunValue(schema_status="unknown", raw=raw_answer,
                                      correction_count=state.correction_count),
                             CompletionEvidence(stream_end=stream_complete))
    connection_facts = client.facts() if client is not None else {}
    policy = (EffectivePolicy(tools=PolicyFact(requested=_json_package(state.policy_requested)))
              if state.policy_requested is not None else EffectivePolicy())
    if assistant and request._redactor is not None:
        assistant = request._redactor.redact_text(assistant)
    return RunResult(
        identity=request.identity, harness=HARNESS,
        end=RunEnd(status=state.status, reason_code=state.reason,
                   working_directory_rejection=state.working_directory_rejection,
                   native_exit_code=stop.get("exit_code"),
                   message=state.error_text),
        harness_version=state.harness_version,
        native_event_count=state.event_count or None,
        native_evidence=_native_evidence_facts(state),
        model_responded=(True if state.model_responded else
                        False if not state.initial_request_attempted or
                        is_input_too_large(state.native_admission_error) or
                        (drained is True and state.prompt_stop_reason is not None) else None),
        native_request_sent=state.native_request_sent,
        native_admission_error=state.native_admission_error,
        buddy=ResultBuddy(requested=RunBuddy(provider=request.buddy.provider,
                                             model=request.buddy.model,
                                             effort=request.buddy.effort),
                          checked=checked_buddy, session_model=session_model),
        native_identity=native_identity,
        native_requests=NativeRequestsFacts(
            permission_denials=refusals,
            unsupported_requests=connection_facts.get("deniedInteractionCount", 0),
            unsupported_methods=tuple(connection_facts.get("unsupportedMethods") or ())),
        value=value, completion_evidence=completion,
        tool_evidence=_tool_package(tool_package),
        effective_policy=policy,
        usage=_usage_package(_usage(
            state.usages, completeness="complete" if state.status == "ok" and not state.missing_usage_prompts
            and not state.superseded_unsettled else "partial")),
        last_assistant_message=(_message_package({"text": truncate_utf8(assistant, _MAX_ANSWER_BYTES)})
                                if assistant else None),
        activity=(_activity_package(activity.payload())
                  if state.event_count or activity.counts["modelTurns"] else None),
        continuation=continuation,
        stop_evidence=StopEvidence(native=stop_native, interrupt=interrupt),
        evidence_refs=(*_evidence_refs(client, invocation_root, state, request=request,
                                       stderr_mirror=stderr_mirror),
                       *snapshot_coverage_refs(invocation_root, mounted.coverage
                                               if mounted is not None and tool_package["streamComplete"] else None)))


def _evidence_refs(client: AcpClient | None, invocation_root: Path, state: _RunState, *,
                   request: RunRequest, stderr_mirror: str | None = None) -> tuple:
    """The run's retained private evidence: refusal records and protocol facts."""
    refs: list[EvidenceRef] = []

    def retain(kind: str, name: str, value) -> None:
        target = invocation_root / name
        private_json(target, value, exclusive=True)
        raw = read_bytes(target)
        refs.append(EvidenceRef(kind=kind, location=str(target), size_bytes=len(raw),
                                sha256=hashlib.sha256(raw).hexdigest()))

    if state.native_facts:
        retain("antigravity-native-facts", "antigravity-native-facts.json", state.native_facts)
    if state.usages:
        retain("antigravity-prompt-usage", "antigravity-prompt-usage.json",
               {"source": USAGE_SOURCE, "inputBasis": "excludes-cached", "records": state.usages})
    if state.checkpoint is not None:
        # The attempt's checkpoint, already in the attempt root; its digest binds the
        # role's readback to what the driver last wrote.
        path = _checkpoint_path(request)
        raw = read_bytes(path)
        refs.append(EvidenceRef(kind="native-checkpoint", location=str(path), size_bytes=len(raw),
                                sha256=hashlib.sha256(raw).hexdigest()))

    if client is None:
        return tuple(refs)
    connection_facts = client.facts()

    if state.provenance is not None:
        # The accepted finish's ordered native evidence; the role reads it back through
        # the size- and hash-verified reference to build its turn record.
        retain("turn-provenance", "native-provenance.json", state.provenance)
    if state.inquiry is not None:
        retain("inquiry-report", "inquiry-report.json", state.inquiry)
    if state.attention is not None:
        retain("attention-report", "attention-report.json", state.attention)

    facts_path = connection_facts.get("factsPath")
    if facts_path is not None:
        facts_file = Path(facts_path)
        facts_size = native_path(facts_file).stat().st_size
        if facts_size:
            with open_read(facts_file) as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            refs.append(EvidenceRef(kind="acp-connection-facts", location=facts_path,
                                    size_bytes=facts_size, sha256=digest))
    protocol_facts = {key: connection_facts[key] for key in (
        "protocolFaultCount", "unclaimedReplyCount",
        "permissionDecisionCount", "deniedInteractionCount", "notificationCounts",
        "pendingRequestCount", "writeFailureCount", "eof")
        if key in connection_facts}
    if protocol_facts:
        retain("acp-connection-summary", "acp-connection-summary.json", protocol_facts)
    stderr = client.stderr_tail()
    if stderr:
        target = Path(stderr_mirror) if stderr_mirror else invocation_root / "native-stderr.log"
        with native_path(target).open("x", encoding="utf-8") as handle:
            handle.write(stderr)
        raw = read_bytes(target)
        refs.append(EvidenceRef(kind="native-stderr", location=str(target),
                                size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()))
    return tuple(refs)


# -- discovery and session deletion -------------------------------------------------


def _discovery_session(client: AcpClient, cwd: str, deadline: float, cancel: CancelFlag) -> dict | None:
    """One bare session; ``None`` when the agent refused it for a missing login."""
    login_required = object()

    def open_session():
        try:
            return client.new_session(cwd, mcp_servers=[], timeout=min(SESSION_TIMEOUT, _remaining(deadline)),
                                      cancel=cancel.is_set)
        except AcpRequestError as error:
            if error.error.get("code") == AUTHENTICATION_REQUIRED_CODE:
                return login_required
            raise

    snapshot = _native_call(open_session, code="session-open-failed",
                            message="the discovery session could not be created", deadline=deadline)
    if snapshot is login_required:
        return None
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("sessionId"), str) or not snapshot["sessionId"]:
        raise NativeError("catalog-unavailable", "the native agent did not open a discovery session")
    return snapshot


def run_discovery(*, cwd: str, invocation_root: Path, native_root: Path,
                  timeout_seconds: int, cancelled: Callable[[], bool]) -> dict:
    """One model-free native catalog read over a single ``agy acp`` handshake.

    Discovery never sends a prompt, never mounts a session service and never configures
    a model: ``initialize``, one bare ``session/new`` and ``session/close`` are the whole
    read (ADR-037 decision 6). The session's own answer carries the account's model
    selectors and its subscription tier, so no login check, ``agy models`` or credential
    file is read. An agent without a login refuses the session with JSON-RPC ``-32000``:
    the reading then stays unknown with the registered reason every login check of this
    product reports, and no provider, model or tier is invented. The owned process is
    stopped conservatively either way.
    """
    deadline = execution_deadline(timeout_seconds)
    cancel = CancelFlag(cancelled)
    invocation_root = ensure_private_dir(Path(invocation_root))
    ensure_private_dir(Path(native_root))
    client: AcpClient | None = None
    snapshot: dict | None = None
    catalog_value: dict | None = None
    native_facts: dict = {}
    error: NativeError | None = None
    shutdown: dict = {}
    try:
        client = _launch_agent(argv=[], cwd=cwd, invocation_root=invocation_root,
                               permission_policy=AntigravityPermissionPolicy())
        version = _initialize(client, native_facts, deadline, cancel) or "unknown"
        snapshot = _discovery_session(client, cwd, deadline, cancel)
        catalog_value = (_catalog(snapshot, version) if snapshot is not None
                         else _login_required_catalog(version))
        if native_facts:
            catalog_value["warnings"].append({
                "reason": make_reason("catalog.acp-initialize-unreadable"),
                "diagnostic": native_facts})
        if snapshot is not None:
            _close_session(client, snapshot["sessionId"], deadline=deadline, cancel=cancel.is_set)
    except NativeError as caught:
        error = caught
    except BoardError as caught:
        error = NativeError("catalog-unavailable", str(caught.message)[:200])
    finally:
        # The owned process is stopped conservatively whatever the read ended with.
        if client is not None:
            shutdown = client.shutdown(drain_seconds=_DRAIN_SECONDS, settle_seconds=_SETTLE_SECONDS)
    agent_stopped = shutdown.get("shutdownConfirmed") is True
    cleanup_stopped = (agent_stopped and
                       (snapshot is None or _clean_ephemeral_session(snapshot["sessionId"], cwd=cwd)))
    if error is not None:
        # The one stop fact this operation owns: the stopped agent's own collection, or
        # the launch wrapper's evidence when a child existed but never became a client. A
        # failure before any child exists needs no stop. Anything but True is unconfirmed.
        spawn = getattr(error, "spawn_evidence", None)
        error.discovery_shutdown_confirmed = (
            cleanup_stopped if client is not None
            else True if spawn is None else spawn.get("shutdownConfirmed") is True)
        raise error
    if not cleanup_stopped or client.process.returncode != 0:
        message = ("the agy conversations clean process stop is unconfirmed"
                   if agent_stopped and not cleanup_stopped
                   else "the native agent did not exit normally with confirmed session shutdown")
        failed = NativeError("native-shutdown-failed", message)
        failed.discovery_shutdown_confirmed = cleanup_stopped
        raise failed
    return catalog_value


def _clean_ephemeral_session(session_id: str, *, cwd: str) -> bool:
    """Remove an ephemeral discovery or Router conversation; return whether stop is confirmed."""
    try:
        command, launch_environment = _command()
    except NativeError:
        return True
    child_environment = discovery.native_environment(dict(os.environ), command=command)
    child_environment.update(launch_environment)
    owned: list = []
    discovery.probe([*command, "conversations", "clean", "--yes", "--", session_id],
                    child_environment, deadline=time.monotonic() + 10.0, cwd=cwd, owned=owned)
    return owned[0]["shutdown"] is True


def _catalog(snapshot: dict, version: str) -> dict:
    """The account's models and their exact thought levels, from the session's own answer.

    ``configOptions`` names the base models; ``models.availableModels`` lists each one
    the account may run, either as ``{model}-{effort}`` or, for a model with a fixed
    thought level, as the bare model id, which the catalog marks ``default``. Each row is
    ``{"modelId": ..., "name": ...}`` and carries nothing else (Antigravity CLI 1.5.22,
    observed 2026-12-03), so no context window or modality is read or invented. A base
    model the account does not list is not catalogued at all: nothing is invented for it.
    """
    options = snapshot.get("configOptions")
    models_value = snapshot.get("models")
    available = models_value.get("availableModels") if isinstance(models_value, dict) else None
    if not isinstance(options, list):
        return _unread_catalog(version, "options")
    if not isinstance(available, list):
        return _unread_catalog(version, "models")
    levels = _option_values(options, THOUGHT_LEVEL_OPTION)
    listed = {entry["modelId"]: entry for entry in available
              if isinstance(entry, dict) and isinstance(entry.get("modelId"), str) and entry["modelId"]}
    if available and not listed:
        # Not one row carries the declared ``modelId``: the list has another shape, and a
        # reading of no models would be invented, not observed.
        return _unread_catalog(version, "models")
    models = []
    for base, option_name in _option_entries(options, MODEL_OPTION):
        efforts = [level for level in levels if f"{base}-{level}" in listed]
        if not efforts:
            if base not in listed:
                continue
            efforts = [DEFAULT_EFFORT]
        entry = listed.get(f"{base}-{efforts[-1]}", listed.get(base, {}))
        # ``configOptions[id=model]`` carries the base model's own display name without
        # an effort suffix (e.g. "Gemini 4 Neon"), whereas ``availableModels`` entries
        # suffix each tier ("Gemini 4 Neon (XHigh)").
        name = option_name if isinstance(option_name, str) and option_name else entry.get("name")
        models.append({
            "id": base, "name": name if isinstance(name, str) and name else base,
            "efforts": efforts, "contextWindow": None, "inputModalities": [],
            "available": True, "unavailableReason": None})
    if listed and not models:
        return _unread_catalog(version, "options")
    observed_at = utc_now()
    return {
        "source": CATALOG_SOURCE, "harness": HARNESS, "harnessVersion": version,
        "discoveredAt": observed_at,
        "providers": [{"provider": PROVIDER, "displayName": "Antigravity", "harness": HARNESS,
                       # The account's one subscription funds every model it exposes.
                       "billing": antigravity_tier(snapshot.get("_meta"), observed_at),
                       "efforts": list(dict.fromkeys(effort for model in models for effort in model["efforts"])),
                       "models": models}],
        "discoveries": [{"harness": HARNESS, "status": "complete", "accountStatus": "confirmed"}],
        "warnings": [],
    }


def _login_required_catalog(version: str) -> dict:
    """No reading at all: the agent refused the session for a missing login.

    The account is neither confirmed nor one a harness runs without, and the stop
    of the refused agent is checked like the stop after a recognized read.
    """
    return {
        "source": CATALOG_SOURCE, "harness": HARNESS, "harnessVersion": version,
        "discoveredAt": utc_now(), "providers": [], "warnings": [],
        "discoveries": [{"harness": HARNESS, "status": "unknown", "accountStatus": "unknown",
                         "reason": make_reason("harness.login-required", operation="discover")}],
    }


def _unread_catalog(version: str, shape: str) -> dict:
    """One unrecognized shape: the reading stays unknown, with its reason.

    The receipt is never a complete empty catalog; the session close and the confirmed
    process stop after it are the same checks as a recognized read.
    """
    return {
        "source": CATALOG_SOURCE, "harness": HARNESS, "harnessVersion": version,
        "discoveredAt": utc_now(), "providers": [], "warnings": [],
        "discoveries": [{"harness": HARNESS, "status": "unknown", "accountStatus": "not-applicable",
                         "reason": make_reason(_UNREAD_REASONS[shape])}],
    }


def _not_found(output: bytes, ids: list[str]) -> list[str] | None:
    """The requested ids the command reported absent, or ``None`` for any other failure.

    Every ``Error:`` line must name a requested id; a line naming anything else means the
    failure is not a missing conversation and is not interpreted here.
    """
    found: list[str] = []
    for line in output.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("Error:"):
            continue  # the command's own logging is not a failure statement
        if not line.startswith(_NOT_FOUND_PREFIX) or not line.endswith(_NOT_FOUND_SUFFIX):
            return None
        session_id = line[len(_NOT_FOUND_PREFIX):-len(_NOT_FOUND_SUFFIX)]
        if session_id not in ids or session_id in found:
            return None
        found.append(session_id)
    return found or None


def _clean_batches(command: list[str], ids: list[str]):
    """Leave headroom in the Windows UTF-16 command line, including its NUL."""
    budget = WINDOWS_COMMAND_LINE_LIMIT - 1024

    def units(argv: list[str]) -> int:
        return len(subprocess.list2cmdline(argv).encode("utf-16-le", errors="surrogatepass")) // 2

    base = units(command) + 1
    size = base
    batch: list[str] = []
    for session_id in ids:
        extra = 1 + units([session_id])
        if base + extra > budget:
            raise NativeError("harness.command-line-too-long",
                              "the Antigravity cleanup command cannot fit a conversation ID")
        if size + extra > budget:
            yield batch
            batch = []
            size = base
        batch.append(session_id)
        size += extra
    if batch:
        yield batch


def run_delete_sessions(*, session_ids: list[str], cwd: str, invocation_root: Path,
                        native_root: Path, timeout_seconds: int,
                        cancelled: Callable[[], bool]) -> dict[str, str]:
    """Delete each exact conversation once, without a session start or model turn.

    ``agy conversations clean --yes -- <id...>`` takes a batch of conversation IDs.
    An exit of ``0`` settles the batch. A nonzero exit can identify absent conversations,
    leaving the other IDs in that batch to be settled individually.
    """
    ids = list(dict.fromkeys(session_ids))
    if not ids:
        return {}
    deadline = execution_deadline(timeout_seconds)
    ensure_private_dir(Path(invocation_root))
    command, launch_environment = _command()
    child_environment = discovery.native_environment(dict(os.environ), command=command)
    child_environment.update(launch_environment)
    clean_command = [*command, "conversations", "clean", "--yes", "--"]
    sessions: dict[str, str] = {}
    stopped = True  # No child exists until the first probe creates one.
    try:
        def clean(*targets: str) -> tuple[object, bytes]:
            nonlocal stopped
            if cancelled():
                raise NativeError("cancelled", "the native session deletion was cancelled")
            owned: list = []
            code, output = discovery.probe([*clean_command, *targets],
                                           child_environment, deadline=deadline, cwd=cwd, owned=owned)
            stopped = owned[0]["shutdown"]
            if not stopped:
                raise NativeError("native-shutdown-failed",
                                  "the agy conversations clean process stop is unconfirmed")
            return code, output

        def failed(code: object) -> NativeError:
            if code in ("timeout", "scan-timeout"):
                return NativeError("deadline", "the agy conversations clean command exceeded its budget")
            detail = code.get("code") if isinstance(code, dict) else code
            return NativeError("native-rpc-error",
                               f"the Antigravity conversations could not be cleaned ({detail})")

        for batch in _clean_batches(clean_command, ids):
            code, output = clean(*batch)
            if code is None:
                sessions.update(dict.fromkeys(batch, "deleted"))
                continue
            gone = _not_found(output, batch)
            if gone is None:
                raise failed(code)
            sessions.update(dict.fromkeys(gone, "already-gone"))
            for session_id in (session_id for session_id in batch if session_id not in gone):
                code, output = clean(session_id)
                if code is None:
                    sessions[session_id] = "deleted"
                elif _not_found(output, [session_id]):
                    sessions[session_id] = "already-gone"
                else:
                    raise failed(code)
        return sessions
    except NativeError as error:
        error.discovery_shutdown_confirmed = stopped
        raise


prepare_run_services = None
supported_request_controls = ("resume_checkpoint",)

__all__ = [
    "CATALOG_SOURCE", "CHECKPOINT_NAME", "PROVIDER", "SessionServiceMount", "SessionServices",
    "check_preparation", "execution_deadline", "make_inquiry_bridge", "native_evidence",
    "prepare_run_services", "prepare_services", "prepare_session_service", "run",
    "run_delete_sessions", "run_discovery", "session_facts", "supported_request_controls",
    "validate_checkpoint", "validate_turn_provenance",
]
